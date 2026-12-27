#!/usr/bin/env bash
# Sets up the daily Caracas feed on a Linux server and shares the map over Tailscale.
#   sudo ./install.sh                  install, or update the settings
#   sudo ./install.sh ~/caracas.db     same, and import the data collected so far
set -euo pipefail
NAME=caracas-feed; DATA=/var/lib/caracas-feed; WEB=/srv/caracas-map
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; IMPORT="${1:-}"
die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run it with sudo: sudo ./install.sh"
RUNAS="${SUDO_USER:-root}"
command -v systemctl >/dev/null || die "this server has no systemd; send me its system name and I will adapt this"
command -v tailscale >/dev/null || die "Tailscale is not installed on this server"
PY="$(command -v python3)" || die "python3 is not installed (sudo apt install python3)"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "Python 3.9 or newer is needed"
sudo -u "$RUNAS" test -r "$HERE/caracas_feed.py" || die "user $RUNAS cannot read $HERE"
if [ -n "$IMPORT" ]; then
  [ -f "$IMPORT" ] || die "$IMPORT does not exist"
  [ ! -e "$DATA/caracas.db" ] || die "the server already has a database at $DATA/caracas.db; nothing was replaced"
  "$PY" - "$IMPORT" <<'PYEOF' || die "$IMPORT is not a healthy feed database"
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
print("Data to import:", db.execute("SELECT count(*) FROM listing").fetchone()[0], "listings")
PYEOF
fi

echo "Testing the two sites from this server..."
rc=0; sudo -u "$RUNAS" "$PY" "$HERE/caracas_feed.py" --check || rc=$?
[ "$rc" -lt 2 ] || die "neither site answers this server, so nothing was installed"
[ "$rc" = 0 ] || echo "WARNING: only one site answers from here; the other will be skipped."

install -d -o "$RUNAS" -m 750 "$DATA"; install -d -o "$RUNAS" -m 755 "$WEB"
[ -z "$IMPORT" ] || install -o "$RUNAS" -m 640 "$IMPORT" "$DATA/caracas.db"

cat > /etc/systemd/system/$NAME.service <<UNIT
[Unit]
Description=Collect Caracas property listings
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=$RUNAS
ExecStart="$PY" -u "$HERE/caracas_feed.py" --data $DATA --web $WEB
KillSignal=SIGINT
TimeoutStartSec=infinity
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
ReadWritePaths=$DATA $WEB
UNIT
cat > /etc/systemd/system/$NAME.timer <<UNIT
[Unit]
Description=Collect Caracas property listings every night

[Timer]
OnCalendar=*-*-* 02:10:00 America/Caracas
RandomizedDelaySec=20m
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now $NAME.timer
[ -z "$IMPORT" ] || sudo -u "$RUNAS" "$PY" "$HERE/caracas_feed.py" --export --data $DATA --web $WEB
systemctl start --no-block $NAME.service

# Share only the map folder, only inside the tailnet, on a port nothing else uses.
PORT="$(tailscale serve status --json 2>/dev/null | "$PY" -c '
import json, sys
try: web = json.load(sys.stdin).get("Web") or {}
except ValueError: web = {}
for host, v in web.items():
    if any(h.get("Path", "").rstrip("/") == sys.argv[1] for h in (v.get("Handlers") or {}).values()): print(host.rsplit(":", 1)[1]); break
' "$WEB")"
if [ -z "$PORT" ]; then
  used="$(tailscale serve status --json 2>/dev/null || true) $(ss -Hltn 2>/dev/null | awk '{print $4 "\""}' || true)"
  for p in 8443 8444 8445 9443 10443; do
    if ! grep -q "[:\"]$p\"" <<<"$used"; then PORT=$p; break; fi
  done
  [ -n "$PORT" ] || die "no free port found; the feed is installed but not shared yet"
  tailscale serve --bg --https="$PORT" "$WEB"
fi
HOST="$(tailscale status --json | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
echo; echo "Done. The first run has started in the background."
echo "Map:      https://$HOST:$PORT/"
echo "Progress: journalctl -u $NAME -f"
