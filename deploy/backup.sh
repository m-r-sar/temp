#!/usr/bin/env bash
# ./backup.sh - резервна копія баз shop, warehouse, bank (mysqldump) у S3:
#   s3://<bucket>/backups/<дата-час>/<db>.sql.gz
# Виконується НА інстансі Магазину (там є клієнт mysqldump і роль LabInstanceProfile для S3).
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"
source ./state.env
TS=$(date +%Y%m%d-%H%M%S)
./ssh.sh shop "bash -s" <<EOF
set -e
source <(sudo cat /etc/lab6.env)
for db in shop warehouse bank; do
  mysqldump -h "\$DB_HOST" -u "\$DB_USER" -p"\$DB_PASSWORD" --single-transaction --no-tablespaces --databases \$db \
    | gzip | aws s3 cp - "s3://\$S3_BUCKET/backups/$TS/\$db.sql.gz" --region us-east-1
done
aws s3 ls "s3://\$S3_BUCKET/backups/$TS/" --region us-east-1
EOF
echo "Готово: s3://$BUCKET/backups/$TS/"
