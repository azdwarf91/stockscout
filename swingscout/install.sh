#!/usr/bin/env bash
# Installs or updates Swing Scout. Does not touch Stock Scout. Run with: sudo bash install.sh
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Run it like this: sudo bash install.sh"; exit 1; }
APP=/opt/swingscout DATA=/var/lib/swingscout SVC=/etc/systemd/system

command -v python3 >/dev/null || { echo "Python 3 is missing. Run: apt install python3"; exit 1; }
command -v openssl >/dev/null || { echo "openssl is missing. Run: apt install openssl"; exit 1; }
python3 -c 'import sys, ssl, sqlite3; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9 or newer is needed."; exit 1; }

if [ ! -f $SVC/swingscout.service ]; then
  mem=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
  disk=$(df -Pm /var/lib | awk 'NR==2{print $4}')
  echo "Free memory: ${mem} MB. Free disk: ${disk} MB."
  if [ "$mem" -lt 420 ] || [ "$disk" -lt 4000 ]; then
    echo "This needs about 420 MB of free memory and 4 GB of free disk."
    echo "Stopping here so Stock Scout is not slowed down. Nothing was installed."; exit 1
  fi
  PORT=""
  for p in 8443 8444 8445 9443; do
    if ! ss -ltnH "sport = :$p" | grep -q .; then PORT=$p; break; fi
  done
  [ -n "$PORT" ] || { echo "No free port found."; exit 1; }
else
  PORT=$(sed -n 's/^Environment=SWING_PORT=//p' $SVC/swingscout.service)
  echo "Updating the existing install."
fi

id swingscout >/dev/null 2>&1 || useradd --system --home-dir $DATA --shell /usr/sbin/nologin swingscout
install -d -m 755 $APP
install -d -m 700 -o swingscout -g swingscout $DATA
install -m 644 engine.py web.py study.py $APP/
as() { runuser -u swingscout -- env SWING_HOME=$DATA PYTHONDONTWRITEBYTECODE=1 python3 "$@"; }

[ -f $DATA/config.json ] || as $APP/engine.py setup
[ -f $DATA/login.json ] || as $APP/web.py password
if [ ! -f $DATA/cert.pem ]; then
  runuser -u swingscout -- openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=swingscout" \
    -keyout $DATA/key.pem -out $DATA/cert.pem 2>/dev/null
  chmod 600 $DATA/key.pem
fi

limits="User=swingscout
Environment=SWING_HOME=$DATA
Environment=PYTHONDONTWRITEBYTECODE=1
WorkingDirectory=$DATA
Nice=10
CPUWeight=20
MemoryHigh=300M
MemoryMax=350M
IOWeight=20
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=$DATA"

cat > $SVC/swingscout.service <<UNIT
[Unit]
Description=Swing Scout site
After=network-online.target docker.service
StartLimitIntervalSec=0
[Service]
$limits
Environment=SWING_PORT=$PORT
ExecStart=/usr/bin/env python3 $APP/web.py
Restart=on-failure
RestartSec=5
OOMPolicy=continue
[Install]
WantedBy=multi-user.target
UNIT
cat > $SVC/swingscout-nightly.service <<UNIT
[Unit]
Description=Swing Scout nightly scan
[Service]
Type=oneshot
$limits
ExecStart=/usr/bin/env python3 $APP/engine.py nightly
UNIT
cat > $SVC/swingscout-nightly.timer <<UNIT
[Unit]
Description=Swing Scout nightly scan on weekdays
[Timer]
OnCalendar=Mon..Fri 18:45 America/New_York
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable -q swingscout.service swingscout-nightly.timer
systemctl restart swingscout.service
systemctl start swingscout-nightly.timer

LINK=$SVC/swingscout.service.d/proxy.conf
if [ ! -f $LINK ] && command -v ufw >/dev/null && ufw status | grep -q "Status: active" && ! ufw status | grep -q "^$PORT/tcp"; then
  read -r -p "The firewall is on. Open port $PORT so you can reach the site? [y/N] " a
  [ "${a,,}" = y ] && ufw allow "$PORT/tcp" >/dev/null && echo "Opened."
fi
sleep 2
systemctl is-active -q swingscout.service || { echo "The site did not start:"; journalctl -u swingscout -n 15 --no-pager; exit 1; }
if [ -f $LINK ]; then echo; echo "Ready: https://$(sed -n 's/^# address: //p' $LINK)"; exit 0; fi
ip=$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')
echo
echo "Ready: https://$ip:$PORT"
echo "Your browser will warn about the certificate the first time, because the droplet made its own."
echo "Log in, then press Update everything."
