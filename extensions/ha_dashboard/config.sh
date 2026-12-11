#!/bin/sh
# Konfiguration für die KUAL-Extension auf dem Kindle.
# HA_TOKEN und API_TOKEN bleiben in der Vorlage leer und werden bei der Installation gesetzt.

HA_URL="http://homeassistant.local:8123"
HA_DASHBOARD_PATH="kindle-dashboard"

# Optional für den statischen PNG-Loop statt HA-Sync
DASHBOARD_URL=""
AUTH_HEADER=""

HA_TOKEN=""
HA_PROBE_URL="http://homeassistant.local:8123/"

REFRESH_INTERVAL_SEC=300
# active | rtcwake (nur für den statischen Loop)
SLEEP_MODE="active"
FRONTLIGHT_LEVEL=""
FALLBACK_TO_DEMO=1

# Lokale HTTP-API und mDNS-Ankündigung für Home Assistant
API_PORT=8099
API_TOKEN=""
MDNS_ENABLED=1

# 3x3-Mustersperre: off | control (Schaltaktionen) | full (kompletter Sperrbildschirm)
LOCK_MODE="off"
LOCK_TIMEOUT_SEC=60
LOCK_PATTERN_HASH=""

# Geräte-Overrides (leer = Auto-Erkennung)
FBINK_BIN=""
TOUCH_DEVICE=""
SCREEN_WIDTH=""
SCREEN_HEIGHT=""
FRONTLIGHT_MAX=24

# RAM-Log mit Größenlimit (schont /mnt/us)
LOG_FILE="/tmp/ha_dashboard.log"
LOG_MAX_BYTES=262144
