#!/bin/sh
# KUAL Extension "HA Dashboard" - Client controller for Kindle (FW 5.x)
# Uses USBNet FBInk (-g image output), curl (ETag/304), and Python 3 (Touch/Demo).

EXT_DIR="/mnt/us/extensions/ha_dashboard"
CFG_FILE="${EXT_DIR}/config.sh"
FBINK=""
CURL=""
PYTHON=""
WLAN_IFACE=""

# Defaults, overridden by config.sh
UI_LANG="en"
HA_URL="http://homeassistant.local:8123"
HA_PROBE_URL=""
HA_DASHBOARD_PATH="kindle-dashboard"
SLEEP_DASHBOARD_PATH=""
DASHBOARD_URL=""
AUTH_HEADER=""
REFRESH_INTERVAL_SEC=300
SLEEP_MODE="rtcwake"
SLEEP_INTERVAL_SEC=300
SLEEP_GRACE_SEC=20
SLEEP_FRONTLIGHT_LEVEL="0"
SLEEP_RTC_DEVICE="/dev/rtc1"
ON_CHARGE_START="wake_interactive"
ON_CHARGE_END="wake_interactive"
AUTOSTART_MODE="interactive"
FRONTLIGHT_LEVEL=""
FRONTLIGHT_MAX=24
API_PORT=8099
MDNS_ENABLED=1
FBINK_BIN=""
LOG_FILE="/tmp/ha_dashboard.log"
LOG_MAX_BYTES=262144

PID_FILE="/tmp/ha_dashboard.pid"
TOUCH_PID_FILE="/tmp/ha_dashboard_touch.pid"
SLEEP_PID_FILE="/tmp/ha_dashboard_sleep.pid"
SLEEP_STARTED_FILE="/tmp/ha_dashboard_sleep_started.ts"
AUTOSTART_FLAG="${EXT_DIR}/autostart"
IMG_FILE="/tmp/ha_dashboard.png"
ETAG_FILE="/tmp/ha_dashboard.etag"
HDR_FILE="/tmp/ha_dashboard_headers.txt"

if [ -f "$CFG_FILE" ]; then
    # shellcheck source=/dev/null
    . "$CFG_FILE"
fi
if [ -f /mnt/us/.eink-sdk/control/activate ]; then
    if [ ! -f /var/run/eink-sdk/.active ] || [ ! -f /var/run/eink-sdk/usr/bin/fbink ]; then
        /bin/sh /mnt/us/.eink-sdk/control/activate >>"$LOG_FILE" 2>&1 || true
    fi
fi
HA_PROBE_URL="${HA_PROBE_URL:-${HA_URL%/}/}"

detect_tools() {
    for _cand in "$FBINK_BIN" /var/run/eink-sdk/usr/bin/fbink /mnt/us/.eink-sdk/usr/bin/fbink /mnt/us/usbnet/bin/fbink /usr/bin/fbink /mnt/us/bin/fbink /mnt/us/libkh/bin/fbink "$(command -v fbink 2>/dev/null || true)"; do
        if [ -n "$_cand" ] && [ -f "$_cand" ]; then
            if [ -x "$_cand" ] || "$_cand" -v >/dev/null 2>&1; then
                if ! "$_cand" -v 2>&1 | grep -q "Image=No"; then
                    FBINK="$_cand"
                    break
                fi
                [ -z "$FBINK" ] && FBINK="$_cand"
            fi
        fi
    done
    FBINK="${FBINK:-/mnt/us/usbnet/bin/fbink}"

    for _cand in /mnt/us/usbnet/bin/curl /usr/bin/curl "$(command -v curl 2>/dev/null || true)"; do
        if [ -n "$_cand" ] && [ -x "$_cand" ]; then
            CURL="$_cand"
            break
        fi
    done
    CURL="${CURL:-curl}"

    for _cand in /usr/bin/python3 /mnt/us/python3/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
        if [ -n "$_cand" ] && [ -x "$_cand" ]; then
            PYTHON="$_cand"
            break
        fi
    done
    PYTHON="${PYTHON:-python3}"

    WLAN_IFACE="$(route -n 2>/dev/null | awk '$1=="0.0.0.0" { print $8; exit }')"
    if [ -z "$WLAN_IFACE" ]; then
        for _ifc in wlan0 mlan0 eth0; do
            if [ -e "/sys/class/net/$_ifc" ]; then
                WLAN_IFACE="$_ifc"
                break
            fi
        done
    fi
    WLAN_IFACE="${WLAN_IFACE:-wlan0}"
}

detect_tools

