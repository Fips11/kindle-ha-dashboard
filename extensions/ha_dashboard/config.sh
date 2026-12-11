#!/bin/sh
# Konfiguration für die KUAL-Extension "HA Dashboard" auf dem Kindle
# HINWEIS: HA_TOKEN und API_TOKEN bleiben in dieser Vorlage leer und werden erst
# bei der Installation (install_usb / install_ssh) auf den Kindle übertragen.

# Basis-URL der Home-Assistant-Instanz (ohne abschließenden Slash)
HA_URL="http://homeassistant.local:8123"

# url_path des dedizierten HA-Storage-Dashboards (oder "default" für Haupt-Dashboard)
HA_DASHBOARD_PATH="kindle-dashboard"

# Optional: URL zu einem extern gerenderten E-Ink-PNG (für statischen Loop)
DASHBOARD_URL=""

# Optionaler HTTP-Auth-Header für DASHBOARD_URL
AUTH_HEADER=""

# Home-Assistant Long-Lived Access Token (wird bei Installation auf dem Kindle befüllt)
HA_TOKEN=""

# Ziel-URL für den Erreichbarkeitstest im Demo-Testbild
HA_PROBE_URL="http://homeassistant.local:8123/"

# Aktualisierungsintervall in Sekunden (z. B. 300 = 5 Minuten)
REFRESH_INTERVAL_SEC=300

# Schlafmodus für statischen Loop: active | rtcwake
SLEEP_MODE="active"

# Optionale Frontlight-Helligkeit (0..24); leer lassen = unverändert
FRONTLIGHT_LEVEL=""

# 1 = wenn DASHBOARD_URL im statischen Loop leer ist, Demo-Testbild anzeigen
FALLBACK_TO_DEMO=1

# Lokale Device-API & mDNS/Zeroconf-Announcer (Home Assistant Discovery)
API_PORT=8099
API_TOKEN=""
MDNS_ENABLED=1

# Optionale Geräte-Overrides (leer = automatische Erkennung für alle Kindle-Modelle)
FBINK_BIN=""
TOUCH_DEVICE=""
SCREEN_WIDTH=""
SCREEN_HEIGHT=""
FRONTLIGHT_MAX=24

# RAM-Logdatei und maximale Loggröße in Bytes (schont den Kindle-Flashspeicher)
LOG_FILE="/tmp/ha_dashboard.log"
LOG_MAX_BYTES=262144
