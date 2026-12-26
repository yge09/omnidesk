#!/usr/bin/env bash
# OmniDesk v4.1.0 — One-click coturn (STUN + UDP/TCP TURN) installer for Alibaba Cloud / Ubuntu / Debian
# Automatically wires OMNIDESK_TURN_URLS into /etc/systemd/system/omnidesk-relay.service
# so ALL connected Mac / Windows / Linux / Android clients get WebRTC TURN automatically with zero manual config!

set -euo pipefail

PUBLIC_IP="${1:-}"
TURN_USER="${TURN_USER:-omnidesk}"
TURN_PASS="${TURN_PASS:-$(openssl rand -hex 12 2>/dev/null || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')}"
TURN_PORT="${TURN_PORT:-3478}"
MIN_PORT="${MIN_PORT:-49152}"
MAX_PORT="${MAX_PORT:-65535}"

if [[ -z "$PUBLIC_IP" ]]; then
  PUBLIC_IP=$(curl -fsS --max-time 4 http://100.100.100.200/latest/meta-data/eipv4 2>/dev/null || \
              curl -fsS --max-time 4 https://api.ipify.org 2>/dev/null || \
              curl -fsS --max-time 4 http://members.3322.org/dyndns/getip 2>/dev/null || true)
fi

if [[ -z "$PUBLIC_IP" ]]; then
  echo "无法自动检测公网 IP，请传参运行：sudo bash $0 <你的公网IP>"
  exit 1
fi

PRIVATE_IP=$(hostname -I | awk '{print $1}')
echo "==> 公网 IP: $PUBLIC_IP | 内网 IP: $PRIVATE_IP | TURN 端口: $TURN_PORT"

echo "==> 1/4 安装 coturn..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq coturn

echo "==> 2/4 写入 /etc/turnserver.conf..."
cat >/etc/turnserver.conf <<EOF
listening-port=${TURN_PORT}
listening-ip=0.0.0.0
relay-ip=${PRIVATE_IP}
external-ip=${PUBLIC_IP}/${PRIVATE_IP}
min-port=${MIN_PORT}
max-port=${MAX_PORT}
fingerprint
lt-cred-mech
realm=omnidesk.local
user=${TURN_USER}:${TURN_PASS}
no-multicast-peers
no-loopback-peers
no-cli
no-tlsv1
no-tlsv1_1
simple-log
log-file=/var/log/turnserver.log
EOF

if [[ -f /etc/default/coturn ]]; then
  sed -i 's/^#*TURNSERVER_ENABLED=.*/TURNSERVER_ENABLED=1/' /etc/default/coturn || true
  grep -q '^TURNSERVER_ENABLED=1' /etc/default/coturn || echo 'TURNSERVER_ENABLED=1' >> /etc/default/coturn
fi

echo "==> 3/4 启动 coturn 并设置开机自启..."
systemctl enable coturn
systemctl restart coturn

TURN_SPEC="turn:${PUBLIC_IP}:${TURN_PORT}|${TURN_USER}|${TURN_PASS}"
SERVICE_FILE="/etc/systemd/system/omnidesk-relay.service"
if [[ -f "$SERVICE_FILE" ]]; then
  echo "==> 4/4 自动写入 OMNIDESK_TURN_URLS 到 ${SERVICE_FILE} 并重启中继..."
  sed -i '/OMNIDESK_TURN_URLS=/d' "$SERVICE_FILE"
  sed -i "/^\[Service\]/a Environment=\"OMNIDESK_TURN_URLS=${TURN_SPEC}\"" "$SERVICE_FILE"
  systemctl daemon-reload
  systemctl restart omnidesk-relay
  sleep 1
  curl -fsS http://127.0.0.1:8765/api/health || true
  echo ""
else
  echo "==> 未找到 ${SERVICE_FILE}，请手动在中继环境变量中设置："
  echo "    OMNIDESK_TURN_URLS=\"${TURN_SPEC}\""
fi

echo ""
echo "=================================================================="
echo "  coturn (STUN + UDP/TCP TURN) 安装完成！"
echo "  TURN 凭据: ${TURN_SPEC}"
echo "  请在阿里云轻量应用服务器控制台 → 防火墙 放行以下端口："
echo "    - TCP ${TURN_PORT}"
echo "    - UDP ${TURN_PORT}"
echo "    - UDP ${MIN_PORT}-${MAX_PORT} (或先测试 TCP/UDP ${TURN_PORT} + UDP ${MIN_PORT}-${MAX_PORT})"
echo "=================================================================="
