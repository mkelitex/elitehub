#!/usr/bin/env bash
# Installs the MkElite leaderboard as a service on Ubuntu.
#   sudo bash install.sh
# Optional settings (put in front of the command):
#   PORT=8095      port the HUD connects to (must not be one of the servers' HTTP_PORTs)
#   VERIFY=...     AssettoServer addresses (http://IP:HTTP_PORT); only players connected to one of them can submit.
#                  Default: 154.53.44.125 ports 8083, 8090, 8088, 8089, 8087, 8099, 8085 and 144.126.154.106 port 8095
set -euo pipefail

PORT="${PORT:-8095}"
VERIFY="${VERIFY:-http://154.53.44.125:8083,http://154.53.44.125:8090,http://154.53.44.125:8088,http://154.53.44.125:8089,http://154.53.44.125:8087,http://154.53.44.125:8099,http://154.53.44.125:8085,http://144.126.154.106:8095}"
DIR=/opt/elite-lb
SVC_USER=elite-lb
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$(command -v python3 || true)"

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo: sudo bash install.sh"; exit 1; fi
# the leaderboard's port can't be a server's HTTP_PORT on this same machine (other machines don't matter)
LOCAL_IPS=" 127.0.0.1 localhost $(hostname -I 2>/dev/null || true) "
for u in ${VERIFY//,/ }; do
  hp="${u#*://}"; hp="${hp%%/*}"; host="${hp%:*}"; port="${hp##*:}"
  if [ "$port" = "$PORT" ] && [[ "$LOCAL_IPS" == *" $host "* ]]; then
    echo "PORT $PORT is already a server HTTP_PORT on this machine ($u). Pick another: sudo PORT=8096 bash install.sh"; exit 1
  fi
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