rotate_log() {
    [ -f "$LOG_FILE" ] || return 0
    _sz="$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)"
    case "$_sz" in
        ''|*[!0-9]*) _sz=0 ;;
    esac
    if [ "$_sz" -ge "${LOG_MAX_BYTES:-262144}" ]; then
        mv -f "$LOG_FILE" "${LOG_FILE}.1" 2>/dev/null || true
    fi
}

log_msg() {
    rotate_log
    printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2" >> "$LOG_FILE" 2>/dev/null
    printf '[%s] %s\n' "$1" "$2"
}

banner_msg() {
    "$FBINK" -q -m -p -y -2 "HA Dashboard: $1" >/dev/null 2>&1 || true
}

ensure_firewall() {
    command -v iptables >/dev/null 2>&1 || return 0
    _api_port="${API_PORT:-8099}"
    _ifc="${WLAN_IFACE:-wlan0}"
    if ! iptables -S INPUT 2>/dev/null | grep -q " -i ${_ifc} .* --dport ${_api_port} "; then
        iptables -I INPUT -i "$_ifc" -p tcp --dport "$_api_port" -j ACCEPT >/dev/null 2>&1 || true
        log_msg "INFO" "Firewall opened: $_ifc TCP $_api_port"
    fi
    if [ "${MDNS_ENABLED:-1}" = "1" ] && ! iptables -S INPUT 2>/dev/null | grep -q " -i ${_ifc} .* --dport 5353 "; then
        iptables -I INPUT -i "$_ifc" -p udp --dport 5353 -j ACCEPT >/dev/null 2>&1 || true
        log_msg "INFO" "Firewall opened: $_ifc UDP 5353 (mDNS)"
    fi
}

is_valid_png() {
    [ -f "$1" ] || return 1
    "$PYTHON" -c 'import sys; d=open(sys.argv[1],"rb").read(8); sys.exit(0 if d==b"\x89PNG\r\n\x1a\n" else 1)' "$1" 2>/dev/null
}

render_image() {
    img_path="$1"
    if ! is_valid_png "$img_path"; then
        log_msg "ERROR" "Invalid PNG file: $img_path"
        return 1
    fi
    "$FBINK" -q -c -f -g "file=${img_path},halign=CENTER,valign=CENTER" >/dev/null 2>&1
    rc=$?
    if [ "$rc" -ne 0 ]; then
        log_msg "ERROR" "FBInk render failed (rc=$rc)"
        return "$rc"
    fi
    log_msg "INFO" "Rendered image to E-Ink: $img_path"
    return 0
}

extract_http_code() {
    awk 'toupper($1) ~ /^HTTP\// { code=$2 } END { print code }' "$1" 2>/dev/null
}

extract_etag() {
    awk 'BEGIN{IGNORECASE=1} /^etag:/ { sub(/^[^:]+:[[:space:]]*/, ""); gsub(/\r/, ""); val=$0 } END { print val }' "$1" 2>/dev/null
}

do_fetch() {
    target_url="${DASHBOARD_URL_OVERRIDE:-$DASHBOARD_URL}"
    if [ -z "$target_url" ]; then
        log_msg "INFO" "DASHBOARD_URL is empty"
        banner_msg "DASHBOARD_URL not set"
        return 1
    fi

    tmp_img="${IMG_FILE}.tmp"
    rm -f "$tmp_img" "$HDR_FILE"

    old_etag=""
    if [ -f "$ETAG_FILE" ]; then
        old_etag="$(cat "$ETAG_FILE" 2>/dev/null)"
    fi

    if [ -n "$old_etag" ] && [ -n "$AUTH_HEADER" ]; then
        "$CURL" -sS -L --connect-timeout 5 --max-time 20 -D "$HDR_FILE" -o "$tmp_img" \
            -H "If-None-Match: $old_etag" -H "$AUTH_HEADER" "$target_url"
    elif [ -n "$old_etag" ]; then
        "$CURL" -sS -L --connect-timeout 5 --max-time 20 -D "$HDR_FILE" -o "$tmp_img" \
            -H "If-None-Match: $old_etag" "$target_url"
    elif [ -n "$AUTH_HEADER" ]; then
        "$CURL" -sS -L --connect-timeout 5 --max-time 20 -D "$HDR_FILE" -o "$tmp_img" \
            -H "$AUTH_HEADER" "$target_url"
    else
        "$CURL" -sS -L --connect-timeout 5 --max-time 20 -D "$HDR_FILE" -o "$tmp_img" \
            "$target_url"
    fi
    curl_rc=$?

    if [ "$curl_rc" -ne 0 ]; then
        rm -f "$tmp_img"
        log_msg "WARN" "curl error (rc=$curl_rc) for $target_url"
        banner_msg "Fetch error (curl $curl_rc)"
        return "$curl_rc"
    fi

    http_code="$(extract_http_code "$HDR_FILE")"
    if [ "$http_code" = "304" ]; then
        rm -f "$tmp_img"
        log_msg "INFO" "HTTP 304 Not Modified - redraw skipped"
        return 0
    fi

    if [ "$http_code" != "200" ]; then
        rm -f "$tmp_img"
        log_msg "WARN" "Unexpected HTTP status $http_code from $target_url"
        banner_msg "HTTP error $http_code"
        return 1
    fi

    if ! is_valid_png "$tmp_img"; then
        rm -f "$tmp_img"
        log_msg "ERROR" "Response from $target_url is not a valid PNG"
        return 1
    fi

    mv -f "$tmp_img" "$IMG_FILE"
    new_etag="$(extract_etag "$HDR_FILE")"
    if [ -n "$new_etag" ]; then
        printf '%s' "$new_etag" > "$ETAG_FILE"
        log_msg "INFO" "HTTP 200 OK - ETag saved: $new_etag"
    else
        rm -f "$ETAG_FILE"
        log_msg "INFO" "HTTP 200 OK - without ETag"
    fi

    render_image "$IMG_FILE"
}

