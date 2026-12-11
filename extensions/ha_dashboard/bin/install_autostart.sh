#!/bin/sh
# On-device Upstart autostart installer for HA Dashboard on Kindle (FW 5.x)
# Works from KUAL, KOReader terminal, kterm, or SSH. Always remounts / as read-only.

EXT_DIR="/mnt/us/extensions/ha_dashboard"
UPSTART_DIR="/etc/upstart"
UNIT_FILE="${UPSTART_DIR}/ha-dashboard.conf"
AUTOSTART_FLAG="${EXT_DIR}/autostart"
LOG_FILE="/tmp/ha_dashboard.log"

MNTROOT=""
for _cand in /usr/sbin/mntroot /sbin/mntroot "$(command -v mntroot 2>/dev/null || true)"; do
    if [ -n "$_cand" ] && [ -x "$_cand" ]; then
        MNTROOT="$_cand"
        break
    fi
done

FBINK=""
for _cand in /mnt/us/usbnet/bin/fbink /usr/bin/fbink /mnt/us/libkh/bin/fbink "$(command -v fbink 2>/dev/null || true)"; do
    if [ -n "$_cand" ] && [ -x "$_cand" ]; then
        FBINK="$_cand"
        break
    fi
done

banner() {
    if [ -n "$FBINK" ]; then
        "$FBINK" -q -m -p -y -2 "HA Dashboard: $1" >/dev/null 2>&1 || true
    fi
}

log_msg() {
    printf '%s [AUTOSTART] %s\n' "$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo 'now')" "$1" >>"$LOG_FILE" 2>/dev/null || true
    printf '%s\n' "$1"
}

unit_content() {
    cat <<'EOF'
description "HA E-Ink Touch Dashboard Autostart"

start on framework_ready
stop on stopping framework

script
	EXT_DIR="/mnt/us/extensions/ha_dashboard"
	if [ -f "${EXT_DIR}/autostart" ] && [ -f "${EXT_DIR}/bin/dashboard.sh" ]; then
		/bin/sh "${EXT_DIR}/bin/dashboard.sh" autostart_boot </dev/null >>/tmp/ha_dashboard.log 2>&1 &
	fi
	exit 0
end script
EOF
}

is_rootfs_ro() {
    mount 2>/dev/null | grep -E ' on / .*\(ro[,)]' >/dev/null 2>&1
}

check_prereqs() {
    if [ ! -d "$UPSTART_DIR" ]; then
        log_msg "FEHLER: $UPSTART_DIR existiert nicht (Upstart wird auf diesem Kindle nicht unterstützt)."
        banner "Upstart nicht unterstützt"
        exit 1
    fi
    if [ -z "$MNTROOT" ]; then
        log_msg "FEHLER: mntroot nicht gefunden."
        banner "mntroot nicht gefunden"
        exit 1
    fi
}

do_install() {
    check_prereqs
    tmp_unit="/tmp/ha-dashboard.conf.$$"
    unit_content >"$tmp_unit"

    if [ -f "$UNIT_FILE" ] && cmp -s "$tmp_unit" "$UNIT_FILE" 2>/dev/null; then
        rm -f "$tmp_unit"
        touch "$AUTOSTART_FLAG"
        log_msg "Upstart-Dienst bereits aktuell; Autostart-Flag aktiv."
        banner "Autostart bereits installiert"
        return 0
    fi

    rc=0
    "$MNTROOT" rw >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then
        cp -f "$tmp_unit" "$UNIT_FILE" && chmod 644 "$UNIT_FILE" || rc=$?
    fi
    "$MNTROOT" ro >/dev/null 2>&1 || true
    rm -f "$tmp_unit"

    if [ "$rc" -ne 0 ]; then
        log_msg "FEHLER: Konnte $UNIT_FILE nicht schreiben (rc=$rc)."
        banner "Autostart-Fehler (rc=$rc)"
        return "$rc"
    fi

    if ! is_rootfs_ro; then
        log_msg "WARNUNG: rootfs nicht als ro erkannt — bitte 'mount' prüfen!"
    fi

    touch "$AUTOSTART_FLAG"
    log_msg "Upstart-Autostart installiert ($UNIT_FILE) und Flag gesetzt ($AUTOSTART_FLAG)."
    banner "Autostart-Dienst installiert"
    return 0
}

do_uninstall() {
    rm -f "$AUTOSTART_FLAG"
    if [ ! -f "$UNIT_FILE" ]; then
        log_msg "Kein Upstart-Dienst vorhanden; Autostart-Flag entfernt."
        banner "Autostart deaktiviert"
        return 0
    fi

    check_prereqs
    rc=0
    "$MNTROOT" rw >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then
        rm -f "$UNIT_FILE" || rc=$?
    fi
    "$MNTROOT" ro >/dev/null 2>&1 || true

    if [ "$rc" -ne 0 ]; then
        log_msg "FEHLER: Konnte $UNIT_FILE nicht entfernen (rc=$rc)."
        banner "Deinstallation fehlgeschlagen"
        return "$rc"
    fi

    log_msg "Upstart-Dienst entfernt ($UNIT_FILE)."
    banner "Autostart-Dienst entfernt"
    return 0
}

do_status() {
    if [ -f "$UNIT_FILE" ]; then
        echo "Upstart-Dienst: INSTALLED ($UNIT_FILE)"
    else
        echo "Upstart-Dienst: NOT_INSTALLED"
    fi
    if [ -f "$AUTOSTART_FLAG" ]; then
        echo "Autostart-Flag: ENABLED ($AUTOSTART_FLAG)"
    else
        echo "Autostart-Flag: DISABLED"
    fi
    mount 2>/dev/null | grep ' on / ' || true
}

case "${1:-status}" in
    install)
        do_install
        ;;
    uninstall)
        do_uninstall
        ;;
    status)
        do_status
        ;;
    *)
        echo "Usage: $0 {install|uninstall|status}" >&2
        exit 2
        ;;
esac
