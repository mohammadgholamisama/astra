#!/bin/bash
# Install sub.vokqem.ir cluster edges that cannot accept inbound SSH from abroad.
# Run on MASTER. Edges initiate LocalForward to master:2086.
set -euo pipefail

KEY_JUMP=/root/.ssh/astra_sub_rtunnel
JUMP=5.202.8.221
MASTER_IP="${ASTRA_MASTER_HOST:-31.15.16.12}"
DOMAIN=sub.vokqem.ir
EDGE_KEY=/root/.ssh/astra_edge_to_master

command -v sshpass >/dev/null || apt-get install -y -qq sshpass
command -v autossh >/dev/null || apt-get install -y -qq autossh

# 1) Master key for edges to connect inbound to us
if [[ ! -f "$EDGE_KEY" ]]; then
  ssh-keygen -t ed25519 -N '' -f "$EDGE_KEY" -C "astra-edge-to-master"
fi
PUB=$(cat "${EDGE_KEY}.pub")
mkdir -p /root/.ssh
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
grep -qF "$PUB" /root/.ssh/authorized_keys || echo "$PUB" >> /root/.ssh/authorized_keys
echo "master accepts edge key OK"

# 2) Pull live TLS cert from primary Iran edge
TMPCERT=$(mktemp -d)
trap 'rm -rf "$TMPCERT"' EXIT
ssh -i "$KEY_JUMP" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes \
  "root@$JUMP" "tar -C /etc/letsencrypt -czf - live/$DOMAIN archive/$DOMAIN renewal/$DOMAIN.conf 2>/dev/null || tar -C /etc/letsencrypt -czf - live/$DOMAIN" \
  >"$TMPCERT/le.tgz"
ls -la "$TMPCERT/le.tgz"
# Also grab ssl-dhparams / options if present
ssh -i "$KEY_JUMP" -o BatchMode=yes -o ConnectTimeout=10 \
  "root@$JUMP" 'tar -C /etc/letsencrypt -czf - options-ssl-nginx.conf ssl-dhparams.pem 2>/dev/null || true' \
  >"$TMPCERT/le-opts.tgz" || true

# Payload files
SCRIPT_DIR=$(cd "$(dirname "$0")/.." && pwd)
CONF_SRC="$SCRIPT_DIR/deploy/iran-edge/astra-sub-edge-simple.conf"
RUN_SRC="$SCRIPT_DIR/deploy/iran-edge/astra-edge-to-master-run"
UNIT_SRC="$SCRIPT_DIR/deploy/iran-edge/astra-edge-to-master.service"
# When copied to /tmp on master alone:
if [[ ! -f "$CONF_SRC" ]]; then
  CONF_SRC=/tmp/astra-sub-edge-simple.conf
  RUN_SRC=/tmp/astra-edge-to-master-run
  UNIT_SRC=/tmp/astra-edge-to-master.service
fi

