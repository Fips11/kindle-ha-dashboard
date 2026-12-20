#!/bin/sh
# Configuration for the KUAL extension on the Kindle.
# HA_TOKEN and API_TOKEN stay empty in the repo template and are set during installation.

# Display language on Kindle: en | de
UI_LANG="en"
# Show bottom control bar on startup: 1 | 0 (tap top black header bar to toggle)
SHOW_CONTROLS=1

HA_URL="http://homeassistant.local:8123"
# Interactive control dashboard (Dashboard 1)
HA_DASHBOARD_PATH="kindle-dashboard"
# Low-power Sleep Display dashboard (Dashboard 2; empty = reuse HA_DASHBOARD_PATH)
SLEEP_DASHBOARD_PATH=""

# Optional URL for the legacy static PNG loop instead of HA sync
DASHBOARD_URL=""
AUTH_HEADER=""

HA_TOKEN=""
HA_PROBE_URL="http://homeassistant.local:8123/"

REFRESH_INTERVAL_SEC=300
# Sleep Display mode settings: rtcwake (deep sleep) | active (stay awake)
SLEEP_MODE="rtcwake"
SLEEP_INTERVAL_SEC=300
SLEEP_GRACE_SEC=20
SLEEP_FRONTLIGHT_LEVEL="0"
SLEEP_RTC_DEVICE="/dev/rtc1"
# Charger event behavior: wake_interactive | sync_only | ignore (+ sleep for ON_CHARGE_END)
ON_CHARGE_START="wake_interactive"
ON_CHARGE_END="wake_interactive"
# Autostart mode on boot: interactive | sleep
AUTOSTART_MODE="interactive"
FRONTLIGHT_LEVEL=""

# Local HTTP API and mDNS announcement for Home Assistant
# Pair Home Assistant via Menu -> Options -> HA Instances (6-digit SPEKE PIN -> per-instance encrypted token in ha_profiles.json).
# Optional manual global API_TOKEN fallback (leave empty to use per-instance pairing only).
API_PORT=8099
API_TOKEN=""
MDNS_ENABLED=1
# Allow Home Assistant to push app updates over POST /api/update (0 = off, 1 = on; requires an active paired HA instance or API_TOKEN)
ALLOW_REMOTE_UPDATE=0
# Blocked client IPs (comma-separated, managed via Menu -> Options -> HA Instances)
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
