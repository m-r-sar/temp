# ЛР6. Хмарний сервіс з розподіленим зберіганням даних (AWS Learner Lab, рівень 2 — 2PC)

Три сервіси на трьох EC2 (Магазин :8080, Склад :8081, Банк :8082), один RDS MySQL (бази shop, warehouse, bank),
S3 для чеків. Магазин — координатор двофазного підтвердження, Склад і Банк — учасники.
Рівень 1 (послідовні виклики з компенсацією) теж реалізований і вмикається перемикачем — потрібен для сценаріїв 1.1–1.3.

## Структура

```
lab6/
├── services/
│   ├── common.py          пул з'єднань MySQL, CREATE IF NOT EXISTS, run_tx (повтор при deadlock), запуск сервера
│   ├── participant.py     логіка учасника 2PC (спільна для Складу і Банку) + HTTP-контракт з розділу 7
│   ├── warehouse/app.py   Склад: stock(qty), tx
│   ├── bank/app.py        Банк: accounts(balance), tx
│   └── shop/app.py        Магазин: API з розділу 5, координатор 2PC, tx_log, відновлення, чеки в S3
├── deploy/
│   ├── up.sh              піднімає всю систему однією командою
│   ├── down.sh            видаляє все й перевіряє, що нічого не залишилось
│   ├── ssh.sh             SSH на shop|warehouse|bank
│   ├── db.sh              SQL-запит до БД сервісу (через Магазин)
│   └── backup.sh          mysqldump трьох баз у S3 (backups/)
├── tools/
│   ├── lab6.py            клієнт: buy/state/reset/config/txlog, скрипт навантаження, перевірки розділу 8
│   └── run_scenarios.sh   автоматичний прогін сценаріїв 1.1–2.6 з журналами в reports/
├── docs/diagrams.md       архітектура і sequence-діаграми
└── .gitignore             *.pem, state.env, tfstate — не потрапляють у git
```

## 2. Підготовка (один раз)

