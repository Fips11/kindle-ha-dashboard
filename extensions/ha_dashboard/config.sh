#!/bin/sh
# Configuration for the KUAL extension on the Kindle.
# HA_TOKEN and API_TOKEN stay empty in the repo template and are set during installation.

# Display language on Kindle: en | de
UI_LANG="en"
# Show bottom control bar on startup: 1 | 0 (tap top black header bar to toggle)
SHOW_CONTROLS=1

HA_URL="http://homeassistant.local:8123"
HA_DASHBOARD_PATH="kindle-dashboard"

# Optional URL for the static PNG loop instead of HA sync
DASHBOARD_URL=""
AUTH_HEADER=""

HA_TOKEN=""
HA_PROBE_URL="http://homeassistant.local:8123/"

REFRESH_INTERVAL_SEC=300
# active | rtcwake (static PNG loop only)
SLEEP_MODE="active"
FRONTLIGHT_LEVEL=""
FALLBACK_TO_DEMO=1

# Local HTTP API and mDNS announcement for Home Assistant
API_PORT=8099
API_TOKEN=""
MDNS_ENABLED=1
# Client IP filter: blacklist (allow all except blocked) | allowlist (approved IPs only)
IP_FILTER_MODE="blacklist"
ALLOWED_IPS=""
BLOCKED_IPS=""

# 3x3 pattern lock: off | control (actions only) | full (full lock screen)
LOCK_MODE="off"
LOCK_TIMEOUT_SEC=60
LOCK_PATTERN_HASH=""

# Hardware overrides (empty = auto-detect)
FBINK_BIN=""
TOUCH_DEVICE=""
SCREEN_WIDTH=""
SCREEN_HEIGHT=""
FRONTLIGHT_MAX=24

# RAM log with size limit (reduces wear on /mnt/us)
LOG_FILE="/tmp/ha_dashboard.log"
LOG_MAX_BYTES=262144
