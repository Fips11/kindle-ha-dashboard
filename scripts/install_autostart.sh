#!/usr/bin/env bash
# Installs, uninstalls, or checks Upstart autostart on the Kindle via SSH (Linux/macOS).
set -euo pipefail

KINDLE_HOST=""
PORT=""
USER_NAME=""
ACTION="install"

usage() {
  cat <<'EOF'
Usage: install_autostart.sh [OPTIONS]
  --host HOST                 Kindle IP/Hostname (or KINDLE_HOST in .env)
  --port PORT                 SSH port (default: 22)
  --user USER                 SSH user (default: root)
  --action {install|uninstall|status}   Action to execute (default: install)
  -h, --help                  Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) KINDLE_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --action) ACTION="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ENV="$(cd "$SCRIPT_DIR/.." && pwd)/.env"
if [[ -f "$REPO_ENV" ]]; then
  while IFS='=' read -r k v; do
    k="${k// /}"; v="${v%$'\r'}"; v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    case "$k" in
      KINDLE_HOST) [[ -z "$KINDLE_HOST" ]] && KINDLE_HOST="$v" ;;
      KINDLE_PORT) [[ -z "$PORT" ]] && PORT="$v" ;;
      KINDLE_USER) [[ -z "$USER_NAME" ]] && USER_NAME="$v" ;;
    esac
  done < <(grep -E '^\s*[A-Za-z0-9_]+\s*=' "$REPO_ENV" || true)
fi

PORT="${PORT:-22}"
USER_NAME="${USER_NAME:-root}"

if [[ -z "$KINDLE_HOST" ]]; then
  echo "Bitte --host <Kindle-IP> angeben oder KINDLE_HOST in .env hinterlegen." >&2
  exit 2
fi

case "$ACTION" in
  install|uninstall|status) ;;
  *) echo "Invalid action: $ACTION" >&2; exit 2 ;;
esac

echo "Running autostart '$ACTION' on ${USER_NAME}@${KINDLE_HOST}:${PORT}..."
ssh -o BatchMode=yes -o ConnectTimeout=8 -p "$PORT" "${USER_NAME}@${KINDLE_HOST}" \
  "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; /bin/sh /mnt/us/extensions/ha_dashboard/bin/install_autostart.sh $ACTION"
