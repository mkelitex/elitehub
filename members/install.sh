#!/usr/bin/env bash
# Installs (or updates) the MkElite members login service on Ubuntu.
#   curl -fsSL https://raw.githubusercontent.com/mkelitex/elitehub/main/members/install.sh | sudo bash
# Optional settings, put after sudo:  PORT=8096  IP=1.2.3.4  TESTER="Driver name"
# Nothing else on the machine is changed: no game server, no HUD, no leaderboard.
set -euo pipefail

main() {      # (all of it is read before anything runs: it may come through a pipe)
PORT="${PORT:-8096}"
DIR=/opt/elite-members                      # settings and logins, belong to the service
LIB=/usr/local/lib/elite-members            # the program, belongs to root
SVC_USER=elite-members
RAW=https://raw.githubusercontent.com/mkelitex/elitehub/main/members
SRC="${BASH_SOURCE[0]:-}"
PY="$(command -v python3 || true)"

if [ "$(id -u)" -ne 0 ]; then echo "Run it with sudo."; exit 1; fi
[ -n "$PY" ] || { echo "python3 not found (apt install python3)"; exit 1; }
if ! systemctl is-active --quiet elite-members 2>/dev/null && ss -ltnH "sport = :$PORT" 2>/dev/null | grep -q .; then
  echo "Port $PORT is already used on this machine. Pick another one, for example: sudo PORT=8097 bash"; exit 1
fi

NEW="$(mktemp)"; trap 'rm -f "${NEW:-}"' EXIT
if [ -n "$SRC" ] && [ -f "$(dirname "$SRC")/elite_members.py" ]; then cp "$(dirname "$SRC")/elite_members.py" "$NEW"
else curl -fsSL "$RAW/elite_members.py" -o "$NEW"; fi
"$PY" -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), "elite_members.py", "exec")' "$NEW"

FIRST=0; [ -f "$DIR/config.json" ] || FIRST=1
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$DIR"
install -d -m 0755 "$LIB"
install -m 0755 "$NEW" "$LIB/elite_members.py"
rm -f "$DIR/elite_members.py"

cat > /usr/local/bin/elite-members <<EOT
#!/usr/bin/env bash
cd /
case "\${1:-}" in
  protect|unprotect) [ "\$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }; exec $PY -I $LIB/elite_members.py --dir $DIR "\$@" ;;   # writes into the game servers' settings
  *) exec sudo -u $SVC_USER $PY -I $LIB/elite_members.py --dir $DIR "\$@" ;;
esac
EOT
chmod 0755 /usr/local/bin/elite-members

if [ "$FIRST" = 1 ] || [ -n "${IP:-}" ]; then
  IP="${IP:-$(curl -fsS4 --max-time 8 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')}"
  elite-members url "http://$IP:$PORT"
fi
if [ "$FIRST" = 1 ] && [ -z "${TESTER:-}" ] && { : </dev/tty; } 2>/dev/null; then
  read -r -p "Your driver name in Assetto Corsa (only this player will see it): " TESTER </dev/tty || true
fi
[ -z "${TESTER:-}" ] || elite-members tester add "$TESTER"

cat > /etc/systemd/system/elite-members.service <<EOT
[Unit]
Description=MkElite members (Discord / Patreon login)
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$DIR
ExecStart=$PY -I $LIB/elite_members.py --dir $DIR serve --port $PORT
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DIR

[Install]
WantedBy=multi-user.target
EOT
systemctl daemon-reload
systemctl enable --quiet elite-members.service
systemctl restart elite-members.service

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow "$PORT/tcp" >/dev/null && echo "Opened port $PORT in ufw"
fi

echo; elite-members selftest || { echo "Something failed above: send that text to Claude."; exit 1; }
for _ in 1 2 3 4 5; do sleep 1; "$PY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/health', timeout=3)" 2>/dev/null && UP=1 && break; done
[ -n "${UP:-}" ] || { echo "The service did not answer; see: journalctl -u elite-members -n 50"; exit 1; }
URL="$(elite-members status | sed -n 's/^Address: //p')"
cat <<EOT

The service is running. Open $URL/health in your browser: it should say "ok".
(If it doesn't open, port $PORT is still closed in your host's firewall.)

Now lock the paid cars. With your game server running:

  sudo elite-members protect

It finds the server, writes the settings, and tells you to restart it.

In game: Ctrl+Shift+U
EOT
}
main