pid_alive() {
    _pf="$1"
    _match="${2:-}"
    [ -f "$_pf" ] || return 1
    _p="$(cat "$_pf" 2>/dev/null)"
    [ -n "$_p" ] && kill -0 "$_p" 2>/dev/null || return 1
    if [ -n "$_match" ] && [ -r "/proc/${_p}/cmdline" ]; then
        tr '\0' ' ' < "/proc/${_p}/cmdline" 2>/dev/null | grep -q "$_match"
        return $?
    fi
    return 0
}

is_running() {
    pid_alive "$PID_FILE" "dashboard.sh"
}

is_touch_running() {
    pid_alive "$TOUCH_PID_FILE" "touch_dashboard.py"
}

is_sleep_running() {
    pid_alive "$SLEEP_PID_FILE" "dashboard.sh"
}

sleep_wifi_off() {
    lipc-set-prop -i com.lab126.wifid enable 0 >/dev/null 2>&1 || true
    _w=0
    while [ "$_w" -lt 4 ]; do
        _en="$(lipc-get-prop com.lab126.wifid enable 2>/dev/null || echo 0)"
        if [ "$_en" = "0" ] && ! ifconfig "${WLAN_IFACE:-wlan0}" 2>/dev/null | grep -q "inet addr:"; then
            break
        fi
        sleep 1
        _w=$((_w + 1))
    done
    sleep 2
}

sleep_wifi_on() {
    _en="$(lipc-get-prop com.lab126.wifid enable 2>/dev/null || echo 1)"
    if [ "$_en" != "1" ]; then
        lipc-set-prop -i com.lab126.wifid enable 1 >/dev/null 2>&1 || true
    fi
}

wait_for_wifi() {
    _ifc="${WLAN_IFACE:-wlan0}"
    _url="${HA_URL:-}"
    _w=0
    while [ "$_w" -lt 25 ]; do
        if [ "$_w" -eq 10 ]; then
            lipc-set-prop -i com.lab126.wifid enable 1 >/dev/null 2>&1 || true
        elif [ "$_w" -eq 18 ] && ! ifconfig "$_ifc" 2>/dev/null | grep -q "inet addr:"; then
            log_msg "WARN" "Wi-Fi still down after 18s -> restarting wifid"
            initctl restart wifid >/dev/null 2>&1 || true
            lipc-set-prop -i com.lab126.wifid enable 1 >/dev/null 2>&1 || true
        fi

        if ifconfig "$_ifc" 2>/dev/null | grep -q "inet addr:"; then
            _cm="$(lipc-get-prop com.lab126.wifid cmState 2>/dev/null || echo CONNECTED)"
            if [ "$_cm" = "CONNECTED" ] || [ -z "$_cm" ]; then
                if [ -z "$_url" ]; then
                    return 0
                fi
                if "$PYTHON" -c '
import socket, sys, urllib.parse
u = urllib.parse.urlparse(sys.argv[1])
host = u.hostname
port = u.port or (443 if u.scheme == "https" else 80)
if not host:
    sys.exit(0)
s = socket.create_connection((host, port), timeout=1.5)
s.close()
' "$_url" 2>/dev/null; then
                    return 0
                fi
            fi
        fi
        sleep 1
        _w=$((_w + 1))
    done
    return 1
}

