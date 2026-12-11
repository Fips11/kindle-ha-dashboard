#!/usr/bin/env bash
# Installs ha_dashboard onto a Kindle mounted as USB Mass Storage (Linux/macOS).
set -euo pipefail

MOUNT_POINT=""
ENV_FILE=""
HA_URL=""
HA_TOKEN=""
DASHBOARD_PATH=""
ENABLE_AUTOSTART_FLAG=0
NON_INTERACTIVE=0

usage() {
  cat <<'EOF'
Usage: install_usb.sh [OPTIONS]
  --mount PATH               Kindle USB mount path (auto-detected if omitted)
  --env-file PATH            .env file with HOMEASSISTANT_URL & HOMEASSISTANT_TOKEN
  --ha-url URL               Home Assistant URL
  --ha-token TOKEN           Home Assistant Long-Lived Access Token
  --dashboard-path PATH      HA_DASHBOARD_PATH (default: kindle-dashboard)
  --enable-autostart-flag    Create empty autostart flag on Kindle
  --non-interactive          Do not prompt if HA_URL/HA_TOKEN are empty
  -h, --help                 Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mount) MOUNT_POINT="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --ha-url) HA_URL="$2"; shift 2 ;;
    --ha-token) HA_TOKEN="$2"; shift 2 ;;
    --dashboard-path) DASHBOARD_PATH="$2"; shift 2 ;;
    --enable-autostart-flag) ENABLE_AUTOSTART_FLAG=1; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_EXT_DIR="$PROJECT_ROOT/extensions/ha_dashboard"

if [[ -z "$MOUNT_POINT" ]]; then
  for base in "/media/$USER" "/media" "/run/media/$USER" "/run/media" "/mnt" "/Volumes"; do
    [[ -d "$base" ]] || continue
    for cand in "$base"/*; do
      [[ -d "$cand" ]] || continue
      if [[ -d "$cand/documents" && ( -d "$cand/extensions" || -d "$cand/system" ) ]]; then
        MOUNT_POINT="$cand"
        break 2
      fi
    done
  done
fi

if [[ -z "$MOUNT_POINT" || ! -d "$MOUNT_POINT" ]]; then
  echo "Kein Kindle-USB-Mount gefunden. Bitte --mount <Pfad> angeben." >&2
  exit 1
fi

if [[ -n "$ENV_FILE" && -f "$ENV_FILE" ]]; then
  while IFS='=' read -r k v; do
    k="${k// /}"
    v="${v%$'\r'}"
    v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    if [[ "$k" == "HOMEASSISTANT_URL" && -z "$HA_URL" ]]; then
      HA_URL="${v%/}"
    elif [[ "$k" == "HOMEASSISTANT_TOKEN" && -z "$HA_TOKEN" ]]; then
      HA_TOKEN="$v"
    fi
  done < <(grep -E '^\s*(HOMEASSISTANT_URL|HOMEASSISTANT_TOKEN)\s*=' "$ENV_FILE" || true)
fi

if [[ -z "$HA_URL" && "$NON_INTERACTIVE" -eq 0 ]]; then
  read -r -p "Home Assistant URL (z. B. http://192.168.178.204): " HA_URL
  HA_URL="${HA_URL%/}"
fi
if [[ -z "$HA_TOKEN" && "$NON_INTERACTIVE" -eq 0 ]]; then
  read -r -p "Home Assistant Long-Lived Access Token: " HA_TOKEN
fi

DEST_EXT_DIR="$MOUNT_POINT/extensions/ha_dashboard"
mkdir -p "$DEST_EXT_DIR/bin"
rm -rf "$DEST_EXT_DIR/buttons.json" "$DEST_EXT_DIR/upstart" "$DEST_EXT_DIR/dashboard.log"

python3 - "$LOCAL_EXT_DIR" "$DEST_EXT_DIR" "$HA_URL" "$HA_TOKEN" "$DASHBOARD_PATH" "$ENABLE_AUTOSTART_FLAG" <<'PY'
import os, re, sys

src_dir, dst_dir, ha_url, ha_token, dash_path, flag = sys.argv[1:7]
count = 0
for root, dirs, files in os.walk(src_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        if name.endswith((".pyc", ".pyo", ".log")):
            continue
        full = os.path.join(root, name)
        rel = os.path.relpath(full, src_dir).replace("\\", "/")
        dst = os.path.join(dst_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(full, "r", encoding="utf-8") as fh:
            txt = fh.read().replace("\r\n", "\n")
        if rel == "config.sh":
            if ha_url:
                txt = re.sub(r'(?m)^HA_URL=".*"$', f'HA_URL="{ha_url.rstrip("/")}"', txt)
                txt = re.sub(r'(?m)^HA_PROBE_URL=".*"$', f'HA_PROBE_URL="{ha_url.rstrip("/")}/"', txt)
            if ha_token:
                txt = re.sub(r'(?m)^HA_TOKEN=".*"$', f'HA_TOKEN="{ha_token}"', txt)
            if dash_path:
                txt = re.sub(r'(?m)^HA_DASHBOARD_PATH=".*"$', f'HA_DASHBOARD_PATH="{dash_path}"', txt)
        with open(dst, "wb") as fh:
            fh.write(txt.encode("utf-8"))
        count += 1

if flag == "1":
    with open(os.path.join(dst_dir, "autostart"), "wb") as fh:
        pass

print(f"USB-Installation abgeschlossen: {dst_dir} ({count} Dateien, UNIX-LF)")
PY

sync
echo "Nächste Schritte: Kindle sauber aushängen (umount/eject), in KUAL 'Touch-Dashboard starten' und optional 'Autostart-Dienst installieren' wählen."