install_edge() {
  local HOST="$1" PASS="$2" NAME="$3"
  echo "========== INSTALL $NAME $HOST =========="
  # Stage files on jump, then push to edge (password via jump)
  scp -i "$KEY_JUMP" -o BatchMode=yes -o StrictHostKeyChecking=yes \
    "$EDGE_KEY" "$EDGE_KEY.pub" "$CONF_SRC" "$RUN_SRC" "$UNIT_SRC" "$TMPCERT/le.tgz" \
    "root@$JUMP:/tmp/astra-edge-stage/" 2>/dev/null || {
      ssh -i "$KEY_JUMP" -o BatchMode=yes "root@$JUMP" 'mkdir -p /tmp/astra-edge-stage'
      scp -i "$KEY_JUMP" -o BatchMode=yes \
        "$EDGE_KEY" "$EDGE_KEY.pub" "$CONF_SRC" "$RUN_SRC" "$UNIT_SRC" "$TMPCERT/le.tgz" \
        "root@$JUMP:/tmp/astra-edge-stage/"
    }
  if [[ -s "$TMPCERT/le-opts.tgz" ]]; then
    scp -i "$KEY_JUMP" -o BatchMode=yes "$TMPCERT/le-opts.tgz" "root@$JUMP:/tmp/astra-edge-stage/" || true
  fi

  # Use sshpass+proxy from master to edge; pipe remote script
  sshpass -p "$PASS" ssh -4 -T \
    -o ProxyCommand="ssh -i $KEY_JUMP -o BatchMode=yes -o StrictHostKeyChecking=yes -W %h:%p root@$JUMP" \
    -o PreferredAuthentications=password -o PubkeyAuthentication=no \
    -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 \
    "root@$HOST" bash -s <<EOF
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
echo HOST=\$(hostname) NAME=$NAME

# Fetch staged files from jump (edge can reach jump)
mkdir -p /tmp/astra-in
if command -v sshpass >/dev/null 2>&1; then
  :
else
  apt-get update -qq
  apt-get install -y -qq openssh-client
fi
# Copy from jump using key we already have? Use scp from jump push instead:
EOF

  # Push from jump → edge with sshpass on jump
  ssh -i "$KEY_JUMP" -o BatchMode=yes "root@$JUMP" bash -s <<EOF
set -euo pipefail
command -v sshpass >/dev/null || apt-get install -y -qq sshpass
mkdir -p /tmp/astra-edge-stage
sshpass -p '$PASS' scp -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 \
  /tmp/astra-edge-stage/astra_edge_to_master \
  /tmp/astra-edge-stage/astra_edge_to_master.pub \
  /tmp/astra-edge-stage/astra-sub-edge-simple.conf \
  /tmp/astra-edge-stage/astra-edge-to-master-run \
  /tmp/astra-edge-stage/astra-edge-to-master.service \
  /tmp/astra-edge-stage/le.tgz \
  root@$HOST:/tmp/
# optional opts
if [[ -f /tmp/astra-edge-stage/le-opts.tgz ]]; then
  sshpass -p '$PASS' scp -o StrictHostKeyChecking=accept-new /tmp/astra-edge-stage/le-opts.tgz root@$HOST:/tmp/ || true
fi
sshpass -p '$PASS' ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 root@$HOST 'echo PUSH_OK; ls -la /tmp/astra_edge_to_master /tmp/le.tgz /tmp/astra-sub-edge-simple.conf'
EOF

  sshpass -p "$PASS" ssh -4 -T \
    -o ProxyCommand="ssh -i $KEY_JUMP -o BatchMode=yes -o StrictHostKeyChecking=yes -W %h:%p root@$JUMP" \
    -o PreferredAuthentications=password -o PubkeyAuthentication=no \
    -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 \
    "root@$HOST" bash -s <<EOF
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq nginx autossh curl ca-certificates
# TLS certs
mkdir -p /etc/letsencrypt
tar -C /etc/letsencrypt -xzf /tmp/le.tgz
if [[ -f /tmp/le-opts.tgz ]]; then tar -C /etc/letsencrypt -xzf /tmp/le-opts.tgz || true; fi
# dhparam/options fallbacks
[[ -f /etc/letsencrypt/options-ssl-nginx.conf ]] || curl -fsSL https://raw.githubusercontent.com/certbot/certbot/master/certbot-nginx/certbot_nginx/_internal/tls_configs/options-ssl-nginx.conf -o /etc/letsencrypt/options-ssl-nginx.conf || true
[[ -f /etc/letsencrypt/ssl-dhparams.pem ]] || openssl dhparam -out /etc/letsencrypt/ssl-dhparams.pem 2048
# nginx site
rm -f /etc/nginx/sites-enabled/default
install -m 644 /tmp/astra-sub-edge-simple.conf /etc/nginx/sites-available/astra-sub.conf
ln -sfn /etc/nginx/sites-available/astra-sub.conf /etc/nginx/sites-enabled/astra-sub.conf
# open ports
iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 80 -j ACCEPT
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 443 -j ACCEPT
if command -v ufw >/dev/null 2>&1; then ufw allow 80/tcp; ufw allow 443/tcp; fi
# edge→master key + unit
install -m 600 /tmp/astra_edge_to_master /root/.ssh/astra_edge_to_master
install -m 644 /tmp/astra_edge_to_master.pub /root/.ssh/astra_edge_to_master.pub
install -m 755 /tmp/astra-edge-to-master-run /usr/local/bin/astra-edge-to-master-run
# pin master host
sed -i 's|^MASTER=.*|MASTER=$MASTER_IP|' /usr/local/bin/astra-edge-to-master-run || true
grep -q ASTRA_MASTER_HOST /usr/local/bin/astra-edge-to-master-run || true
install -m 644 /tmp/astra-edge-to-master.service /etc/systemd/system/astra-edge-to-master.service
# known_hosts for master
ssh-keyscan -H $MASTER_IP >> /root/.ssh/known_hosts 2>/dev/null || true
systemctl daemon-reload
nginx -t
systemctl enable --now nginx
systemctl enable --now astra-edge-to-master.service
sleep 2
systemctl --no-pager --full status astra-edge-to-master.service | head -20 || true
# health via local forward
sleep 2
curl -fsS -o /dev/null --connect-timeout 3 --max-time 8 http://127.0.0.1:18081/health && echo LOCAL_TUNNEL_HEALTH_OK || echo LOCAL_TUNNEL_HEALTH_WAIT
curl -k -fsS -o /dev/null --connect-timeout 3 --max-time 8 https://127.0.0.1/health -H 'Host: $DOMAIN' && echo HTTPS_LOCAL_OK || echo HTTPS_LOCAL_WAIT
echo DONE_$NAME
EOF
}

# Edges: sepehr (pw changed), respina (original pw)
install_edge 194.48.198.250 'SepehrAstra#2026s' sepehr
install_edge 45.144.17.110 '9Gw6&b7Ud6@J87' respina
# Fanava password may contain backtick/backslash — prefer env FANAVA_PASS
if [[ -n "${FANAVA_PASS:-}" ]]; then
  install_edge 91.217.166.47 "$FANAVA_PASS" fanava
fi

echo "========== CLUSTER SUMMARY =========="
echo "Primary (existing reverse): $JUMP"
echo "Sepehr outbound: 194.48.198.250"
echo "Respina outbound: 45.144.17.110"
echo "Fanava outbound: 91.217.166.47"
echo "Cloudflare DNS: single A for Active edge only (panel auto-failover)."
