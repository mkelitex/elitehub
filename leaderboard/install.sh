#!/usr/bin/env bash
# Installs the MkElite leaderboard as a service on Ubuntu.
#   sudo bash install.sh
# Optional settings (put in front of the command):
#   PORT=8095      port the HUD connects to (must not be one of the servers' HTTP_PORTs)
#   VERIFY=...     AssettoServer HTTP_PORTs; only players connected to one of them can submit.
#                  Default: Drift 8083, Drag 8090, Drag 2 8088, Drag 3 8089
set -euo pipefail

PORT="${PORT:-8095}"
VERIFY="${VERIFY:-http://127.0.0.1:8083,http://127.0.0.1:8090,http://127.0.0.1:8088,http://127.0.0.1:8089}"
DIR=/opt/elite-lb
SVC_USER=elite-lb
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$(command -v python3 || true)"

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo: sudo bash install.sh"; exit 1; fi
for u in ${VERIFY//,/ }; do
  if [ "${u##*:}" = "$PORT" ]; then echo "PORT $PORT is already a server HTTP_PORT ($u). Pick another: sudo PORT=8095 bash install.sh"; exit 1; fi
done
[ -n "$PY" ] || { echo "python3 not found (apt install python3)"; exit 1; }

id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
mkdir -p "$DIR"
install -m 0755 "$HERE/elite_lb.py" "$DIR/elite_lb.py"
chown -R "$SVC_USER:$SVC_USER" "$DIR"

cat > /etc/systemd/system/elite-lb.service <<EOF
[Unit]
Description=MkElite leaderboard (drag + drift + cut up)
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$DIR
ExecStart=$PY $DIR/elite_lb.py --db $DIR/leaderboard.db serve --port $PORT --verify $VERIFY
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# admin command: sudo elite-lb top drag <car>, sudo elite-lb remove <id>, ...
cat > /usr/local/bin/elite-lb <<EOF
#!/usr/bin/env bash
exec sudo -u $SVC_USER $PY $DIR/elite_lb.py --db $DIR/leaderboard.db "\$@"
EOF
chmod 0755 /usr/local/bin/elite-lb

systemctl daemon-reload
systemctl enable --now elite-lb.service
systemctl restart elite-lb.service

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow "$PORT/tcp" >/dev/null && echo "Opened port $PORT in ufw"
fi

sleep 1
if "$PY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/health', timeout=3)" 2>/dev/null; then
  echo "Leaderboard is running on port $PORT (checks players against: $VERIFY)"
else
  echo "Service did not answer; see: journalctl -u elite-lb -n 50"
fi
