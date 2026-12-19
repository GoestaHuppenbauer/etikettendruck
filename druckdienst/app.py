"""Druckdienst: druckt Adressetiketten für bezahlte Rechnungen aus Invoice Ninja v5
auf einem Brother-QL-Drucker im Netzwerk (raw TCP 9100).

Ablauf pro Durchlauf:
  1. Rechnungen holen: bezahlt + Etikett-Feld == "offen"
  2. Etikett rendern (Absenderzeile + Empfängeradresse)
  3. Drucken (oder im Testmodus nur PNG speichern)
  4. Nur bei erfolgreichem Druck: Etikett-Feld auf "gedruckt" setzen
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import select
import signal
import socket
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("druckdienst")


# --------------------------------------------------------------------------- Konfiguration


def _bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "ja", "on")


@dataclass
class Config:
    in_url: str = os.environ.get("IN_URL", "").rstrip("/")
    in_token: str = os.environ.get("IN_TOKEN", "")
    field_name: str = os.environ.get("ETIKETT_FELD", "custom_value3")
    value_open: str = os.environ.get("ETIKETT_OFFEN", "offen")
    value_done: str = os.environ.get("ETIKETT_GEDRUCKT", "gedruckt")

    printer_host: str = os.environ.get("PRINTER_HOST", "")
    printer_port: int = int(os.environ.get("PRINTER_PORT", "9100"))
    printer_usb: str = os.environ.get("PRINTER_USB", "").strip()  # "auto" oder z. B. /dev/usb/lp0 (hat Vorrang)
    usb_dir: str = os.environ.get("USB_DIR", "/hostdev/usb")
    printer_model: str = os.environ.get("PRINTER_MODEL", "QL-810W")
    label: str = os.environ.get("LABEL", "62")
    red: bool = _bool("LABEL_RED", False)
    require_confirmation: bool = _bool("DRUCK_BESTAETIGUNG_PFLICHT", False)
    check_media: bool = _bool("MEDIEN_PRUEFEN", True)

    sender_line: str = os.environ.get("ABSENDER", "Peter Grohmann Nachfolger Verlag")
    home_country_ids: tuple = tuple(
        x.strip() for x in os.environ.get("INLAND_LAENDER_IDS", "276").split(",") if x.strip()
    )

    poll_seconds: int = int(os.environ.get("POLL_SEKUNDEN", "90"))
    max_per_run: int = int(os.environ.get("MAX_PRO_DURCHLAUF", "20"))
    dry_run: bool = _bool("DRY_RUN", True)
    data_dir: Path = Path(os.environ.get("DATA_DIR", "/data"))
    font_regular: str = os.environ.get("FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    font_bold: str = os.environ.get("FONT_BOLD", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")

    @property
    def preview_dir(self) -> Path:
        return self.data_dir / "vorschau"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "gedruckt-ausstehend.json"


# --------------------------------------------------------------------------- Adresse


GERMAN_COUNTRY_NAMES = {
    "AT": "ÖSTERREICH", "CH": "SCHWEIZ", "LI": "LIECHTENSTEIN", "LU": "LUXEMBURG",
    "NL": "NIEDERLANDE", "BE": "BELGIEN", "FR": "FRANKREICH", "IT": "ITALIEN",
    "ES": "SPANIEN", "PT": "PORTUGAL", "DK": "DÄNEMARK", "SE": "SCHWEDEN",
    "NO": "NORWEGEN", "FI": "FINNLAND", "PL": "POLEN", "CZ": "TSCHECHIEN",
    "SK": "SLOWAKEI", "HU": "UNGARN", "SI": "SLOWENIEN", "HR": "KROATIEN",
    "GR": "GRIECHENLAND", "IE": "IRLAND", "GB": "GROSSBRITANNIEN", "US": "USA",
}


@dataclass
class Address:
    lines: list[str]
    invoice_id: str = ""
    invoice_number: str = ""


def _s(v) -> str:
    return (str(v) if v is not None else "").strip()


def build_address(invoice: dict, countries: dict, cfg: Config) -> Address | None:
    client = invoice.get("client") or {}
    contacts = client.get("contacts") or []
    contact = contacts[0] if contacts else {}
    contact_name = " ".join(x for x in (_s(contact.get("first_name")), _s(contact.get("last_name"))) if x)
    client_name = _s(client.get("name"))

    lines: list[str] = []
    if client_name:
        lines.append(client_name)
    if contact_name and contact_name.lower() not in client_name.lower():
        lines.append(contact_name if not client_name else f"z. Hd. {contact_name}")
    if not lines:
        return None

    def block(prefix: str):
        return {
            "a1": _s(client.get(f"{prefix}address1")),
            "a2": _s(client.get(f"{prefix}address2")),
            "zip": _s(client.get(f"{prefix}postal_code")),
            "city": _s(client.get(f"{prefix}city")),
            "country": _s(client.get(f"{prefix}country_id")),
        }

    addr = block("shipping_")
    if not (addr["a1"] and addr["city"]):
        addr = block("")  # Lieferadresse leer -> Rechnungsadresse
    if not (addr["a1"] and addr["city"]):
        return None

    lines.append(addr["a1"])
    if addr["a2"]:
        lines.append(addr["a2"])
    lines.append(" ".join(x for x in (addr["zip"], addr["city"]) if x))
    cid = addr["country"]
    if cid and cid != "0" and cid not in cfg.home_country_ids:
        lines.append(countries.get(cid, f"LAND {cid}"))
    return Address(lines=lines, invoice_id=_s(invoice.get("id")), invoice_number=_s(invoice.get("number")))


# --------------------------------------------------------------------------- Invoice Ninja


class InvoiceNinja:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers.update({
            "X-API-TOKEN": cfg.in_token,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def _url(self, path: str) -> str:
        return f"{self.cfg.in_url}/api/v1/{path.lstrip('/')}"

    def open_invoices(self) -> list[dict]:
        result: list[dict] = []
        page = 1
        while True:
            r = self.s.get(self._url("invoices"), params={
                "client_status": "paid",
                self.cfg.field_name: self.cfg.value_open,
                "include": "client",
                "per_page": 50,
                "page": page,
            }, timeout=30)
            r.raise_for_status()
            body = r.json()
            result.extend(body.get("data") or [])
            pag = (body.get("meta") or {}).get("pagination") or {}
            if page >= int(pag.get("total_pages") or 1):
                break
            page += 1
        # Serverfilter zusätzlich lokal absichern
        want = self.cfg.value_open.strip().lower()
        return [
            inv for inv in result
            if _s(inv.get(self.cfg.field_name)).lower() == want
            and _s(inv.get("status_id")) == "4"  # 4 = bezahlt
            and not inv.get("is_deleted")
        ]

    def mark_printed(self, invoice_id: str) -> None:
        r = self.s.put(self._url(f"invoices/{invoice_id}"),
                       json={self.cfg.field_name: self.cfg.value_done}, timeout=30)
        r.raise_for_status()
        got = _s((r.json().get("data") or {}).get(self.cfg.field_name))
        if got != self.cfg.value_done:
            raise RuntimeError(f"Feld wurde nicht übernommen (steht jetzt auf '{got}')")

    def countries(self) -> dict:
        try:
            r = self.s.get(self._url("statics"), timeout=30)
            r.raise_for_status()
            out = {}
            for c in r.json().get("countries") or []:
                iso = _s(c.get("iso_3166_2")).upper()
                out[_s(c.get("id"))] = GERMAN_COUNTRY_NAMES.get(iso, _s(c.get("name")).upper())
            return out
        except Exception as e:  # nicht kritisch
            log.warning("Länderliste nicht ladbar (%s), nutze Land-ID", e)
            return {}


# --------------------------------------------------------------------------- Etikett rendern


def _label_spec(cfg: Config):
    from brother_ql.labels import ALL_LABELS
    for lab in ALL_LABELS:
        if lab.identifier == cfg.label:
            return lab
    raise SystemExit(f"Unbekanntes Etikett LABEL={cfg.label}. Erlaubt: "
                     + ", ".join(l.identifier for l in ALL_LABELS))


def _text_w(draw, text, font) -> int:
    l, _, r, _ = draw.textbbox((0, 0), text, font=font)
    return r - l


def render_label(addr: Address, cfg: Config) -> tuple[Image.Image, str]:
    """Liefert (Bild im Querformat, rotate-Wert für brother_ql)."""
    lab = _label_spec(cfg)
    pw, ph = lab.dots_printable
    endless = ph == 0
    if endless:
        W, H, rotate = pw, None, "0"
    elif pw < ph:  # schmale Etiketten (z. B. 29x90) quer bedrucken
        W, H, rotate = ph, pw, "90"
    else:
        W, H, rotate = pw, ph, "0"

    margin = max(12, W // 30)
    avail_w = W - 2 * margin
    probe = ImageDraw.Draw(Image.new("1", (10, 10)))

    def fit(text_lines, path, start, minimum):
        size = start
        while size > minimum:
            f = ImageFont.truetype(path, size)
            if max(_text_w(probe, t, f) for t in text_lines) <= avail_w:
                return f
            size -= 1
        return ImageFont.truetype(path, minimum)

    def layout(scale: float):
        s_font = fit([cfg.sender_line], cfg.font_regular, max(14, int(W * 0.033 * scale)), 10)
        r_font = fit(addr.lines[:1], cfg.font_bold, max(18, int(W * 0.075 * scale)), 12)
        b_font = fit(addr.lines[1:] or [" "], cfg.font_regular, r_font.size, 12)
        size = min(r_font.size, b_font.size)
        r_font = ImageFont.truetype(cfg.font_bold, size)
        b_font = ImageFont.truetype(cfg.font_regular, size)
        s_h = s_font.size + 6
        gap = max(8, size // 2)
        line_h = int(size * 1.25)
        total = margin + s_h + 3 + gap + line_h * len(addr.lines) + margin
        return s_font, r_font, b_font, s_h, gap, line_h, total

    scale = 1.0
    s_font, r_font, b_font, s_h, gap, line_h, total = layout(scale)
    while H is not None and total > H and scale > 0.3:
        scale -= 0.05
        s_font, r_font, b_font, s_h, gap, line_h, total = layout(scale)
    if H is None:
        H = total

    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    y = margin
    d.text((margin, y), cfg.sender_line, font=s_font, fill="black")
    y += s_h
    d.line([(margin, y), (W - margin, y)], fill="black", width=2)
    y += 3 + gap
    for i, line in enumerate(addr.lines):
        d.text((margin, y), line, font=r_font if i == 0 else b_font, fill="black")
        y += line_h
    return img, rotate


# --------------------------------------------------------------------------- Drucker


class PrintError(RuntimeError):
    pass


class PrinterOffline(PrintError):
    pass


def usb_device(cfg: Config) -> str | None:
    """PRINTER_USB=auto sucht das erste lp-Gerät (lp0, lp1, ...), sonst fester Pfad."""
    spec = cfg.printer_usb
    if spec.lower() == "auto":
        import glob
        found = sorted(glob.glob(os.path.join(cfg.usb_dir, "lp*")))
        return found[0] if found else None
    if spec.startswith("/dev/") and os.path.isdir("/hostdev"):
        spec = "/hostdev/" + spec[len("/dev/"):]  # /dev des Pi ist im Container unter /hostdev
    return spec if os.path.exists(spec) else None


_printer_online: bool | None = None


def printer_reachable(cfg: Config) -> bool:
    """Prüft, ob der Drucker da ist, und loggt nur Zustandswechsel."""
    global _printer_online
    try:
        if cfg.printer_usb:
            ok = usb_device(cfg) is not None
            why = "USB-Gerät fehlt (aus, Energiesparmodus oder nicht angeschlossen)"
        else:
            with socket.create_connection((cfg.printer_host, cfg.printer_port), timeout=5):
                ok, why = True, ""
    except OSError as e:
        ok, why = False, f"keine Verbindung ({e})"
    if ok != _printer_online:
        if ok:
            log.info("Drucker ist erreichbar")
        else:
            log.warning("Drucker nicht erreichbar: %s. Etiketten bleiben '%s' und werden gedruckt, "
                        "sobald er wieder da ist.", why, cfg.value_open)
        _printer_online = ok
    return ok


def _parse_status(data: bytes):
    from brother_ql.reader import interpret_response
    try:
        return interpret_response(data)
    except Exception:
        return None


class Transport:
    """Verbindung zum Drucker: Netzwerk (raw TCP) oder USB (/dev/usb/lpX)."""

    def __init__(self, cfg: Config, timeout: float = 15):
        self.usb = bool(cfg.printer_usb)
        if self.usb:
            path = usb_device(cfg)
            if not path:
                raise PrinterOffline(f"kein USB-Drucker gefunden ({cfg.printer_usb})")
            self.name = path
            self.fd = os.open(path, os.O_RDWR)
        elif cfg.printer_host:
            self.name = f"{cfg.printer_host}:{cfg.printer_port}"
            self.sock = socket.create_connection((cfg.printer_host, cfg.printer_port), timeout=timeout)
        else:
            raise PrintError("Weder PRINTER_HOST noch PRINTER_USB ist gesetzt")

    def send(self, data: bytes) -> None:
        if self.usb:
            view = memoryview(data)
            while view:
                n = os.write(self.fd, view)
                view = view[n:]
        else:
            self.sock.settimeout(15)
            self.sock.sendall(data)

    def recv(self, timeout: float) -> bytes:
        """Liefert gelesene Bytes, b"" wenn in timeout nichts kam, None wenn die Verbindung zu ist."""
        if self.usb:
            r, _, _ = select.select([self.fd], [], [], timeout)
            if not r:
                return b""
            data = os.read(self.fd, 64)
            if not data:
                time.sleep(timeout)
            return data
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(64)
        except socket.timeout:
            return b""
        return data if data else None

    def close(self):
        try:
            os.close(self.fd) if self.usb else self.sock.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _read_statuses(t: Transport, seconds: float):
    """Liest 32-Byte-Statusblöcke bis Zeitablauf."""
    buf = b""
    deadline = time.time() + seconds
    while time.time() < deadline:
        chunk = t.recv(0.5)
        if chunk is None:
            break
        buf += chunk
        while len(buf) >= 32:
            st = _parse_status(buf[:32])
            buf = buf[32:]
            if st:
                yield st


def printer_status(cfg: Config) -> dict | None:
    with Transport(cfg, timeout=10) as t:
        t.send(b"\x00" * 200 + b"\x1b\x40" + b"\x1b\x69\x53")
        for st in _read_statuses(t, 4):
            return st
    return None


def print_image(img: Image.Image, rotate: str, cfg: Config) -> str:
    from brother_ql.conversion import convert
    from brother_ql.raster import BrotherQLRaster

    lab = _label_spec(cfg)

    # 1) Vorab-Status: Fehler (kein Papier, Deckel offen) oder falsche Rolle -> nicht drucken
    st = printer_status(cfg)
    if st is None:
        log.warning("Drucker liefert keinen Status, drucke ohne Vorabprüfung")
    else:
        if st["errors"]:
            raise PrintError("Druckerfehler: " + ", ".join(st["errors"]))
        if cfg.check_media and st.get("media_width") and st["media_width"] != lab.tape_size[0]:
            raise PrintError(f"Falsche Rolle eingelegt: {st['media_width']} mm, erwartet {lab.tape_size[0]} mm "
                             f"(LABEL={cfg.label})")

    # 2) Druckdaten erzeugen und senden
    qlr = BrotherQLRaster(cfg.printer_model)
    qlr.exception_on_warning = True
    data = convert(qlr, [img], cfg.label, rotate=rotate, cut=True, red=cfg.red,
                   threshold=70, dither=False, compress=False, hq=True, dpi_600=False)
    with Transport(cfg) as t:
        t.send(data)
        got_any = False
        for st in _read_statuses(t, 20):
            got_any = True
            if st["errors"]:
                raise PrintError("Druckerfehler: " + ", ".join(st["errors"]))
            if st["status_type"] == "Printing completed":
                return "gedruckt (vom Drucker bestätigt)"
    if got_any or not cfg.require_confirmation:
        return "gesendet (Drucker hat keine Fertigmeldung geschickt)"
    raise PrintError("Keine Druckbestätigung vom Drucker erhalten")


# --------------------------------------------------------------------------- Ablauf


class State:
    """Merkt sich Rechnungen, die gedruckt, aber noch nicht als 'gedruckt' markiert wurden,
    damit bei einem Fehler im PUT nicht doppelt gedruckt wird."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.pending = set(json.loads(path.read_text()))
        except Exception:
            self.pending = set()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.pending)))
        tmp.replace(self.path)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:60] or "etikett"