Потрібні: AWS CLI v2, bash (Linux/macOS/**WSL** або Git Bash), `ssh`, `curl`, `openssl`, `python3` (3.8+).
На Windows найпростіше WSL: клонуйте репозиторій у домашню теку WSL (`~/lab6`), а не в `/mnt/c/...`
(інакше `ssh` відмовиться від `.pem` через права доступу).

1. У Learner Lab натисніть **Start Lab**, дочекайтесь зеленого кружка.
2. **AWS Details → AWS CLI → Show** і вставте три рядки в `~/.aws/credentials` (профіль `[default]`):
   `aws_access_key_id`, `aws_secret_access_key`, `aws_session_token`. Регіон скрипти ставлять самі (`us-east-1`).
   Це **єдиний ручний крок** у кожній новій сесії.
3. Перевірка: `aws sts get-caller-identity`.
4. `chmod +x deploy/*.sh tools/*.sh`

## 3. Розгортання і видалення

```bash
cd deploy
./up.sh        # ~10-15 хв: RDS ~7 хв + встановлення ПЗ на EC2 (user data) ~3 хв
./down.sh      # видалення всього; наприкінці друкує 0/0/0/0 = нічого не залишилось
```

Що робить `up.sh` (по порядку): перевіряє облікові дані → пароль БД (випадковий) і ім'я бакета → ваша IP для SSH →
VPC за замовчуванням, підмережа, AMI Amazon Linux 2023 → key pair `lab6-key` (`deploy/lab6-key.pem`) →
4 security groups (shop: 8080 з інтернету; warehouse/bank: 8081/8082 **лише від SG shop**; rds: 3306 **лише від SG трьох сервісів**;
22 лише з вашої IP) → S3-бакет і завантаження коду → RDS `db.t3.micro` Single-AZ → EC2 Склад і Банк, потім Магазин
(йому потрібні їхні приватні IP). На EC2 через **user data** ставляться залежності, береться код (з S3, або `git clone`,
якщо задано `REPO_URL`), пишеться `/etc/lab6.env` (секрети лише тут, не в коді) і systemd-служба з `Restart=always`.
Усі EC2 мають `LabInstanceProfile` (доступ до S3). Наприкінці `up.sh` чекає `/health` і викликає `POST /admin/reset`.

Стан розгортання лежить у `deploy/state.env` (ID, IP, пароль БД) — він у `.gitignore`.
`down.sh` шукає ресурси за тегом `Project=lab6`, тому працює, навіть якщо `up.sh` обірвався.

Корисні змінні для `up.sh`: `REPO_URL=https://github.com/<ви>/<репо>.git` (код з git замість S3; репозиторій має бути публічним
або з токеном в URL), `SSH_CIDR=1.2.3.4/32`, `INSTANCE_TYPE`, `DB_PASSWORD`.

## 4. Опис скриптів

| Скрипт | Призначення |
|---|---|
| `deploy/up.sh` | Створює всі ресурси AWS і запускає сервіси. Ідемпотентність: відмовляється працювати, якщо є `state.env`. |
| `deploy/down.sh` | Термінує EC2, видаляє RDS (без snapshot), бакет (з вмістом), SG (спершу знімає взаємні правила), ключ. Друкує підсумкову перевірку. |
| `deploy/ssh.sh <svc> [cmd]` | `./ssh.sh bank 'sudo systemctl stop bank'`; без команди — інтерактивна сесія. |
| `deploy/db.sh <svc> "SQL"` | `./db.sh bank "SELECT * FROM tx"` — дивитись стан прямо в БД (навіть коли сервіс зупинений). |
| `deploy/backup.sh` | Дамп `shop`, `warehouse`, `bank` у `s3://<bucket>/backups/<час>/` — зробіть скріншот для звіту. |
| `deploy/allow_my_ip.sh` | Якщо змінилась ваша IP (Wi-Fi/VPN) і SSH перестав працювати. |
| `tools/lab6.py` | Клієнт і навантаження, див. нижче. |
| `tools/run_scenarios.sh` | Прогін сценаріїв з автоматичними зупинками служб, паузами і збереженням журналів у `reports/`. |

### `tools/lab6.py` (адреса береться зі `state.env` або `SHOP_URL`)

```bash
python3 tools/lab6.py state                          # GET /state
python3 tools/lab6.py reset                          # POST /admin/reset
python3 tools/lab6.py buy --user u1                  # одне замовлення
python3 tools/lab6.py config --mode 2pc --delay 30   # DECISION_DELAY=30 без перезапуску
python3 tools/lab6.py config --mode simple --naive on --pause 0.2   # рівень 1, наївне резервування
python3 tools/lab6.py txlog                          # журнал координатора
python3 tools/lab6.py sale --users 20                # 20 покупців одночасно (Barrier) + перевірки розділу 8
python3 tools/lab6.py double --user u1               # подвійне натискання
python3 tools/lab6.py check                          # перевірки розділу 8, код виходу 0/1
python3 tools/lab6.py scenario 1.2                   # 1.1 | 1.2 | 1.3 | 2.6
```

Перевірки (розділ 8): залишок ≥ 0; продано + залишок = 10; баланси ≥ 0; списано = CONFIRMED × 1000;
немає PENDING; немає PREPARED у учасників; немає STARTED у `tx_log`.

## 5. Сценарії → команди → що вкласти у звіт

```bash
cd tools
./run_scenarios.sh 1.1 1.2 1.3      # рівень 1
./run_scenarios.sh 2.1 2.2 2.3 2.4 2.5 2.6
./run_scenarios.sh all
```

Журнали зберігаються у `reports/scenario-<id>-<час>.log` — це і є матеріал для вимог «Звіт:».
Тривалість: 2.3 ≈ 1 хв, 2.4 ≈ 2 хв, 2.5 ≈ 1.5 хв, решта — секунди.

| Сценарій | Що відбувається | Що перевірити/сфотографувати |
|---|---|---|
| 1.1 | Режим `simple`, покупка u1 | відповідь 201, `GET /state`, **скріншот бакета S3** з `receipts/<id>.json` |
| 1.2 | Спершу НАЇВНЕ резервування (SELECT, пауза 0,2 с, UPDATE), потім атомарне | наївна: ≈20×201, залишок ≠ 0 (втрачене оновлення); атомарна: 10×201, 10×409, залишок 0, списано 10000. Текст `lab6.py` — «скрипт навантаження» |
| 1.3 | Два одночасні замовлення u1 | одне 201, друге 402, баланс 500; механізм — рядкове блокування InnoDB + умова `balance >= amount` у `WHERE` |
| 2.1 | Успіх; потім u1 знову: Склад YES, Банк NO → ABORT | `tx_log`, GET /tx/{id} у обох учасників, 402, склад 9, u1=500 |
| 2.2 | Банк зупинено → prepare без голосу → ABORT | 503, Склад ABORTED, `GET /state` (склад 10) |
| 2.3 | `DECISION_DELAY=30`, SIGKILL Магазину у вікні | до: обидва PREPARED, `tx_log` STARTED; після: ABORT, учасники ABORTED, `journalctl` з рядками `RECOVERY` |
| 2.4 | `DECISION_DELAY=30`, зупинка Банку у вікні | COMMIT у `tx_log`, Склад COMMITTED, Банк PREPARED (у БД), через ~1 хв після старту Банку — COMMITTED. Пояснення: рішення вже невідворотне |
| 2.5 | Блокування: u10 у вікні, u11 → 409 | обидва PREPARED, відповідь u11 = 409, потім u10 = 201. Пояснення: учасник не знає рішення координатора |
| 2.6 | Розпродаж через 2PC | 10×201, 10×409, залишок 0, 10 000 грн, PREPARED = 0; порівняння часу з рівнем 1 (друкує скрипт) |

Ручний варіант 2.3/2.4 (як у завданні): `./deploy/ssh.sh shop 'sudo systemctl kill -s SIGKILL shop'`,
`./deploy/ssh.sh bank 'sudo systemctl stop bank'` / `start bank`. Затримку можна міняти і так:
`./deploy/ssh.sh shop 'echo DECISION_DELAY=60 | sudo tee /etc/shop.env && sudo systemctl restart shop'`
(або без перезапуску: `lab6.py config --delay 60`).
Стан у учасника: `./deploy/ssh.sh shop 'curl -s http://<WH_PRIV>:8081/tx/<tx_id>'` (IP — у `state.env`).

## 6. Як це працює (для захисту)

**Конкурентність.** Перевірка і зміна — один SQL:
`UPDATE stock SET qty = qty - N WHERE product = P AND qty >= N`; якщо `rowcount = 0` → «не вистачає».
InnoDB блокує рядок, тому паралельні запити виконуються по черзі й кожен бачить свіже значення. Додатково `CHECK (qty >= 0)` /
`CHECK (balance >= 0)` — друга лінія захисту. Наївна версія (`reserve_naive`) читає, спить і пише `qty = прочитане − N`:
20 потоків читають 10 і пишуть 9 → усі отримують 201 (перепродаж).

**Учасник (`participant.py`).** `prepare` = `INSERT tx(PREPARED)` + атомарний `UPDATE ресурсу` в ОДНІЙ транзакції БД
(ресурс одразу утримано, стан у БД, не в пам'яті). `commit`: PREPARED→COMMITTED. `abort`: PREPARED→ABORTED + повернення ресурсу.
Повторні commit/abort ідемпотентні. `abort` для невідомої tx ставить «надгробок» ABORTED: якщо prepare запізниться
(тайм-аут координатора), він побачить ABORTED і проголосує NO, а не утримає ресурс назавжди.

**Координатор (`shop/app.py`).** `tx_log(STARTED)` → prepare обом (паралельно, тайм-аут 5 с) → рішення (`COMMIT` лише якщо обидва YES)
→ **запис рішення і статусу замовлення в одній транзакції БД** → фаза 2 → відповідь покупцю. Недоставлене рішення
дошле фоновий `finisher` (кожні 5 с, ack зберігаються в `tx_log.wh_ack / bank_ack`). Відновлення при старті:
`STARTED` → `ABORT`; `COMMIT/ABORT` без ack → повторна відправка. Чеки S3 для `CONFIRMED` без чека дописує той самий `finisher`.

**Відхилення/рішення, які варто назвати на захисті.**
- `DECISION_DELAY` застосовується лише коли обидва проголосували YES (інакше u11 у сценарії 2.5 теж чекав би 60 с, а завдання очікує негайну 409).
- Сервіси не тримають з'єднання з БД під час HTTP-викликів — пул малий (12), `db.t3.micro` має ≈ 60–80 з'єднань.
- Рівень 1 не стійкий до збою Магазину між «Склад зарезервував» і «Банк списав» (товар залишається утриманим) — саме це розв'язує 2PC.
- 2PC блокуючий: учасник у `PREPARED` чекає координатора необмежено (сценарій 2.5). Альтернативи: 3PC/Paxos Commit/saga.
- Учасники в `PREPARED` без координатора вручну не розблоковуються; в аварії — `./db.sh warehouse "UPDATE ..."` (лише як крайній захід).

## 7. Звіт: чек-лист

- Титульний лист, склад пари, рівень **2**.
- Архітектура і sequence-діаграми: `docs/diagrams.md` (експорт у PNG на mermaid.live).
- Ключові фрагменти коду: `Participant.prepare`, `Participant.abort` (надгробок), `order_2pc`, `recover`, `finisher_pass`.
- Скрипти розгортання: `deploy/up.sh`, `deploy/down.sh` (Terraform не потрібен — дозволено bash+AWS CLI).
- Результати сценаріїв: `reports/*.log` + пояснення з таблиці вище.
- Скріншоти: бакет S3 з `receipts/` і з `backups/` (після `deploy/backup.sh`).
- Посилання на репозиторій; **декларація про використання ШІ** (які інструменти і для чого, у т.ч. генерація цього коду — зазначте чесно).
- Репозиторій: перед `git push` перевірте `git status` — немає `*.pem`, `state.env`, паролів. У парі — коміти обох.

## 8. Типові проблеми

| Симптом | Причина / рішення |
|---|---|
| `ExpiredToken`/`AuthFailure` | Нова сесія Learner Lab — оновіть `~/.aws/credentials`. |
| `up.sh`: «Магазин не відповів» | `./ssh.sh shop 'sudo tail -50 /var/log/lab6-init.log; sudo journalctl -u shop -n 50 --no-pager'`. Часто — RDS ще піднімається (сервіс сам повторює підключення до 15 хв) або `pip` не встановив пакет. |
| SSH `Connection timed out` | Змінилась IP → `./allow_my_ip.sh`. |
| `Permission denied (publickey)` / `UNPROTECTED PRIVATE KEY` | `chmod 400 deploy/lab6-key.pem`; на Windows працюйте з WSL у домашній теці. |
| `down.sh`: SG не видаляється | ENI RDS/EC2 звільняються із затримкою — скрипт повторює 12 разів; якщо не вийшло, запустіть `./down.sh` ще раз. |
| RDS не створюється (`InvalidParameterCombination`/`AccessDenied`) | Learner Lab обмежує класи: використайте `DB_CLASS=db.t3.micro` (за замовчуванням) і Single-AZ. Якщо нема дозволу на `ssm:GetParameters` — скрипт сам переходить на `describe-images`. |
| u11 у 2.5 теж чекає | Перевірте, що `config` застосований: `lab6.py config` покаже поточні `mode`/`decision_delay`. |
| `GET /state` повертає `errors` | Склад або Банк недоступні (зупинені у сценарії); `stock`/`balances` = `null`. |

## 9. Обмеження і можливі покращення

- Тестувалось лише на синтаксис; логіка 2PC відповідає розділу 7 завдання, але перший реальний прогін може виявити дрібниці
  (мережеві тайм-аути, версії пакетів на AL2023, ліміти Learner Lab).
- Немає Terraform (необов'язково за завданням). Можна додати `terraform/` з тими самими ресурсами й `iam_instance_profile = "LabInstanceProfile"`.
- Пароль БД лежить у `/etc/lab6.env` (права 600) і в user data інстансів; для реального продакшену — Secrets Manager (у Learner Lab недоступний/обмежений).