detect_rtc_device() {
    if [ -n "${SLEEP_RTC_DEVICE:-}" ] && [ -e "$SLEEP_RTC_DEVICE" ]; then
        printf '%s' "$SLEEP_RTC_DEVICE"
        return 0
    fi
    for _rtc in /dev/rtc1 /dev/rtc0; do
        if [ -e "$_rtc" ]; then
            printf '%s' "$_rtc"
            return 0
        fi
    done
    printf '%s' ""
}

read_charger_present() {
    for _p in /sys/class/power_supply/max77696-charger/present /sys/class/power_supply/mc13892_charger/present /sys/class/power_supply/*/present /sys/class/power_supply/*/online; do
        if [ -r "$_p" ]; then
            _val="$(cat "$_p" 2>/dev/null | tr -d '[:space:]')"
            if [ "$_val" = "0" ] || [ "$_val" = "1" ]; then
                printf '%s' "$_val"
                return 0
            fi
        fi
    done
    printf '%s' ""
    return 1
}

read_onkey_count() {
    if [ -r /proc/interrupts ]; then
        awk '/onkey_press|onkey_rel/ { s += $2; found = 1 } END { if (found) print s }' /proc/interrupts 2>/dev/null
    fi
}

cleanup_sleep_loop() {
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 0 >/dev/null 2>&1 || true
    rm -f "$SLEEP_PID_FILE" "$SLEEP_STARTED_FILE"
    log_msg "INFO" "Sleep Display stopped (preventScreenSaver=0)"
}

switch_to_interactive() {
    _reason="${1:-wakeup}"
    log_msg "INFO" "Switching to Interactive Dashboard (reason=${_reason})"
    trap - TERM INT EXIT
    rm -f "$SLEEP_PID_FILE" "$SLEEP_STARTED_FILE"
    lipc-set-prop -i com.lab126.powerd wakeUp 1 >/dev/null 2>&1 || true
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 1 >/dev/null 2>&1 || true
    wait_for_wifi || true
    do_touch
    exit 0
}

classify_sleep_event() {
    _ok_b="$1"
    _ok_a="$2"
    _cg_b="$3"
    _cg_a="$4"
    if [ -n "$_ok_b" ] && [ -n "$_ok_a" ] && [ "$_ok_b" != "$_ok_a" ]; then
        printf 'wake_interactive'
        return 0
    fi
    if [ -n "$_cg_b" ] && [ -n "$_cg_a" ] && [ "$_cg_b" != "$_cg_a" ]; then
        if [ "$_cg_a" = "1" ]; then
            _act="${ON_CHARGE_START:-wake_interactive}"
        else
            _act="${ON_CHARGE_END:-wake_interactive}"
        fi
        case "$_act" in
            wake_interactive) printf 'wake_interactive' ;;
            sync_only)        printf 'sync_only' ;;
            *)                printf 'stay_sleep' ;;
        esac
        return 0
    fi
    printf 'none'
    return 0
}

do_sleep_once() {
    SLEEP_FIRST_CYCLE="${1:-0}" "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --render-sleep
}

interruptible_sleep() {
    _secs="$1"
    [ "$_secs" -gt 0 ] 2>/dev/null || return 0
    sleep "$_secs" &
    _spid=$!
    wait "$_spid" 2>/dev/null || true
}

# Light-sleep polling loop until target UNIX timestamp; returns:
#   0 = deadline reached, 10 = wake_interactive, 11 = sync_only
light_sleep_until() {
    _target_ts="$1"
    _ls_onkey="$(read_onkey_count || true)"
    _ls_chg="$(read_charger_present || true)"
    while true; do
        _now_ts="$(date +%s)"
        if [ "$_now_ts" -ge "$_target_ts" ]; then
            return 0
        fi
        sleep 1
        _cur_onkey="$(read_onkey_count || true)"
        _cur_chg="$(read_charger_present || true)"
        _ev="$(classify_sleep_event "$_ls_onkey" "$_cur_onkey" "$_ls_chg" "$_cur_chg")"
        [ -n "$_cur_onkey" ] && _ls_onkey="$_cur_onkey"
        [ -n "$_cur_chg" ] && _ls_chg="$_cur_chg"
        case "$_ev" in
            wake_interactive)
                log_msg "INFO" "Light-sleep wakeup event (onkey=${_cur_onkey:-none}, chg=${_cur_chg:-none})"
                return 10
                ;;
            sync_only)
                log_msg "INFO" "Light-sleep charger event action=sync_only (chg=${_cur_chg:-none})"
                return 11
                ;;
            stay_sleep)
                log_msg "INFO" "Light-sleep charger event ignored (chg=${_cur_chg:-none})"
                ;;
        esac
    done
}