def save_preview(img: Image.Image, name: str, cfg: Config) -> Path:
    cfg.preview_dir.mkdir(parents=True, exist_ok=True)
    p = cfg.preview_dir / f"{_safe(name)}.png"
    img.save(p)
    return p


_previewed: set[str] = set()
_warned: set[str] = set()


def run_once(cfg: Config, api: InvoiceNinja, state: State, countries: dict) -> None:
    invoices = api.open_invoices()
    if invoices:
        log.info("%d Rechnung(en) mit Etikett '%s' gefunden", len(invoices), cfg.value_open)
    if invoices and not cfg.dry_run and not printer_reachable(cfg):
        invoices = [inv for inv in invoices if _s(inv.get("id")) in state.pending]  # nur Nachmarkieren
    for inv in invoices[: cfg.max_per_run]:
        iid, num = _s(inv.get("id")), _s(inv.get("number"))

        if iid in state.pending:  # schon gedruckt, nur Markierung fehlt noch
            try:
                api.mark_printed(iid)
                state.pending.discard(iid)
                state.save()
                log.info("Rechnung %s nachträglich als '%s' markiert", num, cfg.value_done)
            except Exception as e:
                log.error("Rechnung %s: Markierung weiterhin fehlgeschlagen: %s", num, e)
            continue

        addr = build_address(inv, countries, cfg)
        if addr is None:
            if iid not in _warned:
                _warned.add(iid)
                log.error("Rechnung %s: Name oder Adresse fehlt beim Kunden, übersprungen", num)
            continue
        img, rotate = render_label(addr, cfg)

        if cfg.dry_run:
            if iid not in _previewed:
                p = save_preview(img, f"rechnung-{num or iid}", cfg)
                _previewed.add(iid)
                log.info("TESTMODUS Rechnung %s: Vorschau %s (nichts gedruckt, nichts markiert)", num, p)
            continue

        try:
            result = print_image(img, rotate, cfg)
        except (PrinterOffline, OSError) as e:
            global _printer_online
            _printer_online = None
            printer_reachable(cfg)
            log.warning("Rechnung %s nicht gedruckt, bleibt '%s': %s", num, cfg.value_open, e)
            break
        except Exception as e:
            log.error("Rechnung %s: Druck fehlgeschlagen, bleibt '%s': %s", num, cfg.value_open, e)
            break  # Drucker hat ein Problem, Rest im nächsten Durchlauf
        log.info("Rechnung %s: %s", num, result)
        state.pending.add(iid)
        state.save()
        try:
            api.mark_printed(iid)
            state.pending.discard(iid)
            state.save()
            log.info("Rechnung %s als '%s' markiert", num, cfg.value_done)
        except Exception as e:
            log.error("Rechnung %s: gedruckt, aber Markierung fehlgeschlagen (wird wiederholt): %s", num, e)


