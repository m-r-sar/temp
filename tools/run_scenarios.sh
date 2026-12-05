#!/usr/bin/env bash
# ./run_scenarios.sh <1.1 1.2 1.3 2.1 2.2 2.3 2.4 2.5 2.6 | all>
# Проганяє сценарії з розділів 6-7 завдання і зберігає журнали у ../reports/ (для звіту).
# Сценарії 2.2-2.5 самі зупиняють/запускають служби по SSH і чекають потрібний час.
set -uo pipefail
export MSYS_NO_PATHCONV=1
HERE="$(cd "$(dirname "$0")" && pwd)"
DEPLOY="$HERE/../deploy"
REPORTS="$HERE/../reports"
mkdir -p "$REPORTS"
# shellcheck disable=SC1091
source "$DEPLOY/state.env" || { echo "Немає deploy/state.env - спершу deploy/up.sh"; exit 1; }
# Шукаємо РОБОЧИЙ Python 3 (у Windows "python3" часто - заглушка Microsoft Store, що друкує лише "Python ")
PY=()
for cand in python3 python "py -3"; do
  out=$($cand -c 'import sys; print(sys.version_info[0])' 2>/dev/null | tr -d '\r\n') || out=""
  if [ "$out" = "3" ]; then read -r -a PY <<< "$cand"; break; fi
