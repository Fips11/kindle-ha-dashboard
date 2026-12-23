#!/usr/bin/env bash
# Installs ha_dashboard onto a Kindle mounted as USB Mass Storage (Linux/macOS).
set -euo pipefail

MOUNT_POINT=""
ENV_FILE=""
HA_URL=""
HA_TOKEN=""
DASHBOARD_PATH=""
ENABLE_AUTOSTART_FLAG=0
KEEP_CONFIG=0
NON_INTERACTIVE=0
ENV_EXPLICIT=0

usage() {
  cat <<'EOF'
Usage: install_usb.sh [OPTIONS]
  --mount PATH               Kindle USB mount path (auto-detected if omitted)
  --env-file PATH            .env file with HOMEASSISTANT_URL & HOMEASSISTANT_TOKEN
  --ha-url URL               Home Assistant URL
  --ha-token TOKEN           Home Assistant Long-Lived Access Token
  --dashboard-path PATH      HA_DASHBOARD_PATH (default: kindle-dashboard)
  --enable-autostart-flag    Create empty autostart flag on Kindle
  --keep-config              Preserve existing config.sh on Kindle if present
  --non-interactive          Do not prompt if HA_URL/HA_TOKEN are empty
  -h, --help                 Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mount) MOUNT_POINT="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; ENV_EXPLICIT=1; shift 2 ;;
    --ha-url) HA_URL="$2"; shift 2 ;;
    --ha-token) HA_TOKEN="$2"; shift 2 ;;
    --dashboard-path) DASHBOARD_PATH="$2"; shift 2 ;;
    --enable-autostart-flag) ENABLE_AUTOSTART_FLAG=1; shift ;;
    --keep-config) KEEP_CONFIG=1; shift ;;
    --non-interactive) NON_INTERACTIVE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_EXT_DIR="$PROJECT_ROOT/extensions/ha_dashboard"
REPO_ENV="$PROJECT_ROOT/.env"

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
  echo "No Kindle USB mount found. Please pass --mount <Path>." >&2
  exit 1
fi

load_env_file() {
  local f="$1"
  [[ -f "$f" ]] || return 0
  while IFS='=' read -r k v; do
    k="${k// /}"
    v="${v%$'\r'}"
    v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    case "$k" in
      HA_ENV_FILE) [[ "$ENV_EXPLICIT" -eq 0 && -z "$ENV_FILE" ]] && ENV_FILE="$v" ;;
      HOMEASSISTANT_URL) [[ -z "$HA_URL" ]] && HA_URL="${v%/}" ;;
      HOMEASSISTANT_TOKEN) [[ -z "$HA_TOKEN" ]] && HA_TOKEN="$v" ;;
    esac
  done < <(grep -E '^\s*[A-Za-z0-9_]+\s*=' "$f" || true)
}

load_env_file "$REPO_ENV"
if [[ -n "$ENV_FILE" ]]; then
  load_env_file "$ENV_FILE"
fi

if [[ -z "$HA_URL" && "$NON_INTERACTIVE" -eq 0 && "$KEEP_CONFIG" -eq 0 ]]; then
  read -r -p "Home Assistant URL (e.g. http://homeassistant.local:8123): " HA_URL
  HA_URL="${HA_URL%/}"
fi
if [[ -z "$HA_TOKEN" && "$NON_INTERACTIVE" -eq 0 && "$KEEP_CONFIG" -eq 0 ]]; then
  read -r -p "Home Assistant Long-Lived Access Token: " HA_TOKEN
fi
if [[ -n "$DASHBOARD_PATH" && ! "$DASHBOARD_PATH" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
  echo "Invalid --dashboard-path (allowed: 1-64 chars A-Z, a-z, 0-9, _, -)." >&2
  exit 2
fi

DEST_EXT_DIR="$MOUNT_POINT/extensions/ha_dashboard"
mkdir -p "$DEST_EXT_DIR/bin"
rm -rf "$DEST_EXT_DIR/buttons.json" "$DEST_EXT_DIR/upstart" "$DEST_EXT_DIR/dashboard.log"

python3 - "$LOCAL_EXT_DIR" "$DEST_EXT_DIR" "$HA_URL" "$HA_TOKEN" "$DASHBOARD_PATH" "$ENABLE_AUTOSTART_FLAG" "$KEEP_CONFIG" <<'PY'
import os, re, sys

src_dir, dst_dir, ha_url, ha_token, dash_path, flag, keep_config = sys.argv[1:8]
count = 0
for root, dirs, files in os.walk(src_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        if name.endswith((".pyc", ".pyo", ".log")):
            continue
        full = os.path.join(root, name)
        rel = os.path.relpath(full, src_dir).replace("\\", "/")
        dst = os.path.join(dst_dir, rel)
        if rel == "config.sh" and keep_config == "1" and os.path.exists(dst):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(full, "r", encoding="utf-8") as fh:
            txt = fh.read().replace("\r\n", "\n")
        if rel == "config.sh":
            if ha_url:
                safe_url = ha_url.rstrip("/").replace('"', '').replace('$', '').replace('`', '')
                txt = re.sub(r'(?m)^HA_URL=.*$', f'HA_URL="{safe_url}"', txt)
                txt = re.sub(r'(?m)^HA_PROBE_URL=.*$', f'HA_PROBE_URL="{safe_url}/"', txt)
            if ha_token:
                safe_tok = ha_token.replace('"', '').replace('$', '').replace('`', '')
                txt = re.sub(r'(?m)^HA_TOKEN=.*$', f'HA_TOKEN="{safe_tok}"', txt)
            if dash_path:
                txt = re.sub(r'(?m)^HA_DASHBOARD_PATH=.*$', f'HA_DASHBOARD_PATH="{dash_path}"', txt)
        with open(dst, "wb") as fh:
            fh.write(txt.encode("utf-8"))
        count += 1

if flag == "1":
    with open(os.path.join(dst_dir, "autostart"), "wb") as fh:
        pass

print(f"USB installation complete: {dst_dir} ({count} files, UNIX-LF)")
PY

sync
echo "Next steps: unmount/eject Kindle safely, open KUAL -> 'HA Dashboard' -> 'Start Touch Dashboard' (and optionally 'Install Autostart Service')."
