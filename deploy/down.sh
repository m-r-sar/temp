#!/usr/bin/env bash
# ./down.sh - видаляє ВСІ ресурси лабораторної (шукає за тегом Project=lab6 і іменами,
# тому працює навіть якщо ./up.sh завершився помилкою посередині).
set -uo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")"
aws() { command aws "$@" | tr -d '\r'; }   # aws.exe у Git Bash друкує CRLF
export AWS_DEFAULT_REGION=us-east-1
export AWS_PAGER=""
PREFIX=lab6
log() { echo "[$(date +%H:%M:%S)] $*"; }

ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text) || {
  echo "Оновіть облікові дані Learner Lab"; exit 1; }

# ---- EC2 ---------------------------------------------------------------
IDS=$(aws ec2 describe-instances --filters Name=tag:Project,Values=$PREFIX \
      Name=instance-state-name,Values=pending,running,stopping,stopped \
      --query 'Reservations[].Instances[].InstanceId' --output text)
if [ -n "$IDS" ]; then
  log "Видаляю інстанси: $IDS"
  aws ec2 terminate-instances --instance-ids $IDS >/dev/null
  aws ec2 wait instance-terminated --instance-ids $IDS
fi

# ---- RDS ---------------------------------------------------------------
if aws rds describe-db-instances --db-instance-identifier $PREFIX-db >/dev/null 2>&1; then
  log "Видаляю RDS (кілька хвилин)..."
  aws rds delete-db-instance --db-instance-identifier $PREFIX-db --skip-final-snapshot \
      --delete-automated-backups >/dev/null 2>&1
  aws rds wait db-instance-deleted --db-instance-identifier $PREFIX-db
fi
aws rds delete-db-subnet-group --db-subnet-group-name $PREFIX-subnets >/dev/null 2>&1 || true

# ---- S3 ----------------------------------------------------------------
for b in $(aws s3api list-buckets --query "Buckets[?starts_with(Name, '$PREFIX-$ACCOUNT_ID-')].Name" --output text); do
  log "Видаляю бакет $b"
  aws s3 rb "s3://$b" --force >/dev/null
done

# ---- Security groups (спершу знімаємо правила, бо групи посилаються одна на одну) ----
SGS=$(aws ec2 describe-security-groups --filters Name=tag:Project,Values=$PREFIX \
      --query 'SecurityGroups[].GroupId' --output text)
for sg in $SGS; do
  PERMS=$(aws ec2 describe-security-groups --group-ids "$sg" --query 'SecurityGroups[0].IpPermissions' --output json)
  if [ "$PERMS" != "[]" ]; then
    aws ec2 revoke-security-group-ingress --group-id "$sg" --ip-permissions "$PERMS" >/dev/null 2>&1 || true
  fi
done
for sg in $SGS; do
  for attempt in $(seq 1 12); do      # ENI звільняються із затримкою
    aws ec2 delete-security-group --group-id "$sg" >/dev/null 2>&1 && { log "SG $sg видалено"; break; }
    sleep 10
  done
done

# ---- ключ SSH ------------------------------------------------------------
aws ec2 delete-key-pair --key-name $PREFIX-key >/dev/null 2>&1 || true
rm -f ./$PREFIX-key.pem ./state.env

# ---- перевірка ------------------------------------------------------------
log "Перевірка, що нічого не залишилось:"
echo -n "  EC2 (не terminated): "; aws ec2 describe-instances --filters Name=tag:Project,Values=$PREFIX \
  Name=instance-state-name,Values=pending,running,stopping,stopped --query 'length(Reservations[].Instances[])' --output text
echo -n "  Security groups:     "; aws ec2 describe-security-groups --filters Name=tag:Project,Values=$PREFIX --query 'length(SecurityGroups)' --output text
echo -n "  RDS:                 "; aws rds describe-db-instances --query "length(DBInstances[?DBInstanceIdentifier=='$PREFIX-db'])" --output text
echo -n "  S3 бакети:           "; aws s3api list-buckets --query "length(Buckets[?starts_with(Name, '$PREFIX-')])" --output text
echo "(усі значення мають бути 0)"