# Deep-sleep (rtcwake -m mem) loop until target UNIX timestamp with hardware-event
# classification, 1s VBUS debounce, and clean light-sleep fallback on repeated aborts.
# Returns: 0 = deadline reached, 10 = wake_interactive, 11 = sync_only
deep_sleep_until() {
    _target_ts="$1"
    _rtc="$2"
    _aborts=0
    while true; do
        _now_ts="$(date +%s)"
        _rem=$((_target_ts - _now_ts))
        if [ "$_rem" -le 5 ]; then
            return 0
        fi
        sync
        _ok_before="$(read_onkey_count || true)"
        _cg_before="$(read_charger_present || true)"
        _t0="$(date +%s)"
        /usr/sbin/rtcwake -d "$_rtc" -m mem -s "$_rem" >/dev/null 2>&1
        _rtc_rc=$?
        _t1="$(date +%s)"
        _slept=$((_t1 - _t0))

        _ok_after="$(read_onkey_count || true)"
        _cg_after="$(read_charger_present || true)"
        _ev="$(classify_sleep_event "$_ok_before" "$_ok_after" "$_cg_before" "$_cg_after")"

        # Allow 1s for PMIC/VBUS workqueue debounce if woken early without immediate sysfs flip
        if [ "$_ev" = "none" ] && [ "$_t1" -lt $((_target_ts - 5)) ]; then
            sleep 1
            _ok_after="$(read_onkey_count || true)"
            _cg_after="$(read_charger_present || true)"
            _ev="$(classify_sleep_event "$_ok_before" "$_ok_after" "$_cg_before" "$_cg_after")"
        fi

        case "$_ev" in
            wake_interactive)
                log_msg "INFO" "Deep-sleep wakeup event (onkey=${_ok_before}->${_ok_after}, chg=${_cg_before}->${_cg_after}, slept=${_slept}s)"
                return 10
                ;;
            sync_only)
                log_msg "INFO" "Deep-sleep charger event action=sync_only (chg=${_cg_before}->${_cg_after}, slept=${_slept}s)"
                return 11
                ;;
            stay_sleep)
                log_msg "INFO" "Deep-sleep charger event ignored (chg=${_cg_before}->${_cg_after}, slept=${_slept}s) -> continuing sleep"
                _aborts=0
                continue
                ;;
        esac

        # Fallback for non-PW2 devices that lack an onkey counter in /proc/interrupts
        if [ -z "$_ok_before" ] && [ "$_rtc_rc" -eq 0 ] && [ "$_slept" -ge 5 ] && [ "$_t1" -lt $((_target_ts - 10)) ]; then
            log_msg "INFO" "Early wakeup fallback (no onkey counter, slept=${_slept}s < ${_rem}s)"
            return 10
        fi

        if [ "$(date +%s)" -ge $((_target_ts - 5)) ]; then
            return 0
        fi

        _aborts=$((_aborts + 1))
        _rem_now=$((_target_ts - $(date +%s)))
        log_msg "INFO" "Kernel suspend abort #${_aborts}/3 (rc=${_rtc_rc}, slept=${_slept}s, chg=${_cg_after:-none}, rem=${_rem_now}s)"
        if [ "$_aborts" -ge 3 ]; then
            log_msg "WARN" "Deep sleep unavailable after 3 aborts -> falling back to light sleep for remaining ${_rem_now}s"
            light_sleep_until "$_target_ts"
            return $?
        fi
        sleep 1
    done
}

