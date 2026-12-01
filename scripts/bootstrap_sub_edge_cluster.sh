#!/bin/bash
# Bootstrap Iran sub-edge servers for sub.vokqem.ir cluster.
# Run on MASTER (foreign). Jumps via existing edge when direct SSH is blocked.
set -euo pipefail

KEY=/root/.ssh/astra_sub_rtunnel
JUMP=5.202.8.221
DOMAIN=sub.vokqem.ir
TUNNEL_PORT=18081
LOCAL_TLS=18443

if [[ ! -f "$KEY" ]]; then
  echo "missing $KEY" >&2
  exit 1
fi
command -v sshpass >/dev/null || apt-get install -y -qq sshpass

PUB=$(cat "${KEY}.pub")
MASTER_IP=$(curl -4 -fsS --max-time 5 https://api.ipify.org || echo 31.15.16.12)
echo "MASTER_IP=$MASTER_IP"

ssh_jump_pw() {
  local host="$1" pass="$2"
  shift 2
  sshpass -p "$pass" ssh -4 -T \
    -o ProxyCommand="ssh -i $KEY -o BatchMode=yes -o StrictHostKeyChecking=yes -W %h:%p root@$JUMP" \
    -o PreferredAuthentications=password -o PubkeyAuthentication=no \
    -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 \
    "root@$host" "$@"
}

ssh_direct() {
  local host="$1"
  shift
  ssh -4 -T -i "$KEY" -o BatchMode=yes -o ConnectTimeout=12 \
    -o StrictHostKeyChecking=accept-new "root@$host" "$@"
}

open_ssh_for_master() {
  local host="$1" pass="$2" name="$3"
  echo "===== whitelist+key $name $host ====="
  ssh_jump_pw "$host" "$pass" bash -s <<EOF
set -euo pipefail
echo OK_HOST=\$(hostname)
ip -4 -br addr || true
mkdir -p /root/.ssh
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
grep -q 'astra-sub-rtunnel@' /root/.ssh/authorized_keys 2>/dev/null || echo '$PUB' >> /root/.ssh/authorized_keys
MASTER='$MASTER_IP'
if command -v ufw >/dev/null 2>&1; then
  ufw allow OpenSSH >/dev/null 2>&1 || true
  ufw allow 80/tcp >/dev/null 2>&1 || true
  ufw allow 443/tcp >/dev/null 2>&1 || true
  ufw allow from "\$MASTER" to any port 22 proto tcp >/dev/null 2>&1 || true
fi
iptables -C INPUT -s "\$MASTER" -p tcp --dport 22 -j ACCEPT 2>/dev/null || iptables -I INPUT -s "\$MASTER" -p tcp --dport 22 -j ACCEPT
iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 80 -j ACCEPT
iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 443 -j ACCEPT
iptables -C INPUT -s $JUMP -p tcp --dport 22 -j ACCEPT 2>/dev/null || iptables -I INPUT -s $JUMP -p tcp --dport 22 -j ACCEPT
# Some Iran DC panels put REJECT early — put ACCEPT at top again
iptables -D INPUT -s "\$MASTER" -p tcp --dport 22 -j ACCEPT 2>/dev/null || true
iptables -I INPUT 1 -s "\$MASTER" -p tcp --dport 22 -j ACCEPT
command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null 2>&1 || true
# also try firewalld
if command -v firewall-cmd >/dev/null 2>&1; then
  firewall-cmd --permanent --add-service=http >/dev/null 2>&1 || true
  firewall-cmd --permanent --add-service=https >/dev/null 2>&1 || true
  firewall-cmd --permanent --add-rich-rule="rule family=ipv4 source address=\$MASTER port port=22 protocol=tcp accept" >/dev/null 2>&1 || true
  firewall-cmd --reload >/dev/null 2>&1 || true
fi
echo FIREWALL_DONE
ss -lntp | grep ':22' || true
iptables -L INPUT -n --line-numbers | head -40 || true
EOF
}

ensure_direct() {
  local host="$1" pass="$2" name="$3"
  if ssh_direct "$host" 'echo DIRECT_OK' 2>/dev/null | grep -q DIRECT_OK; then
    echo "direct OK $name"
    return 0
  fi
  echo "direct FAIL $name — retry whitelist"
  open_ssh_for_master "$host" "$pass" "$name"
  sleep 2
  if ssh_direct "$host" 'echo DIRECT_OK' 2>/dev/null | grep -q DIRECT_OK; then
    echo "direct OK after whitelist $name"
    return 0
  fi
  echo "WARN: still no direct SSH to $name ($host) — will use jump for install; master tunnel needs inbound 22" >&2
  return 1
}

# Args filled by caller via env EDGE_HOSTS
# Format lines: IP|PASSWORD|NAME
open_ssh_for_master 194.48.198.250 'SepehrAstra#2026s' sepehr
open_ssh_for_master 45.144.17.110 '9Gw6&b7Ud6@J87' respina

echo "===== direct probes ====="
set +e
for SPEC in '194.48.198.250|SepehrAstra#2026s|sepehr' '45.144.17.110|9Gw6&b7Ud6@J87|respina'; do
  IFS='|' read -r H P N <<<"$SPEC"
  ensure_direct "$H" "$P" "$N"
done
