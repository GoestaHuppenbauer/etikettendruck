# Läuft auf Raspberry Pi OS (32 und 64 Bit) und auf normalen PCs.
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-pil python3-requests python3-attr python3-click python3-usb \
      fonts-dejavu-core ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN pip3 install --no-cache-dir --break-system-packages \
      brother_ql_next==0.12.0 packbits jsons

WORKDIR /app
COPY druckdienst /app/druckdienst
# UID 1000 = Standardbenutzer auf dem Pi, damit ./data beschreibbar ist
RUN (getent passwd 1000 >/dev/null || useradd -r -u 1000 druck) && mkdir -p /data && chown 1000 /data
USER 1000

ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
ENTRYPOINT ["python3", "-m", "druckdienst.app"]
