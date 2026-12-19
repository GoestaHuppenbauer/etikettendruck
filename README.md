# Etikettendruck (Invoice Ninja → Brother QL-810W)

Der Dienst läuft als Docker-Container auf dem Raspberry Pi. Alle 90 Sekunden fragt er Invoice Ninja nach **bezahlten** Rechnungen, bei denen das Rechnungsfeld 3 („Etikett“) auf **offen** steht. Für jede davon druckt er ein Adressetikett (Absenderzeile des Verlags und Lieferadresse des Kunden, ersatzweise die Rechnungsadresse) und setzt das Feld danach auf **gedruckt**, aber nur wenn der Druck geklappt hat.

* Drucker wahlweise per **USB** am Pi oder im **WLAN** (raw TCP 9100).
* Kein offener Port: Der Container baut nur selbst Verbindungen auf (zu Invoice Ninja per HTTPS und ggf. zum Drucker).
* Vor jedem Druck fragt er den Druckerstatus ab. Bei Fehlern (keine Rolle, Deckel offen, falsche Rollenbreite) wird nicht gedruckt und nichts markiert.
* Wenn der Druck klappt, das Markieren aber scheitert (z. B. Internet weg), merkt er sich die Rechnung in `data/` und markiert sie später, ohne sie doppelt zu drucken.
* Im **Testmodus** (`DRY_RUN=1`, so ausgeliefert) entstehen nur PNG-Vorschauen in `data/vorschau/`. Es wird nichts gedruckt und nichts in Invoice Ninja geändert.

## Einrichtung

**1. Dateien auf den Pi holen.** Per SSH auf den Pi und das Repo klonen:

```bash
ssh <benutzer>@<IP-des-Pi>
git clone https://github.com/GoestaHuppenbauer/etikettendruck.git
cd etikettendruck
```

Ist das Repo privat, fragt Git nach Benutzername und Passwort. Als Passwort einen GitHub *Fine-grained Personal Access Token* mit Lesezugriff („Contents: Read-only“) nur auf dieses Repo eingeben. Damit Git ihn sich merkt, vorher `git config --global credential.helper store` ausführen.

Spätere Updates: `cd ~/etikettendruck && git pull && docker compose up -d --build`

**2. `.env` anlegen und ausfüllen.**

```bash
cp .env.example .env
nano .env
```

Eintragen:

* `IN_URL=` die Adresse von Invoice Ninja (z. B. `https://invoice.example.com`)
* `IN_TOKEN=` den API-Token aus Invoice Ninja
* Drucker, **entweder** per USB: die Zeilen `PRINTER_USB=auto` und `COMPOSE_FILE=...` aktivieren (das `#` davor entfernen), `PRINTER_HOST` leer lassen. **Oder** im WLAN: `PRINTER_HOST=` mit der IP-Adresse des Druckers.
* `ABSENDER=` die Absenderzeile, z. B. `Peter Grohmann Nachfolger Verlag · Musterweg 1 · 70000 Stuttgart`

Modell (`QL-810W`) und Etikett (`62` = 62 mm endlos) sind schon richtig. Speichern mit Strg+O, Enter, Strg+X. Dann `chmod 600 .env`, damit nur du den Token lesen kannst.

**Nur bei USB: Drucker vorbereiten.**

1. Drucker per USB-Kabel an den Pi anschließen und einschalten.
2. **Editor Lite ausschalten:** Leuchtet am QL-810W die grüne LED „Editor Lite“, meldet sich der Drucker als USB-Stick statt als Drucker. Die Editor-Lite-Taste gedrückt halten, bis die grüne LED ausgeht.
3. Auf dem Pi prüfen: `ls -l /dev/usb/` muss `lp0` zeigen. Fehlt es, `sudo modprobe usblp` ausführen und nochmal schauen. Damit das nach einem Neustart automatisch passiert: `echo usblp | sudo tee /etc/modules-load.d/usblp.conf`.

Mit `PRINTER_USB=auto` findet der Dienst den Drucker selbst, auch wenn er nach dem Wiedereinschalten als `lp1` auftaucht. Der Container startet auch dann, wenn der Drucker gerade aus ist.

**3. Container bauen und testen.**

```bash
docker compose build
# Drucker erreichbar? Zeigt Modell, Rollenbreite und Fehler an
docker compose run --rm druckdienst --status
# Testetikett mit Beispieladresse als PNG (data/vorschau/testetikett.png)
docker compose run --rm druckdienst --test
# Testetikett wirklich drucken
docker compose run --rm -e DRY_RUN=0 druckdienst --test
```