done
[ ${#PY[@]} -gt 0 ] || { echo "Не знайдено робочий Python 3 (встановіть його або в WSL: sudo apt install python3)"; exit 1; }
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
# відносний шлях до скрипта: Windows-Python не розуміє шляхів виду /c/Users/...
L6() { ( cd "$HERE" && "${PY[@]}" lab6.py "$@" ); }
SSH() { "$DEPLOY/ssh.sh" "$@"; }
TS=$(date +%Y%m%d-%H%M%S)

hdr()  { echo; echo "################ $* ################"; }
step() { echo; echo "--- $* ---"; }
# стан транзакції у учасника (запит з інстансу Магазину: учасники недоступні з інтернету)
wh_tx()   { SSH shop "curl -s -m 5 http://$WH_PRIV:8081/tx/$1" || true; echo; }
bank_tx() { SSH shop "curl -s -m 5 http://$BANK_PRIV:8082/tx/$1" || true; echo; }
show_tx() { echo "tx $1:"; echo -n "  Склад: "; wh_tx "$1"; echo -n "  Банк:  "; bank_tx "$1"; }
wait_up() {  # чекаємо /health Магазину після перезапуску
  for _ in $(seq 1 60); do
    curl -s -m 3 "$SHOP_URL/health" | grep -q ok && return 0; sleep 1
  done; return 1
}
sleep_msg() { echo "(чекаю $1 с: $2)"; sleep "$1"; }

# ---------------------------------------------------------------- 1.x
s1_1() {
  hdr "Сценарій 1.1. Звичайна покупка (рівень 1)"
  L6 scenario 1.1
  step "Чеки в S3"
  aws s3 ls "s3://$BUCKET/receipts/" --region us-east-1
  for k in $(aws s3 ls "s3://$BUCKET/receipts/" --region us-east-1 | awk '{print $4}'); do
    aws s3 cp "s3://$BUCKET/receipts/$k" - --region us-east-1; echo
  done
}
s1_2() { hdr "Сценарій 1.2. Розпродаж: наївна і атомарна версії"; L6 scenario 1.2; }
s1_3() { hdr "Сценарій 1.3. Подвійне натискання"; L6 scenario 1.3; }

# ---------------------------------------------------------------- 2.x
prep2pc() { L6 config --mode 2pc --delay 0 --naive off >/dev/null; L6 reset; }

s2_1() {
  hdr "Сценарій 2.1. Успішна транзакція і голос NO"
  prep2pc
  step "1) покупка u1: обидва YES -> COMMIT"
  L6 buy --user u1
  step "2) повторна покупка u1: Банк голосує NO (залишилось 500 грн) -> ABORT"
  L6 buy --user u1
  step "tx_log (журнал координатора)"; L6 txlog
  step "Стан транзакцій у учасників (GET /tx/{tx_id})"
  for id in $(L6 tx-ids | tr -d '\r'); do show_tx "$id"; done
  step "GET /state (склад 9, u1 = 500)"; L6 state
  step "Журнал Магазину"; SSH shop "sudo journalctl -u shop -n 80 --no-pager -o cat | grep -v \"Sending signal\" | tail -25"
  step "Журнал Складу";  SSH warehouse "sudo journalctl -u warehouse -n 12 --no-pager -o cat"
  step "Журнал Банку";   SSH bank "sudo journalctl -u bank -n 12 --no-pager -o cat"
}

s2_2() {
  hdr "Сценарій 2.2. Учасник недоступний (Банк зупинено)"
  prep2pc
  SSH bank "sudo systemctl stop bank"; echo "Банк зупинено"
  step "Замовлення u2 -> очікуємо 503"
  L6 buy --user u2
  step "Запускаю Банк знову"; SSH bank "sudo systemctl start bank"
  sleep_msg 12 "finisher доставить abort Банку, Банк запишеться ABORTED"
  step "tx_log"; L6 txlog
  step "Стан транзакції"; for id in $(L6 tx-ids | tr -d '\r'); do show_tx "$id"; done
  step "GET /state (склад 10, u2 = 1500)"; L6 state
}

s2_3() {
  hdr "Сценарій 2.3. Збій координатора (SIGKILL Магазину під час DECISION_DELAY)"
  prep2pc; L6 config --delay 30 >/dev/null
  step "Замовлення u3 у фоні (зависне на 30 с)"
  L6 buy --user u3 > "$REPORTS/bg-2.3-$TS.out" 2>&1 &
  sleep_msg 5 "обидва учасники мають бути PREPARED"
  TX=$(L6 last-tx | tr -d '\r'); echo "tx_id = $TX"
  step "ДО збою: tx_log і стан учасників"; L6 txlog; show_tx "$TX"
  step "Прямо в БД учасників (колонка state)"
  "$DEPLOY/db.sh" warehouse "SELECT tx_id,item,amount,state FROM tx" || true
  "$DEPLOY/db.sh" bank "SELECT tx_id,item,amount,state FROM tx" || true
  step "SIGKILL Магазину"
  SSH shop "sudo systemctl kill -s SIGKILL shop"
  sleep 3; wait_up && echo "Магазин перезапущено systemd (Restart=always)"
  sleep_msg 8 "recovery: STARTED -> ABORT, finisher доставляє abort"
  step "ПІСЛЯ перезапуску: tx_log і стан учасників"; L6 txlog; show_tx "$TX"
  step "Відповідь клієнта (u3) - очікуємо обрив з'єднання"; cat "$REPORTS/bg-2.3-$TS.out" 2>/dev/null
  step "Фрагмент журналу Магазину (journalctl)"; SSH shop "sudo journalctl -u shop -n 80 --no-pager -o cat | grep -v \"Sending signal\" | tail -30"
  step "GET /state (склад 10, u3 = 1500)"; L6 state
}

s2_4() {
  hdr "Сценарій 2.4. Збій учасника після голосування (Банк зупинено у вікні PREPARED)"
  prep2pc; L6 config --delay 30 >/dev/null
  step "Замовлення u4 у фоні"
  L6 buy --user u4 > "$REPORTS/bg-2.4-$TS.out" 2>&1 &
  sleep_msg 5 "обидва учасники PREPARED"
  TX=$(L6 last-tx | tr -d '\r'); echo "tx_id = $TX"
  show_tx "$TX"
  SSH bank "sudo systemctl stop bank"; echo "Банк ЗУПИНЕНО"
  sleep_msg 32 "закінчується затримка, координатор записує COMMIT"
  step "Відповідь клієнта u4"; cat "$REPORTS/bg-2.4-$TS.out" 2>/dev/null
  step "Поки Банк зупинений: tx_log (COMMIT, bank_ack=0), Склад, Банк (БД)"
  L6 txlog; echo -n "Склад: "; wh_tx "$TX"
  echo "Банк недоступний по HTTP, але рядок у БД зберігся:"
  "$DEPLOY/db.sh" bank "SELECT tx_id,item,amount,state FROM tx" || true
  sleep_msg 30 "Банк лежить ~1 хвилину; координатор повторює commit кожні 5 с"
  step "Запускаю Банк"; SSH bank "sudo systemctl start bank"
  echo -n "Банк одразу після старту: "; bank_tx "$TX"
  sleep_msg 10 "finisher доставляє commit"
  step "Після відновлення"; L6 txlog; show_tx "$TX"
  step "Журнал Магазину (повторні спроби)"; SSH shop "sudo journalctl -u shop -n 80 --no-pager -o cat | grep -v \"Sending signal\" | tail -25"
  step "GET /state (склад 9, u4 = 500)"; L6 state
  echo
  echo "Пояснення: рішення COMMIT уже записане в tx_log, а Банк проголосував YES -> від'їзду назад немає."
  echo "Координатор НЕ скасовує транзакцію, а повторює commit, доки Банк не підтвердить."
}

s2_5() {
  hdr "Сценарій 2.5. Блокування"
  prep2pc
  step "1) 9 покупок u1..u9 (на складі лишається 1)"
  for i in 1 2 3 4 5 6 7 8 9; do L6 buy --user u$i; done
  step "2) DECISION_DELAY=60"; L6 config --delay 60
  step "3) замовлення u10 у фоні"
  L6 buy --user u10 > "$REPORTS/bg-2.5-$TS.out" 2>&1 &
  sleep_msg 4 "u10 «завис» у вікні між фазами"
  TX=$(L6 last-tx | tr -d '\r'); echo "tx_id u10 = $TX"
  step "4) стан учасників під час затримки (обидва PREPARED)"; show_tx "$TX"
  L6 state | head -25
  step "5) замовлення u11 -> 409, хоча остання станція ще не продана (її утримує PREPARED)"
  L6 buy --user u11
  step "Склад у БД: qty=0, а u10 ще не отримав відповідь"
  "$DEPLOY/db.sh" warehouse "SELECT product,qty FROM stock; SELECT tx_id,state FROM tx WHERE state='PREPARED'" || true
  sleep_msg 62 "чекаємо завершення затримки"
  step "6) відповідь u10 (очікуємо 201)"; cat "$REPORTS/bg-2.5-$TS.out"
  L6 config --delay 0 >/dev/null
  step "Підсумок"; L6 state
  echo
  echo "Пояснення: учасник у PREPARED вже пообіцяв виконати commit (ресурс списано в БД), але не знає"
  echo "рішення: воно може бути і COMMIT, і ABORT. Самостійно commit - небезпечно (координатор міг"
  echo "вирішити ABORT через NO іншого учасника), самостійно abort - теж (інший учасник міг вже"
  echo "зафіксувати COMMIT). Тому він чекає координатора -> блокування ресурсів."
}

s2_6() { hdr "Сценарій 2.6. Розпродаж через 2PC + порівняння з рівнем 1"; L6 scenario 2.6; }

run() {
  case "$1" in
    1.1) s1_1;; 1.2) s1_2;; 1.3) s1_3;;
    2.1) s2_1;; 2.2) s2_2;; 2.3) s2_3;; 2.4) s2_4;; 2.5) s2_5;; 2.6) s2_6;;
    all) for s in 1.1 1.2 1.3 2.1 2.2 2.3 2.4 2.5 2.6; do run "$s"; done;;
    *) echo "Невідомий сценарій: $1"; exit 1;;
  esac
}

[ $# -ge 1 ] || { sed -n '2,5p' "$0"; exit 1; }
for sc in "$@"; do
  LOG="$REPORTS/scenario-$sc-$TS.log"
  run "$sc" 2>&1 | tee "$LOG"
  echo "(журнал збережено: $LOG)"
done
L6 config --mode 2pc --delay 0 --naive off >/dev/null 2>&1 || true