do_sleep_loop() {
    trap '' HUP
    trap 'cleanup_sleep_loop; exit 0' TERM INT EXIT
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 1 >/dev/null 2>&1 || true
    if [ -n "${SLEEP_FRONTLIGHT_LEVEL:-}" ]; then
        lipc-set-prop -i com.lab126.powerd flIntensity "$SLEEP_FRONTLIGHT_LEVEL" >/dev/null 2>&1 || true
    fi
    date +%s > "$SLEEP_STARTED_FILE" 2>/dev/null || true
    _rtc_dev="$(detect_rtc_device)"
    _first_cycle=1
    log_msg "INFO" "Sleep Display loop started (PID=$$, dashboard=${SLEEP_DASHBOARD_PATH:-$HA_DASHBOARD_PATH}, interval=${SLEEP_INTERVAL_SEC:-300}s, grace=${SLEEP_GRACE_SEC:-20}s, mode=${SLEEP_MODE}, rtc=${_rtc_dev:-none})"

    while true; do

        sleep_wifi_on
        lipc-set-prop -i com.lab126.powerd wakeUp 1 >/dev/null 2>&1 || true
        lipc-set-prop -i com.lab126.powerd preventScreenSaver 1 >/dev/null 2>&1 || true
        lipc-set-prop -i com.lab126.powerd deferSuspend 60000 >/dev/null 2>&1 || true
        wait_for_wifi || log_msg "WARN" "Wi-Fi not ready before Sleep Display render"
        do_sleep_once "$_first_cycle"
        rc=$?
        if [ "$rc" -eq 10 ]; then
            switch_to_interactive "ha_sleep_mode_off"
        elif [ "$rc" -ne 0 ]; then
            log_msg "WARN" "Sleep Display render failed (rc=$rc)"
        fi

        # Reload config in case HA wakeup pull updated sleep/charge settings
        if [ -f "$CFG_FILE" ]; then
            # shellcheck source=/dev/null
            . "$CFG_FILE"
        fi
        _interval="${SLEEP_INTERVAL_SEC:-${REFRESH_INTERVAL_SEC:-300}}"
        _grace="${SLEEP_GRACE_SEC:-20}"

        # Initial grace window (interruptible on power button or charger event)
        if [ "$_first_cycle" -eq 1 ] && [ "$_grace" -gt 0 ] 2>/dev/null; then
            lipc-set-prop -i com.lab126.powerd deferSuspend $(( (_grace + 15) * 1000 )) >/dev/null 2>&1 || true
            log_msg "INFO" "Sleep Display initial grace window: ${_grace}s before suspend"
            _grace_end=$(( $(date +%s) + _grace ))
            light_sleep_until "$_grace_end"
            _grc=$?
            if [ "$_grc" -eq 10 ]; then
                switch_to_interactive "grace_wakeup_event"
            elif [ "$_grc" -eq 11 ]; then
                _first_cycle=0
                continue
            fi
        fi
        _first_cycle=0

        if [ -n "${SLEEP_FRONTLIGHT_LEVEL:-}" ]; then
            lipc-set-prop -i com.lab126.powerd flIntensity "$SLEEP_FRONTLIGHT_LEVEL" >/dev/null 2>&1 || true
        fi

        _deadline=$(( $(date +%s) + _interval ))
        if [ "${SLEEP_MODE:-rtcwake}" = "rtcwake" ] && [ -x /usr/sbin/rtcwake ] && [ -n "$_rtc_dev" ]; then
            sleep_wifi_off
            deep_sleep_until "$_deadline" "$_rtc_dev"
            _src=$?
            sleep_wifi_on
        else
            light_sleep_until "$_deadline"
            _src=$?
        fi

        if [ "$_src" -eq 10 ]; then
            switch_to_interactive "sleep_wakeup_event"
        fi
        # _src=0 (deadline reached) or _src=11 (sync_only) -> loop to next HA sync + Sleep render
    done
}

do_sleep_start() {
    stop_pidfile "$TOUCH_PID_FILE" "Interactive dashboard" "touch_dashboard.py" || true
    stop_pidfile "$PID_FILE" "Legacy static loop" "dashboard.sh" || true
    if is_sleep_running; then
        pid="$(cat "$SLEEP_PID_FILE")"
        log_msg "INFO" "Sleep Display already running (PID=$pid)"
        banner_msg "Sleep Display running (PID $pid)"
        return 0
    fi
    rm -f "$SLEEP_PID_FILE"
    /bin/sh "${EXT_DIR}/bin/dashboard.sh" _sleep_loop </dev/null >>"$LOG_FILE" 2>&1 &
    new_pid=$!
    printf '%s' "$new_pid" > "$SLEEP_PID_FILE"
    log_msg "INFO" "Sleep Display started (PID=$new_pid)"
    return 0
}

stop_pidfile() {
    _pf="$1"
    _label="$2"
    _match="${3:-}"
    if pid_alive "$_pf" "$_match"; then
        _pid="$(cat "$_pf")"
        kill "$_pid" 2>/dev/null || true
        sleep 1
        if kill -0 "$_pid" 2>/dev/null; then
            kill -9 "$_pid" 2>/dev/null || true
        fi
        log_msg "INFO" "$_label stopped (PID=$_pid)"
        rm -f "$_pf"
        return 0
    fi
    rm -f "$_pf"
    return 1
}

cleanup_loop() {
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 0 >/dev/null 2>&1 || true
    rm -f "$PID_FILE"
    log_msg "INFO" "Dashboard loop stopped (preventScreenSaver=0)"
}

do_loop() {
    trap '' HUP
    trap 'cleanup_loop; exit 0' TERM INT EXIT
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 1 >/dev/null 2>&1 || true
    if [ -n "$FRONTLIGHT_LEVEL" ]; then
        lipc-set-prop -i com.lab126.powerd flIntensity "$FRONTLIGHT_LEVEL" >/dev/null 2>&1 || true
    fi
    log_msg "INFO" "Dashboard loop started (PID=$$, interval=${REFRESH_INTERVAL_SEC}s, mode=${SLEEP_MODE})"

    while true; do
        do_fetch || true
        if [ "$SLEEP_MODE" = "rtcwake" ]; then
            sync
            /usr/sbin/rtcwake -d /dev/rtc1 -m mem -s "${REFRESH_INTERVAL_SEC:-300}" >/dev/null 2>&1 || sleep "${REFRESH_INTERVAL_SEC:-300}"
        else
            sleep "${REFRESH_INTERVAL_SEC:-300}"
        fi
    done
}

