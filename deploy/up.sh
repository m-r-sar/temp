#!/usr/bin/env bash
# ./up.sh - піднімає ВСЮ систему однією командою (AWS Academy Learner Lab, us-east-1):
#   key pair, security groups, S3-бакет, RDS MySQL, 3 x EC2 (Склад, Банк, Магазин).
# Єдиний ручний крок: оновити облікові дані Learner Lab (~/.aws/credentials) на початку сесії.
#
# Необов'язкові змінні:  REPO_URL=https://github.com/<you>/<repo>.git  (інакше код іде через S3)
#                        DB_PASSWORD=...  SSH_CIDR=1.2.3.4/32  INSTANCE_TYPE=t3.micro
set -euo pipefail
export MSYS_NO_PATHCONV=1            # Git Bash: не перетворювати /aws/... у шляхи Windows
cd "$(dirname "$0")"
ROOT="$(cd .. && pwd)"

export AWS_DEFAULT_REGION=us-east-1
export AWS_PAGER=""
PREFIX=lab6
INSTANCE_TYPE="${INSTANCE_TYPE:-t3.micro}"
DB_CLASS="${DB_CLASS:-db.t3.micro}"
REPO_URL="${REPO_URL:-}"
STATE=./state.env
KEY_NAME="$PREFIX-key"
KEY_FILE="./$KEY_NAME.pem"

save() { echo "$1=$2" >> "$STATE"; }
log()  { echo "[$(date +%H:%M:%S)] $*"; }

if [ -f "$STATE" ]; then
  echo "Знайдено $STATE - система вже піднята (або попередній запуск не завершився)."
  echo "Спершу виконайте ./down.sh"; exit 1
fi

log "Перевірка облікових даних AWS..."
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text) || {
  echo "Оновіть облікові дані Learner Lab (AWS Details -> AWS CLI -> у ~/.aws/credentials)"; exit 1; }
: > "$STATE"
save ACCOUNT_ID "$ACCOUNT_ID"

DB_PASSWORD="${DB_PASSWORD:-$(openssl rand -hex 12)}"
save DB_PASSWORD "$DB_PASSWORD"
BUCKET="$PREFIX-$ACCOUNT_ID-$(openssl rand -hex 3)"
save BUCKET "$BUCKET"

SSH_CIDR="${SSH_CIDR:-$(curl -s https://checkip.amazonaws.com | tr -d '[:space:]')/32}"
log "SSH (порт 22) буде відкрито лише для $SSH_CIDR"

# ---- мережа ----------------------------------------------------------
VPC_ID=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
AZS=$(aws ec2 describe-instance-type-offerings --location-type availability-zone \
      --filters Name=instance-type,Values="$INSTANCE_TYPE" --query 'InstanceTypeOfferings[].Location' --output text | tr '\t' ',')
SUBNET_ID=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC_ID" Name=availability-zone,Values="$AZS" \
            Name=default-for-az,Values=true --query 'Subnets[0].SubnetId' --output text)
SUBNET_IDS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC_ID" --query 'Subnets[].SubnetId' --output text)
save VPC_ID "$VPC_ID"; save SUBNET_ID "$SUBNET_ID"
log "VPC=$VPC_ID subnet(EC2)=$SUBNET_ID"

# ---- AMI Amazon Linux 2023 --------------------------------------------
AMI_ID=$(aws ssm get-parameters --names /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 \
         --query 'Parameters[0].Value' --output text 2>/dev/null || true)
if [ -z "$AMI_ID" ] || [ "$AMI_ID" = "None" ]; then
  AMI_ID=$(aws ec2 describe-images --owners amazon \
    --filters 'Name=name,Values=al2023-ami-2023.*-kernel-*-x86_64' 'Name=state,Values=available' \
    --query 'sort_by(Images,&CreationDate)[-1].ImageId' --output text)
fi
log "AMI=$AMI_ID"

# ---- ключ SSH ----------------------------------------------------------
if [ ! -f "$KEY_FILE" ]; then
  aws ec2 delete-key-pair --key-name "$KEY_NAME" >/dev/null 2>&1 || true
  aws ec2 create-key-pair --key-name "$KEY_NAME" --query KeyMaterial --output text > "$KEY_FILE"
  chmod 400 "$KEY_FILE"
fi
save KEY_FILE "$KEY_FILE"

