#!/usr/bin/env bash
# Gives Swing Scout a normal secure address, through the web server Stock Scout already runs.
# Stock Scout's own files are not edited. If any check fails, everything is put back.
# Run with: sudo bash connect.sh        Undo with: sudo bash connect.sh undo
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it like this: sudo bash connect.sh"; exit 1; }
SVC=/etc/systemd/system LINK=/etc/systemd/system/swingscout.service.d/proxy.conf CONF=/opt/swingscout/caddy
MARK="# Added by Swing Scout connect.sh"
[ -f $SVC/swingscout.service ] || { echo "Install Swing Scout first."; exit 1; }
PORT=$(sed -n 's/^Environment=SWING_PORT=//p' $SVC/swingscout.service)

caddy=$(docker ps --filter label=com.docker.compose.service=caddy --format '{{.ID}}')
[ "$(echo "$caddy" | grep -c .)" = 1 ] || { echo "Could not find Stock Scout's web server running. Nothing was changed."; exit 1; }
label() { docker inspect -f "{{index .Config.Labels \"com.docker.compose.$1\"}}" "$caddy"; }
DIR=$(label project.working_dir) PROJECT=$(label project)
OVER=$DIR/docker-compose.override.yml
dc() { (cd "$DIR" && docker compose -p "$PROJECT" "$@"); }
main=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$caddy" | sed -n 's/^SITE_DOMAIN=//p' | tr -d '\r"')
code() { curl -sk -o /dev/null -m 10 -w '%{http_code}' --resolve "$1:443:127.0.0.1" "https://$1/" || true; }
good() { case "$1" in 2??|3??|401|403) return 0;; esac; return 1; }

ours() { [ -f "$OVER" ] && [ "$(head -1 "$OVER")" = "$MARK" ]; }
undo() {
  echo "Putting things back..."
  if ours; then rm -f "$OVER"; fi
  rm -rf "$CONF" "$SVC/swingscout.service.d"
  dc up -d --no-deps caddy || true
  systemctl daemon-reload; systemctl restart swingscout || true
}
if [ "${1:-}" = undo ]; then undo; echo "Done."; exit 0; fi
if [ -f "$OVER" ] && ! ours; then echo "$OVER already exists and is not ours. Nothing was changed."; exit 1; fi
before=$(code "$main")
good "$before" || { echo "Stock Scout is not answering normally ($before), so nothing was changed."; exit 1; }

ip=$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')
HOST="swing.${ip//./-}.sslip.io"
GATE=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')
[ -n "$GATE" ] || { echo "Could not read Docker's network. Nothing was changed."; exit 1; }
trap 'echo "Something went wrong."; undo' ERR

mkdir -p $CONF $SVC/swingscout.service.d
printf 'import /etc/caddy/stock.Caddyfile\n\n%s {\n\tencode gzip\n\treverse_proxy %s:%s\n}\n' "$HOST" "$GATE" "$PORT" > $CONF/Caddyfile
cat > "$OVER" <<YML
$MARK
services:
  caddy:
    volumes:
      - $CONF/Caddyfile:/etc/caddy/Caddyfile:ro
      - ./Caddyfile:/etc/caddy/stock.Caddyfile:ro
YML
echo "Checking the new web server settings..."
dc run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile >/tmp/swing-caddy.log 2>&1 </dev/null || { tail -5 /tmp/swing-caddy.log; false; }

printf '# address: %s\n[Service]\nEnvironment=SWING_PROXY=%s\n' "$HOST" "$GATE" > $LINK
systemctl daemon-reload
systemctl restart swingscout
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for net in 172.16.0.0/12 192.168.0.0/16; do ufw allow from $net to "$GATE" port "$PORT" proto tcp >/dev/null; done
  ufw delete allow "$PORT/tcp" >/dev/null 2>&1 || true
fi
echo "Restarting only the web server. Stock Scout's page will blink for a few seconds; its trading engine keeps running."
dc up -d --no-deps caddy
echo "Getting a trusted certificate. This can take a minute or two..."
ok=""
for _ in $(seq 40); do
  sleep 4
  if curl -s -o /dev/null -m 10 --resolve "$HOST:443:127.0.0.1" "https://$HOST/"; then ok=yes; break; fi
done
trap - ERR
after=$(code "$main")
if ! good "$after"; then echo "Stock Scout stopped answering ($after)."; undo; exit 1; fi
page=$(curl -sk -m 10 --resolve "$HOST:443:127.0.0.1" "https://$HOST/" | grep -c "Swing Scout" || true)
if [ -z "$ok" ] || [ "$page" = 0 ]; then
  echo "The new address is not working yet (certificate: ${ok:-no}, page: $page). Recent web server messages:"
  dc logs --no-log-prefix --tail 12 caddy | cut -c1-300
  undo; exit 1
fi
echo
echo "Stock Scout is still working."
echo "Swing Scout is ready: https://$HOST"