do_start() {
    stop_pidfile "$TOUCH_PID_FILE" "Interactive dashboard" "touch_dashboard.py" || true
    stop_pidfile "$SLEEP_PID_FILE" "Sleep Display" "dashboard.sh" || true
    if is_running; then
        pid="$(cat "$PID_FILE")"
        log_msg "INFO" "Dashboard loop already running (PID=$pid)"
        banner_msg "Already running (PID $pid)"
        return 0
    fi
    rm -f "$PID_FILE"
    /bin/sh "${EXT_DIR}/bin/dashboard.sh" _loop </dev/null >>"$LOG_FILE" 2>&1 &
    new_pid=$!
    printf '%s' "$new_pid" > "$PID_FILE"
    log_msg "INFO" "Background loop started (PID=$new_pid)"
    return 0
}

do_touch() {
    ensure_firewall
    stop_pidfile "$PID_FILE" "Legacy static loop" "dashboard.sh" || true
    stop_pidfile "$SLEEP_PID_FILE" "Sleep Display" "dashboard.sh" || true
    lipc-set-prop -i com.lab126.powerd wakeUp 1 >/dev/null 2>&1 || true
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 1 >/dev/null 2>&1 || true
    lipc-set-prop -i com.lab126.powerd deferSuspend 300000 >/dev/null 2>&1 || true
    if is_touch_running; then
        pid="$(cat "$TOUCH_PID_FILE")"
        log_msg "INFO" "Touch dashboard already running (PID=$pid)"
        banner_msg "Touch running (PID $pid)"
        return 0
    fi
    rm -f "$TOUCH_PID_FILE"
    "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" </dev/null >>"$LOG_FILE" 2>&1 &
    new_pid=$!
    printf '%s' "$new_pid" > "$TOUCH_PID_FILE"
    log_msg "INFO" "Touch dashboard started (PID=$new_pid)"
    return 0
}

do_stop() {
    stopped_any=0
    stop_pidfile "$PID_FILE" "Legacy static loop" "dashboard.sh" && stopped_any=1 || true
    stop_pidfile "$SLEEP_PID_FILE" "Sleep Display" "dashboard.sh" && stopped_any=1 || true
    stop_pidfile "$TOUCH_PID_FILE" "Interactive dashboard" "touch_dashboard.py" && stopped_any=1 || true
    if [ "$stopped_any" -eq 0 ]; then
        log_msg "INFO" "No active dashboard process"
    fi
    lipc-set-prop -i com.lab126.powerd preventScreenSaver 0 >/dev/null 2>&1 || true
    if [ "${QUIET_STATUS:-0}" != "1" ]; then
        banner_msg "Dashboard stopped"
    fi
}

do_autostart_on() {
    touch "$AUTOSTART_FLAG"
    log_msg "INFO" "Touch dashboard autostart enabled ($AUTOSTART_FLAG)"
    if [ "${QUIET_STATUS:-0}" != "1" ]; then
        banner_msg "Autostart enabled"
    fi
}

do_autostart_off() {
    rm -f "$AUTOSTART_FLAG"
    log_msg "INFO" "Touch dashboard autostart disabled"
    if [ "${QUIET_STATUS:-0}" != "1" ]; then
        banner_msg "Autostart disabled"
    fi
}

do_autostart_boot() {
    if [ ! -f "$AUTOSTART_FLAG" ]; then
        return 0
    fi
    _ifc="${WLAN_IFACE:-wlan0}"
    log_msg "INFO" "Autostart at boot started - waiting for awesome/$_ifc"
    waited=0
    while [ "$waited" -lt 25 ]; do
        if pidof awesome >/dev/null 2>&1 && ifconfig "$_ifc" 2>/dev/null | grep -q "inet addr:"; then
            break
        fi
        sleep 2
        waited=$((waited + 2))
    done
    sleep 5
    ensure_firewall
    if [ "${AUTOSTART_MODE:-interactive}" = "sleep" ]; then
        do_sleep_start
    else
        do_touch
    fi
}

