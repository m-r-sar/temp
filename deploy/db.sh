#!/usr/bin/env bash
# ./db.sh <shop|warehouse|bank> "SQL"
# Виконує SQL-запит у базі сервісу (через інстанс Магазину, бо RDS недоступний ззовні).
# Корисно для звіту: показати стан tx прямо в БД, навіть коли сервіс зупинений.
#   ./db.sh bank "SELECT * FROM tx"
#   ./db.sh shop "SELECT * FROM tx_log"
set -euo pipefail
cd "$(dirname "$0")"
db="${1:?usage: $0 <shop|warehouse|bank> \"SQL\"}"; sql="${2:?SQL required}"
./ssh.sh shop "source <(sudo cat /etc/lab6.env); mysql -h \"\$DB_HOST\" -u \"\$DB_USER\" -p\"\$DB_PASSWORD\" -t $db -e \"$sql\""