**4. Probelauf mit echten Rechnungen (nur Vorschau).** Weiterhin mit `DRY_RUN=1`:

```bash
docker compose run --rm druckdienst --once
ls data/vorschau/
```

Die PNGs kann man sich z. B. mit `scp <benutzer>@<IP-des-Pi>:~/etikettendruck/data/vorschau/*.png .` auf den eigenen Rechner holen.

**5. Scharf schalten.** In `.env` `DRY_RUN=0` setzen und dauerhaft starten:

```bash
docker compose up -d
docker compose logs -f      # Beenden der Anzeige mit Strg+C, der Dienst läuft weiter
```

Der Container startet nach einem Neustart des Pi automatisch wieder.

## Alltag

* Etikett nochmal drucken: In Invoice Ninja das Feld „Etikett“ der Rechnung wieder auf `offen` setzen.
* Logs ansehen: `docker compose logs --tail 50`
* Anhalten: `docker compose down`
* Nach Änderungen an `.env`: `docker compose up -d` (übernimmt die neuen Werte)
* Nach Updates am Code: `docker compose up -d --build`

## Einstellungen (`.env`)

| Variable | Bedeutung | Standard |
|---|---|---|
| `IN_URL` | Adresse von Invoice Ninja | – |
| `IN_TOKEN` | API-Token | – |
| `ETIKETT_FELD` / `ETIKETT_OFFEN` / `ETIKETT_GEDRUCKT` | Feld und Werte | `custom_value3` / `offen` / `gedruckt` |
| `PRINTER_USB` | USB-Gerät, z. B. `/dev/usb/lp0` (hat Vorrang) | – |
| `COMPOSE_FILE` | bei USB: `docker-compose.yml:docker-compose.usb.yml` | – |
| `PRINTER_HOST` / `PRINTER_PORT` | Drucker im WLAN | – / `9100` |
| `PRINTER_MODEL` | Brother-Modell | `QL-810W` |
| `LABEL` | Etikettentyp (`62`, `62x29`, `29x90`, `102` …) | `62` |
| `LABEL_RED` | `1` nur bei rot/schwarzer Rolle DK-22251 | `0` |
| `MEDIEN_PRUEFEN` | bei falscher Rollenbreite nicht drucken | `1` |
| `DRUCK_BESTAETIGUNG_PFLICHT` | nur markieren, wenn der Drucker „fertig“ meldet | `0` |
| `ABSENDER` | Absenderzeile oben | Verlagsname |
| `INLAND_LAENDER_IDS` | Länder-IDs ohne Länderzeile (276 = DE) | `276` |
| `POLL_SEKUNDEN` | Abfrageintervall | `90` |
| `DRY_RUN` | `1` = nur PNG, nichts drucken/markieren | `1` |

## Wenn der Drucker aus ist

Ist der Drucker aus, im Energiesparmodus (Auto Power Off) oder nicht erreichbar, wird nichts gedruckt und nichts markiert. Die Rechnungen bleiben auf `offen`. Im Log steht einmal „Drucker nicht erreichbar“. Sobald der Drucker wieder an ist, druckt der Dienst beim nächsten Durchlauf (spätestens nach 90 Sekunden) alle liegengebliebenen Etiketten nach. Wer das Abschalten vermeiden will, kann „Auto Power Off“ im Brother-Druckereinstellungs-Tool auf „Aus“ stellen.

## Fehlersuche

* **USB: „Permission denied“ oder „No such file“**: Editor Lite aus? `ls -l /dev/usb/` zeigt `lp0`? Gruppe sollte `lp` sein.
* **WLAN: „nicht erreichbar“ bei `--status`**: IP prüfen (`ping <Drucker-IP>`), Drucker an und im WLAN? Am QL-810W muss „Raw Port“ aktiv sein (ist ab Werk an; prüfbar über die Weboberfläche des Druckers unter `http://<Drucker-IP>`).
* **„Falsche Rolle eingelegt“**: `LABEL` passt nicht zur eingelegten Rolle.
* **Rechnung wird nicht gefunden**: Status muss „bezahlt“ sein und das Feld „Etikett“ genau `offen` enthalten.
* **„Name oder Adresse fehlt“**: Beim Kunden fehlen Straße oder Ort, sowohl in der Liefer- als auch in der Rechnungsadresse.