do_status() {
    if is_running; then
        state="RUNNING (PID $(cat "$PID_FILE"))"
    else
        state="STOPPED"
    fi
    if is_touch_running; then
        t_state="RUNNING (PID $(cat "$TOUCH_PID_FILE"))"
    else
        t_state="STOPPED"
    fi
    if is_sleep_running; then
        s_state="RUNNING (PID $(cat "$SLEEP_PID_FILE"))"
    else
        s_state="STOPPED"
    fi
    if [ -f "$AUTOSTART_FLAG" ]; then
        a_state="ENABLED (${AUTOSTART_MODE:-interactive})"
    else
        a_state="DISABLED"
    fi
    batt="$(gasgauge-info -c 2>/dev/null || echo '?')"
    printf 'Interactive: %s\nSleep Display: %s (dashboard=%s, %s %ss)\nLegacy Loop: %s\nAutostart: %s\nLang: %s\nBattery: %s\n' \
        "$t_state" "$s_state" "${SLEEP_DASHBOARD_PATH:-$HA_DASHBOARD_PATH}" "$SLEEP_MODE" "${SLEEP_INTERVAL_SEC:-$REFRESH_INTERVAL_SEC}" \
        "$state" "$a_state" "${UI_LANG:-en}" "$batt"
    if [ -f "$LOG_FILE" ]; then
        echo "--- Recent log lines ---"
        tail -n 3 "$LOG_FILE"
    fi
    if [ "${QUIET_STATUS:-0}" != "1" ]; then
        banner_msg "Touch: $t_state | Sleep: $s_state"
    fi
}

case "${1:-status}" in
    touch)
        do_touch
        ;;
    sleep_start)
        do_sleep_start
        ;;
    sleep_once)
        do_sleep_once
        ;;
    _sleep_loop)
        do_sleep_loop
        ;;
    autostart_on)
        do_autostart_on
        ;;
    autostart_off)
        do_autostart_off
        ;;
    autostart_install)
        /bin/sh "${EXT_DIR}/bin/install_autostart.sh" install
        ;;
    autostart_uninstall)
        /bin/sh "${EXT_DIR}/bin/install_autostart.sh" uninstall
        ;;
    set_pattern)
        was_touch="${RESTART_AFTER_ENROLL:-0}"
        if is_touch_running; then
            was_touch=1
            stop_pidfile "$TOUCH_PID_FILE" "Touch dashboard" "touch_dashboard.py" || true
        fi
        if [ -n "${2:-}" ]; then
            "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --set-pattern-seq "$2"
            rc=$?
        else
            "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --set-pattern
            rc=$?
        fi
        if [ "$was_touch" -eq 1 ]; then
            do_touch
        fi
        exit "$rc"
        ;;
    clear_pattern)
        was_touch=0
        if is_touch_running; then
            was_touch=1
            stop_pidfile "$TOUCH_PID_FILE" "Touch dashboard" "touch_dashboard.py" || true
        fi
        "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --clear-pattern
        rc=$?
        if [ "$was_touch" -eq 1 ]; then
            do_touch
        elif [ "${QUIET_STATUS:-0}" != "1" ]; then
            banner_msg "Pattern removed"
        fi
        exit "$rc"
        ;;
    set_lang)
        was_touch=0
        if is_touch_running; then
            was_touch=1
            stop_pidfile "$TOUCH_PID_FILE" "Touch dashboard" "touch_dashboard.py" || true
        fi
        out_lang="$("$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --set-lang "${2:-toggle}")"
        rc=$?
        [ -n "$out_lang" ] && log_msg "INFO" "$out_lang"
        if [ "$was_touch" -eq 1 ]; then
            do_touch
        elif [ "$rc" -eq 0 ] && [ "${QUIET_STATUS:-0}" != "1" ]; then
            banner_msg "${out_lang:-Language updated}"
        fi
        exit "$rc"
        ;;
    add_ha)
        if [ -z "${2:-}" ] || [ -z "${3:-}" ]; then
            echo "Usage: $0 add_ha <ha_url> <ha_token> [dashboard_path]" >&2
            exit 2
        fi
        "$PYTHON" "${EXT_DIR}/bin/touch_dashboard.py" --add-ha "$2" --ha-token "$3" --dashboard-path "${4:-kindle-dashboard}"
        exit $?
        ;;
    autostart_boot)
        do_autostart_boot
        ;;
    fetch)
        do_fetch
        ;;
    start)
        do_start
        ;;
    stop)
        do_stop
        ;;
    status)
        do_status
        ;;
    _loop)
        do_loop
        ;;
    *)
        echo "Usage: $0 {touch|sleep_start|sleep_once|fetch|start|stop|status|set_pattern|clear_pattern|set_lang|add_ha|autostart_on|autostart_off|autostart_install|autostart_uninstall}" >&2
        exit 2
        ;;
esac
