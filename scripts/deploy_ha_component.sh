#!/usr/bin/env bash
# Deploys custom_components/kindle_ha_dashboard to Home Assistant via SSH + sudo (Linux/macOS).
set -euo pipefail

HA_HOST=""
PORT=""
USER_NAME=""

usage() {
  cat <<'EOF'
Usage: deploy_ha_component.sh [OPTIONS]
  --host HOST    Home Assistant host/IP (or HA_SSH_HOST in .env)
  --port PORT    SSH port (default: 22)
  --user USER    SSH user with sudo permissions (default: root)
  -h, --help     Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HA_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
LOCAL_COMP_DIR="$PROJECT_ROOT/custom_components/kindle_ha_dashboard"
REPO_ENV="$PROJECT_ROOT/.env"

if [[ -f "$REPO_ENV" ]]; then
  while IFS='=' read -r k v; do
    k="${k// /}"; v="${v%$'\r'}"; v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    case "$k" in
      HA_SSH_HOST) [[ -z "$HA_HOST" ]] && HA_HOST="$v" ;;
      HA_SSH_PORT) [[ -z "$PORT" ]] && PORT="$v" ;;
      HA_SSH_USER) [[ -z "$USER_NAME" ]] && USER_NAME="$v" ;;
    esac
  done < <(grep -E '^\s*[A-Za-z0-9_]+\s*=' "$REPO_ENV" || true)
fi

PORT="${PORT:-22}"
USER_NAME="${USER_NAME:-root}"

if [[ -z "$HA_HOST" ]]; then
  echo "Please pass --host <HA-IP> or set HA_SSH_HOST in .env." >&2
  exit 2
fi

if [[ ! -d "$LOCAL_COMP_DIR" ]]; then
  echo "Component directory not found: $LOCAL_COMP_DIR" >&2
  exit 1
fi

REMOTE_SCRIPT="$(python3 - "$LOCAL_COMP_DIR" <<'PY'
import base64, os, sys

comp_dir = sys.argv[1]
lines = [
    "set -e",
    "if [ -d /config ]; then BASE=/config; elif [ -d /homeassistant ]; then BASE=/homeassistant; else echo 'No HA config dir found' >&2; exit 1; fi",
    'TARGET="$BASE/custom_components/kindle_ha_dashboard"',
    'mkdir -p "$TARGET/translations"',
]
TEXT_EXTS = (".py", ".json", ".txt", ".yaml", ".yml", ".md")
for root, dirs, files in os.walk(comp_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        if name.endswith((".pyc", ".pyo")):
            continue
        full = os.path.join(root, name)
        rel = os.path.relpath(full, comp_dir).replace("\\", "/")
        rel_parent = "/" + os.path.dirname(rel) if "/" in rel else ""
        if name.lower().endswith(TEXT_EXTS):
            with open(full, "r", encoding="utf-8") as fh:
                raw_bytes = fh.read().replace("\r\n", "\n").encode("utf-8")
        else:
            with open(full, "rb") as fh:
                raw_bytes = fh.read()
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        b64_wrapped = "\n".join(b64[i : i + 76] for i in range(0, len(b64), 76))
        lines.append(f'mkdir -p "$TARGET{rel_parent}"')
        lines.append(f"base64 -d <<'__HA_B64_EOF__' > \"$TARGET/{rel}\"")
        lines.append(b64_wrapped)
        lines.append("__HA_B64_EOF__")

lines.append('ls -laR "$TARGET"')
print("\n".join(lines))
PY
)"

echo "Deploying custom_components/kindle_ha_dashboard to ${USER_NAME}@${HA_HOST}:${PORT}..."
printf '%s\n' "$REMOTE_SCRIPT" | ssh -o BatchMode=yes -o ConnectTimeout=8 \
  -c aes256-ctr -m hmac-sha2-256-etm@openssh.com \
  -p "$PORT" "${USER_NAME}@${HA_HOST}" "tr -d '\r' | sudo sh"