# ---- security groups -----------------------------------------------------
mk_sg() {  # name, description
  aws ec2 create-security-group --group-name "$1" --description "$2" --vpc-id "$VPC_ID" \
    --tag-specifications "ResourceType=security-group,Tags=[{Key=Project,Value=$PREFIX},{Key=Name,Value=$1}]" \
    --query GroupId --output text
}
SG_SHOP=$(mk_sg "$PREFIX-shop" "lab6 shop"); save SG_SHOP "$SG_SHOP"
SG_WH=$(mk_sg "$PREFIX-warehouse" "lab6 warehouse"); save SG_WH "$SG_WH"
SG_BANK=$(mk_sg "$PREFIX-bank" "lab6 bank"); save SG_BANK "$SG_BANK"
SG_RDS=$(mk_sg "$PREFIX-rds" "lab6 rds"); save SG_RDS "$SG_RDS"

allow_cidr() { aws ec2 authorize-security-group-ingress --group-id "$1" --protocol tcp --port "$2" --cidr "$3" >/dev/null; }
allow_sg()   { aws ec2 authorize-security-group-ingress --group-id "$1" --protocol tcp --port "$2" --source-group "$3" >/dev/null; }
allow_cidr "$SG_SHOP" 8080 0.0.0.0/0          # Магазин - з інтернету
allow_sg   "$SG_WH"   8081 "$SG_SHOP"         # Склад - лише від SG Магазину
allow_sg   "$SG_BANK" 8082 "$SG_SHOP"         # Банк  - лише від SG Магазину
for sg in "$SG_SHOP" "$SG_WH" "$SG_BANK"; do allow_cidr "$sg" 22 "$SSH_CIDR"; done
for sg in "$SG_SHOP" "$SG_WH" "$SG_BANK"; do allow_sg "$SG_RDS" 3306 "$sg"; done   # RDS - лише від сервісів
log "Security groups готові"

# ---- S3 + код ------------------------------------------------------------
aws s3api create-bucket --bucket "$BUCKET" >/dev/null     # us-east-1: без LocationConstraint
aws s3api put-bucket-tagging --bucket "$BUCKET" --tagging "TagSet=[{Key=Project,Value=$PREFIX}]" >/dev/null || true
CODE_TGZ="./code.tar.gz"   # відносний шлях: aws.exe у Git Bash не розуміє /tmp/...
tar czf "$CODE_TGZ" -C "$ROOT" --exclude='__pycache__' services
aws s3 cp "$CODE_TGZ" "s3://$BUCKET/code/code.tar.gz" >/dev/null
rm -f "$CODE_TGZ"
log "S3 бакет $BUCKET створено, код завантажено"

# ---- RDS -------------------------------------------------------------------
aws rds create-db-subnet-group --db-subnet-group-name "$PREFIX-subnets" \
  --db-subnet-group-description "lab6" --subnet-ids $SUBNET_IDS \
  --tags Key=Project,Value=$PREFIX >/dev/null
aws rds create-db-instance --db-instance-identifier "$PREFIX-db" \
  --db-instance-class "$DB_CLASS" --engine mysql --engine-version 8.0 \
  --allocated-storage 20 --storage-type gp2 \
  --master-username admin --master-user-password "$DB_PASSWORD" \
  --db-subnet-group-name "$PREFIX-subnets" --vpc-security-group-ids "$SG_RDS" \
  --no-multi-az --no-publicly-accessible --backup-retention-period 0 \
  --no-deletion-protection --tags Key=Project,Value=$PREFIX >/dev/null
log "RDS створюється (5-10 хв)..."
aws rds wait db-instance-available --db-instance-identifier "$PREFIX-db"
DB_HOST=$(aws rds describe-db-instances --db-instance-identifier "$PREFIX-db" \
          --query 'DBInstances[0].Endpoint.Address' --output text)
save DB_HOST "$DB_HOST"
log "RDS готовий: $DB_HOST"

# ---- user data ---------------------------------------------------------------
# $1=service(shop|warehouse|bank) $2=port $3=extra env lines
make_user_data() {
  local svc="$1" port="$2" extra="$3" shop_unit=""
  [ "$svc" = "shop" ] && shop_unit="EnvironmentFile=-/etc/shop.env"
  cat <<EOF
#!/bin/bash
exec > /var/log/lab6-init.log 2>&1
set -x
export HOME=/root
dnf install -y python3-pip git mariadb105
pip3 install flask pymysql cryptography requests boto3 waitress
mkdir -p /opt/lab6
if [ -n "$REPO_URL" ]; then
  git clone "$REPO_URL" /opt/lab6
else
  aws s3 cp s3://$BUCKET/code/code.tar.gz /tmp/code.tar.gz --region us-east-1
  tar xzf /tmp/code.tar.gz -C /opt/lab6
fi
cat > /etc/lab6.env <<'ENVEOF'
PORT=$port
DB_HOST=$DB_HOST
DB_USER=admin
DB_PASSWORD=$DB_PASSWORD
AWS_REGION=us-east-1
S3_BUCKET=$BUCKET
$extra
ENVEOF
chmod 600 /etc/lab6.env
echo "DECISION_DELAY=0" > /etc/shop.env
cat > /etc/systemd/system/$svc.service <<'UNITEOF'
[Unit]
Description=lab6 $svc service
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/lab6.env
$shop_unit
Environment=PYTHONUNBUFFERED=1
WorkingDirectory=/opt/lab6/services/$svc
ExecStart=/usr/bin/python3 /opt/lab6/services/$svc/app.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable --now $svc
EOF
}

