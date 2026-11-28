#!/bin/bash
# One-time setup on the VM: header-key login for the MCP endpoint + the auto-deploy timer.
#
#   cd /home/opc/garmin-givemydata && git pull && sudo bash deploy/install_auto_deploy.sh --rotate
#
# --rotate  also replaces MCP_PATH with a fresh secret path (do this when the old one leaked)
#
# Safe to run again: an existing MCP_API_KEY is kept, units are simply re-copied.
# Prints the new header key / secret path once at the end; nothing else is echoed.
set -euo pipefail

REPO=/home/opc/garmin-givemydata
OWNER=opc
ENV_FILE=$REPO/.env
ROTATE=0
[ "${1:-}" = "--rotate" ] && ROTATE=1

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo."; exit 1; }
[ -x "$REPO/venv/bin/python" ] || { echo "No venv at $REPO/venv."; exit 1; }
as_owner() { runuser -u "$OWNER" -- env HOME="/home/$OWNER" "$@"; }

echo "1/5  pytest into the venv (the deployer runs the tests before every restart)"
as_owner "$REPO/venv/bin/python" -m pip install -q pytest

echo "2/5  keys in .env"
NEW_KEY=$(as_owner "$REPO/venv/bin/python" - "$ENV_FILE" "$ROTATE" <<'PY'
import secrets, sys
from pathlib import Path
path, rotate = Path(sys.argv[1]), sys.argv[2] == "1"
lines = path.read_text().splitlines() if path.exists() else []
keys = {l.split("=", 1)[0].strip() for l in lines if "=" in l and not l.lstrip().startswith("#")}
printed = []
if "MCP_API_KEY" not in keys:
    k = secrets.token_urlsafe(32)
    lines.append(f"MCP_API_KEY={k}")
    printed.append(f"KEY={k}")
if rotate:
    p = "/mcp-" + secrets.token_urlsafe(32)
    lines = [l for l in lines if not l.strip().startswith("MCP_PATH=")]
    lines.append(f"MCP_PATH={p}")
    printed.append(f"PATH={p}")
path.write_text("\n".join(lines) + "\n")
path.chmod(0o600)
print("\n".join(printed))
PY
)

echo "3/5  deployer script and timer"
install -m 0755 "$REPO/deploy/auto_deploy.sh" /usr/local/sbin/garmin-auto-deploy
install -m 0644 "$REPO/deploy/systemd/garmin-auto-deploy.service" "$REPO/deploy/systemd/garmin-auto-deploy.timer" /etc/systemd/system/
command -v restorecon >/dev/null && restorecon -q /usr/local/sbin/garmin-auto-deploy /etc/systemd/system/garmin-auto-deploy.* || true
systemctl daemon-reload

echo "4/5  restart the MCP server with the new login"
systemctl restart garmin-mcp-http.service
ok=0
for _ in $(seq 1 15); do
  sleep 2
  if curl -fsS -m 3 http://127.0.0.1:8765/healthz 2>/dev/null | grep -q '^ok'; then ok=1; break; fi
done
if [ "$ok" -ne 1 ]; then
  echo "The MCP server did not come up. Last log lines:"
  journalctl -u garmin-mcp-http.service -n 25 --no-pager
  exit 1
fi
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8765/mcp)
echo "     /healthz ok; /mcp without key -> $code (401 expected)"

echo "5/5  first deploy round and the timer"
/usr/local/sbin/garmin-auto-deploy || true
systemctl enable --now garmin-auto-deploy.timer >/dev/null
python3 -c "import json;d=json.load(open('$REPO/.deploy_status.json'));print('     deployer:',d['state'],'-',d['message'])"

echo
echo "================  COPY THESE, THEN CLEAR THE SCREEN (clear)  ================"
echo "   Do not screenshot or paste them into any chat."
key=$(printf '%s\n' "$NEW_KEY" | sed -n 's/^KEY=//p')
path=$(printf '%s\n' "$NEW_KEY" | sed -n 's/^PATH=//p')
if [ -n "$key" ]; then
  echo
  echo " claude.ai connector:  URL     https://aroncsikos.duckdns.org/mcp"
  echo "                       Header  Authorization"
  echo "                       Value   Bearer $key"
else
  echo " (MCP_API_KEY was already set; unchanged)"
fi
if [ -n "$path" ]; then
  echo
  echo " FitBodAI dashboard / clients without headers:"
  echo "                       https://aroncsikos.duckdns.org$path"
fi
echo "============================================================================="
