#!/usr/bin/env bash
# ./allow_my_ip.sh - якщо ваша публічна IP-адреса змінилась (інший Wi-Fi, VPN),
# відкриває SSH (порт 22) для нової адреси в усіх трьох security groups.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"
source ./state.env
export AWS_DEFAULT_REGION=us-east-1 AWS_PAGER=""
MY="$(curl -s https://checkip.amazonaws.com | tr -d '[:space:]')/32"
for sg in "$SG_SHOP" "$SG_WH" "$SG_BANK"; do
  aws ec2 authorize-security-group-ingress --group-id "$sg" --protocol tcp --port 22 --cidr "$MY" 2>/dev/null \
    && echo "SSH дозволено для $MY у $sg" || echo "Правило для $MY у $sg вже існує"
done