launch() {  # name svc port sg extra
  local name="$1" svc="$2" port="$3" sg="$4" extra="$5" ud
  ud="./userdata.$svc.sh"
  make_user_data "$svc" "$port" "$extra" > "$ud"
  aws ec2 run-instances --image-id "$AMI_ID" --instance-type "$INSTANCE_TYPE" --key-name "$KEY_NAME" \
    --subnet-id "$SUBNET_ID" --security-group-ids "$sg" --associate-public-ip-address \
    --iam-instance-profile Name=LabInstanceProfile \
    --metadata-options HttpTokens=optional,HttpPutResponseHopLimit=2 \
    --user-data "file://$ud" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$name},{Key=Project,Value=$PREFIX}]" \
    --query 'Instances[0].InstanceId' --output text
  rm -f "$ud"
}

# ---- інстанси: Склад і Банк, потім Магазин (йому потрібні їхні приватні IP) ---
ID_WH=$(launch "$PREFIX-warehouse" warehouse 8081 "$SG_WH" ""); save ID_WH "$ID_WH"
ID_BANK=$(launch "$PREFIX-bank" bank 8082 "$SG_BANK" ""); save ID_BANK "$ID_BANK"
aws ec2 wait instance-running --instance-ids "$ID_WH" "$ID_BANK"
ip_of() { aws ec2 describe-instances --instance-ids "$1" --query "Reservations[0].Instances[0].$2" --output text; }
WH_PRIV=$(ip_of "$ID_WH" PrivateIpAddress); BANK_PRIV=$(ip_of "$ID_BANK" PrivateIpAddress)
save WH_PRIV "$WH_PRIV"; save BANK_PRIV "$BANK_PRIV"

SHOP_EXTRA="WAREHOUSE_URL=http://$WH_PRIV:8081
BANK_URL=http://$BANK_PRIV:8082
MODE=2pc"
ID_SHOP=$(launch "$PREFIX-shop" shop 8080 "$SG_SHOP" "$SHOP_EXTRA"); save ID_SHOP "$ID_SHOP"
aws ec2 wait instance-running --instance-ids "$ID_SHOP"
SHOP_IP=$(ip_of "$ID_SHOP" PublicIpAddress); WH_IP=$(ip_of "$ID_WH" PublicIpAddress); BANK_IP=$(ip_of "$ID_BANK" PublicIpAddress)
save SHOP_IP "$SHOP_IP"; save WH_IP "$WH_IP"; save BANK_IP "$BANK_IP"
save SHOP_URL "http://$SHOP_IP:8080"
log "EC2: shop=$SHOP_IP warehouse=$WH_IP bank=$BANK_IP"

# ---- чекаємо, поки сервіси встановляться й запустяться ------------------------
log "Очікування запуску сервісів (user data: ~3-5 хв)..."
contains() { local r; r=$(curl -s -m "$3" ${4:+-X "$4"} "$1" || true); [[ "$r" == *"$2"* ]]; }
HEALTHY=0
for i in $(seq 1 90); do
  if contains "http://$SHOP_IP:8080/health" ok 5; then HEALTHY=1; break; fi
  sleep 10
done
[ "$HEALTHY" = 1 ] || {
  echo "Магазин не відповів. Діагностика: ./ssh.sh shop 'sudo tail -50 /var/log/lab6-init.log; sudo journalctl -u shop -n 50'"; exit 1; }
RESET_OK=0
for i in $(seq 1 30); do
  if contains "http://$SHOP_IP:8080/admin/reset" ok 20 POST; then RESET_OK=1; break; fi
  sleep 10
done
[ "$RESET_OK" = 1 ] || { echo "POST /admin/reset не пройшов - перевірте Склад і Банк (./ssh.sh warehouse ...)"; exit 1; }

cat <<EOF

================ СИСТЕМА ГОТОВА ================
Магазин:  http://$SHOP_IP:8080      (curl http://$SHOP_IP:8080/state)
SSH:      ./ssh.sh shop|warehouse|bank
S3:       s3://$BUCKET
Сценарії: ../tools/run_scenarios.sh all
Видалити: ./down.sh
================================================
EOF
