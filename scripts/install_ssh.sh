#!/usr/bin/env bash
# Installs or updates the ha_dashboard KUAL extension on a Kindle via SSH (Linux/macOS).
set -euo pipefail

KINDLE_HOST=""
PORT=""
USER_NAME=""
ENV_FILE=""
HA_URL=""
HA_TOKEN=""
DASHBOARD_PATH=""
INSTALL_UPSTART=0
RESTART_TOUCH=0
KEEP_CONFIG=0
ENV_EXPLICIT=0

usage() {
  cat <<'EOF'
Usage: install_ssh.sh [OPTIONS]
  --host HOST              Kindle IP/Hostname (or KINDLE_HOST in .env)
  --port PORT              SSH port (default: 22)
  --user USER              SSH user (default: root)
  --env-file PATH          .env file with HOMEASSISTANT_URL & HOMEASSISTANT_TOKEN
  --ha-url URL             Override Home Assistant URL
  --ha-token TOKEN         Override Home Assistant Long-Lived Access Token
  --dashboard-path PATH    Override HA_DASHBOARD_PATH (default: kindle-dashboard)
  --install-upstart        Install /etc/upstart/ha-dashboard.conf on Kindle
  --restart-touch          Stop running dashboard and start touch mode
  --keep-config            Preserve existing remote config.sh on Kindle
  -h, --help               Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) KINDLE_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; ENV_EXPLICIT=1; shift 2 ;;
    --ha-url) HA_URL="$2"; shift 2 ;;
    --ha-token) HA_TOKEN="$2"; shift 2 ;;
    --dashboard-path) DASHBOARD_PATH="$2"; shift 2 ;;
    --install-upstart) INSTALL_UPSTART=1; shift ;;
    --restart-touch) RESTART_TOUCH=1; shift ;;
    --keep-config) KEEP_CONFIG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_EXT_DIR="$PROJECT_ROOT/extensions/ha_dashboard"
REMOTE_EXT_DIR="/mnt/us/extensions/ha_dashboard"
REPO_ENV="$PROJECT_ROOT/.env"

load_env_file() {
  local f="$1"
  [[ -f "$f" ]] || return 0
  while IFS='=' read -r k v; do
    k="${k// /}"
    v="${v%$'\r'}"
    v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    case "$k" in
      KINDLE_HOST) [[ -z "$KINDLE_HOST" ]] && KINDLE_HOST="$v" ;;
      KINDLE_PORT) [[ -z "$PORT" ]] && PORT="$v" ;;
      KINDLE_USER) [[ -z "$USER_NAME" ]] && USER_NAME="$v" ;;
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

PORT="${PORT:-22}"
USER_NAME="${USER_NAME:-root}"

if [[ -z "$KINDLE_HOST" ]]; then
  echo "Please pass --host <Kindle-IP> or set KINDLE_HOST in .env." >&2
  exit 2
fi

if [[ -n "$DASHBOARD_PATH" && ! "$DASHBOARD_PATH" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
  echo "Invalid --dashboard-path (allowed: 1-64 chars A-Z, a-z, 0-9, _, -)." >&2
  exit 2
fi

if [[ ! -d "$LOCAL_EXT_DIR" ]]; then
  echo "Extension directory not found: $LOCAL_EXT_DIR" >&2
  exit 1
fi

REMOTE_SCRIPT="$(python3 - "$LOCAL_EXT_DIR" "$REMOTE_EXT_DIR" "$HA_URL" "$HA_TOKEN" "$DASHBOARD_PATH" "$INSTALL_UPSTART" "$RESTART_TOUCH" "$KEEP_CONFIG" <<'PY'
import base64, os, re, sys

local_dir, remote_dir, ha_url, ha_token, dash_path, inst_up, rest_touch, keep_cfg = sys.argv[1:9]
lines = [
    "set -e",
    "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    f'mkdir -p "{remote_dir}/bin"',
    f'rm -rf "{remote_dir}/buttons.json" "{remote_dir}/upstart" "{remote_dir}/dashboard.log"',
]
for root, dirs, files in os.walk(local_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        if name.endswith((".pyc", ".pyo", ".log")):
            continue
        full = os.path.join(root, name)
        rel = os.path.relpath(full, local_dir).replace("\\", "/")
        rpath = f"{remote_dir}/{rel}"
        rparent = os.path.dirname(rpath)
        with open(full, "r", encoding="utf-8") as fh:
            txt = fh.read().replace("\r\n", "\n")
        if rel == "config.sh" and keep_cfg == "1":
            continue
        if rel == "config.sh":
            if ha_url:
                safe_url = ha_url.rstrip("/").replace('"', '').replace('$', '').replace('`', '')
                txt = re.sub(r'(?m)^HA_URL=.*$', f'HA_URL="{safe_url}"', txt)
                txt = re.sub(r'(?m)^HA_PROBE_URL=.*$', f'HA_PROBE_URL="{safe_url}/"', txt)
            if ha_token:
                safe_tok = ha_token.replace("'", "")
                txt = re.sub(r'(?m)^HA_TOKEN=.*$', f"HA_TOKEN='{safe_tok}'", txt)
            if dash_path:
                txt = re.sub(r'(?m)^HA_DASHBOARD_PATH=.*$', f'HA_DASHBOARD_PATH="{dash_path}"', txt)
        b64_raw = base64.b64encode(txt.encode("utf-8")).decode("ascii")
        b64_wrapped = "\n".join(b64_raw[i : i + 76] for i in range(0, len(b64_raw), 76))
        lines.append(f'mkdir -p "{rparent}"')
        lines.append(f'base64 -d <<\'__KINDLE_B64_EOF__\' > "{rpath}"')
        lines.append(b64_wrapped)
        lines.append("__KINDLE_B64_EOF__")

lines.append(f'chmod +x "{remote_dir}/bin/"*.sh "{remote_dir}/bin/"*.py')
if inst_up == "1":
    lines.append(f'/bin/sh "{remote_dir}/bin/install_autostart.sh" install </dev/null')
if rest_touch == "1":
    lines.append(f'QUIET_STATUS=1 /bin/sh "{remote_dir}/bin/dashboard.sh" stop </dev/null || true')
    lines.append(f'/bin/sh "{remote_dir}/bin/dashboard.sh" touch </dev/null')
lines.append(f'ls -laR "{remote_dir}"')
print("\n".join(lines))
PY
)"

echo "Installing extension to ${REMOTE_EXT_DIR} on ${KINDLE_HOST}:${PORT} (Upstart=${INSTALL_UPSTART}, Restart=${RESTART_TOUCH})..."
printf '%s\n' "$REMOTE_SCRIPT" | ssh -o BatchMode=yes -o ConnectTimeout=8 -p "$PORT" "${USER_NAME}@${KINDLE_HOST}" "tr -d '\r' | sh"
