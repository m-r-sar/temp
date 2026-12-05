#!/usr/bin/env bash
# ./ssh.sh <shop|warehouse|bank> [команда...]
# Без команди - інтерактивний SSH. З командою - виконує її на інстансі й виходить.
# Приклади:
#   ./ssh.sh shop
#   ./ssh.sh bank 'sudo systemctl stop bank'
#   ./ssh.sh shop 'sudo journalctl -u shop -n 40 --no-pager'
set -euo pipefail
cd "$(dirname "$0")"
[ -f state.env ] || { echo "Немає state.env - спершу ./up.sh"; exit 1; }
# shellcheck disable=SC1091
source ./state.env
svc="${1:-}"; shift || true
case "$svc" in
  shop) ip="$SHOP_IP" ;; warehouse) ip="$WH_IP" ;; bank) ip="$BANK_IP" ;;
  *) echo "usage: $0 <shop|warehouse|bank> [command...]"; exit 1 ;;
esac
exec ssh -i "$KEY_FILE" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
  -o LogLevel=ERROR -o ConnectTimeout=10 "ec2-user@$ip" "$@"
