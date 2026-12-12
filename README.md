# ЛР6. Хмарний сервіс з розподіленим зберіганням даних (AWS Learner Lab, 2PC)

Три сервіси на трьох EC2 (Магазин :8080, Склад :8081, Банк :8082), один RDS MySQL (бази shop, warehouse, bank),
S3 для чеків. Магазин - координатор двофазного підтвердження, Склад і Банк - учасники.
Рівень 1 (послідовні виклики з компенсацією) теж реалізований і вмикається перемикачем.

## Структура
``` bash
services/
common.py          # пул з'єднань MySQL, CREATE IF NOT EXISTS, run_tx (повтор при deadlock), запуск сервера
participant.py     # логіка учасника 2PC (спільна для Складу і Банку) + HTTP-контракт з розділу 7
warehouse/app.py   # Склад: stock(qty), tx
bank/app.py        # Банк: accounts(balance), tx
shop/app.py        # Магазин: API з розділу 5, координатор 2PC, tx_log, відновлення, чеки в S3

deploy/
up.sh              # піднімає всю систему однією командою
down.sh            # видаляє все й перевіряє, що нічого не залишилось
ssh.sh             # SSH на shop|warehouse|bank
backup.sh          # mysqldump трьох баз у S3 (backups/)

tools/
lab6.py            # клієнт: buy/state/reset/config/txlog, скрипт навантаження, перевірки розділу 8
run_scenarios.sh   # автоматичний прогін сценаріїв 1.1–2.6 з журналами в reports/

```

## Розгортання і видалення

```bash
cd deploy
./up.sh        # ~10-15 хв: RDS ~7 хв + встановлення ПЗ на EC2 (user data) ~3 хв
./down.sh      # видалення всього; наприкінці друкує 0/0/0/0 = нічого не залишилось
```

Що робить `up.sh`: 
перевіряє облікові дані - пароль БД (випадковий) і ім'я бакета - IP для SSH -
VPC за замовчуванням, підмережа, AMI Amazon Linux 2023 - key pair `lab6-key` (`deploy/lab6-key.pem`) -
4 security groups (shop: 8080 з інтернету; warehouse/bank: 8081/8082 лише від SG shop; rds: 3306 лише від SG трьох сервісів;
22 лише з вашої IP) - S3-бакет і завантаження коду - RDS `db.t3.micro` Single-AZ - EC2 Склад і Банк, потім Магазин
(йому потрібні їхні приватні IP). На EC2 через user data ставляться залежності, береться код репозиторію, пишеться `/etc/lab6.env` і systemd-служба з `Restart=always`.
Усі EC2 мають LabInstanceProfile. Наприкінці `up.sh` чекає `/health` і викликає `POST /admin/reset`.

Стан розгортання лежить у `deploy/state.env` (ID, IP, пароль БД)
`down.sh` шукає ресурси за тегом `Project=lab6`, тому працює, навіть якщо `up.sh` обірвався.


### `tools/lab6.py`

```bash
python3 tools/lab6.py state                          # GET /state
python3 tools/lab6.py reset                          # POST /admin/reset
python3 tools/lab6.py buy --user u1                  # одне замовлення
python3 tools/lab6.py config --mode 2pc --delay 30   # DECISION_DELAY=30 без перезапуску
python3 tools/lab6.py config --mode simple --naive on --pause 0.2   # рівень 1, наївне резервування
python3 tools/lab6.py txlog                          # журнал координатора
python3 tools/lab6.py sale --users 20                # 20 покупців одночасно + перевірки розділу 8
python3 tools/lab6.py double --user u1               # подвійне натискання
python3 tools/lab6.py check                          # перевірки розділу 8, код виходу 0/1
python3 tools/lab6.py scenario х.х                   # запуск заданого сценарію
```

Журнали зберігаються у `reports/scenario-<id>-<час>.log`