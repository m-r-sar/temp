#!/usr/bin/env bash
# ./push_code.sh - оновлює КОД на вже піднятих інстансах без перестворення системи
# (завантажує services/ у S3, на кожному EC2 розпаковує і перезапускає службу).
# Використовуйте після правок у services/*.py замість down.sh + up.sh.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"
source ./state.env
export AWS_DEFAULT_REGION=us-east-1 AWS_PAGER=""
tar czf ./code.tar.gz -C .. --exclude='__pycache__' services
aws s3 cp ./code.tar.gz "s3://$BUCKET/code/code.tar.gz" >/dev/null
rm -f ./code.tar.gz
for svc in warehouse bank shop; do
  echo "== $svc"
  ./ssh.sh "$svc" "aws s3 cp s3://$BUCKET/code/code.tar.gz /tmp/code.tar.gz --region us-east-1 >/dev/null && sudo tar xzf /tmp/code.tar.gz -C /opt/lab6 && sudo systemctl restart $svc && sleep 3 && systemctl is-active $svc"
done
echo "Готово. Перевірка: curl \$(grep SHOP_URL state.env | cut -d= -f2)/health"