def sample_address() -> Address:
    return Address(lines=["Erika Mustermann", "Musterstraße 12", "70173 Stuttgart"],
                   invoice_number="TEST")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Etikettendruck für Invoice Ninja")
    ap.add_argument("--once", action="store_true", help="nur einen Durchlauf")
    ap.add_argument("--test", action="store_true", help="Beispiel-Etikett drucken (bzw. PNG im Testmodus)")
    ap.add_argument("--png", action="store_true", help="erzwingt Testmodus: nur PNG, kein Druck, keine Markierung")
    ap.add_argument("--status", action="store_true", help="Druckerstatus abfragen")
    args = ap.parse_args(argv)

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("brother_ql").setLevel(logging.WARNING)
    cfg = Config()
    if args.png:
        cfg.dry_run = True
    _label_spec(cfg)  # früh prüfen

    try:
        if args.status:
            st = printer_status(cfg)
            print(json.dumps(st, indent=2, default=str) if st else "Keine Statusantwort vom Drucker.")
            return 0
        if args.test:
            img, rotate = render_label(sample_address(), cfg)
            if cfg.dry_run:
                print(f"Vorschau gespeichert: {save_preview(img, 'testetikett', cfg)}")
            else:
                print(print_image(img, rotate, cfg))
            return 0
    except (OSError, PrintError) as e:
        print(f"FEHLER: Drucker {cfg.printer_usb or f'{cfg.printer_host}:{cfg.printer_port}'} nicht erreichbar oder meldet Fehler: {e}")
        return 1

    if not cfg.in_url or not cfg.in_token:
        log.error("IN_URL und IN_TOKEN müssen in der .env stehen")
        return 2
    api = InvoiceNinja(cfg)
    state = State(cfg.state_file)
    countries = api.countries()
    log.info("Start: %s, Drucker %s (%s, Etikett %s), alle %ss",
             "TESTMODUS (nur PNG)" if cfg.dry_run else "DRUCKMODUS",
             cfg.printer_usb or cfg.printer_host or "-", cfg.printer_model, cfg.label, cfg.poll_seconds)

    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))
    while True:
        try:
            run_once(cfg, api, state, countries)
        except requests.HTTPError as e:
            log.error("Invoice Ninja antwortet mit Fehler: %s", e)
        except Exception as e:
            log.exception("Fehler im Durchlauf: %s", e)
        if args.once:
            return 0
        for _ in range(cfg.poll_seconds):
            if stop["now"]:
                return 0
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
