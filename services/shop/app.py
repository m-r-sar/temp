"""Магазин (порт 8080) - єдиний сервіс, доступний з інтернету.

Режими (змінна MODE або POST /admin/config):
  2pc    (за замовчуванням) - рівень 2: Магазин = КООРДИНАТОР двофазного підтвердження
  simple                    - рівень 1: послідовні виклики Склад -> Банк з компенсацією

Координатор (2PC):
  1. tx_log: STARTED  (+ order PENDING)               -> журнал на диску (RDS)
  2. prepare -> Склад і Банк паралельно (тайм-аут)    -> голоси YES/NO/ERR
  3. DECISION_DELAY (лише коли обидва YES) - вікно для імітації збою
  4. tx_log: COMMIT|ABORT (+ order CONFIRMED|FAILED) в ОДНІЙ транзакції БД  <- точка невідворотності
  5. commit/abort -> учасникам; відповідь покупцю; недоставлене дошле фоновий finisher
  Відновлення при старті: STARTED -> ABORT; COMMIT/ABORT без підтверджень -> повторна відправка.
"""
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import requests
from requests.adapters import HTTPAdapter
from flask import Flask, jsonify, request

from common import Pool, init_database, run_tx, serve, env, log, fetch_all

PORT = int(env("PORT", "8080"))
WAREHOUSE_URL = env("WAREHOUSE_URL", "http://127.0.0.1:8081").rstrip("/")
BANK_URL = env("BANK_URL", "http://127.0.0.1:8082").rstrip("/")
S3_BUCKET = env("S3_BUCKET", "")
AWS_REGION = env("AWS_REGION", "us-east-1")
PREPARE_TIMEOUT = float(env("PREPARE_TIMEOUT", "5"))   # секунд на відповідь учасника у фазі 1
RETRY_INTERVAL = float(env("RETRY_INTERVAL", "5"))     # період повторної відправки рішення

# Поточна конфігурація (можна міняти під час роботи через POST /admin/config).
CFG = {
    "mode": env("MODE", "2pc"),
    "decision_delay": float(env("DECISION_DELAY", "0")),  # секунд
    "naive": False,
}

app = Flask(__name__)
pool = Pool("shop")
EX = ThreadPoolExecutor(max_workers=64)
http = requests.Session()
http.mount("http://", HTTPAdapter(pool_connections=4, pool_maxsize=64))
PRICES = {}
_s3 = None

DDL = [
    "CREATE TABLE IF NOT EXISTS orders ("
    " order_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(32) NOT NULL,"
    " product VARCHAR(32) NOT NULL, qty INT NOT NULL, amount INT NOT NULL,"
    " status VARCHAR(16) NOT NULL, reason VARCHAR(64) NULL, receipt TINYINT NOT NULL DEFAULT 0,"
    " created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),"
    " updated_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),"
    " INDEX idx_status (status)) ENGINE=InnoDB",
    # Журнал координатора: state = STARTED | COMMIT | ABORT; *_ack = учасник підтвердив рішення
    "CREATE TABLE IF NOT EXISTS tx_log ("
    " tx_id VARCHAR(64) PRIMARY KEY, state VARCHAR(16) NOT NULL,"
    " wh_ack TINYINT NOT NULL DEFAULT 0, bank_ack TINYINT NOT NULL DEFAULT 0,"
    " created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),"
    " decided_at TIMESTAMP(3) NULL,"
    " updated_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),"
    " INDEX idx_state (state)) ENGINE=InnoDB",
]


# ----------------------------------------------------------------------
# HTTP-клієнт до учасників
# ----------------------------------------------------------------------
def call(base, path, body=None, method="POST", timeout=(2, 5)):
    """Повертає (status, json) або (None, None) при помилці з'єднання/тайм-ауті."""
    try:
        r = http.request(method, base + path, json=body, timeout=timeout)
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data
    except requests.RequestException as exc:
        log.warning("call %s%s failed: %s", base, path, exc.__class__.__name__)
        return None, None


def parse_vote(status, data):
    if status == 200 and isinstance(data, dict) and data.get("vote") in ("YES", "NO"):
        return data["vote"], data.get("reason")
    return "ERR", "service_unavailable"


def price_of(product):
    """(price, status): status = ok | unknown | unavailable."""
    if product not in PRICES:
        st, data = call(WAREHOUSE_URL, "/products", method="GET", timeout=(2, 4))
        if st != 200 or not isinstance(data, dict):
            return None, "unavailable"
        PRICES.update({k: v["price"] for k, v in data.items()})
    if product in PRICES:
        return PRICES[product], "ok"
    return None, "unknown"


# ----------------------------------------------------------------------
# S3: чеки
# ----------------------------------------------------------------------
def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3", region_name=AWS_REGION)
    return _s3


def write_receipt(order_id):
    """Чек receipts/<order_id>.json. Якщо S3 недоступний, finisher повторить пізніше."""
    if not S3_BUCKET:
        return True
    try:
        def load(cur):
            cur.execute("SELECT order_id, user_id, product, qty, amount, status, created_at, updated_at "
                        "FROM orders WHERE order_id=%s", (order_id,))
            return cur.fetchone()
        row = run_tx(pool, load)
        if not row or row["status"] != "CONFIRMED":
            return False
        body = {"order_id": row["order_id"], "tx_id": row["order_id"], "user": row["user_id"],
                "product": row["product"], "qty": row["qty"], "amount": row["amount"],
                "status": row["status"], "confirmed_at": str(row["updated_at"])}
        s3().put_object(Bucket=S3_BUCKET, Key="receipts/%s.json" % order_id,
                        Body=json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8"),
                        ContentType="application/json")
        run_tx(pool, lambda cur: cur.execute("UPDATE orders SET receipt=1 WHERE order_id=%s", (order_id,)))
        return True
    except Exception as exc:
        log.warning("receipt for %s failed (%s) - will retry in background", order_id, exc)
        return False


def clear_receipts():
    if not S3_BUCKET:
        return
    try:
        paginator = s3().get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix="receipts/"):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                s3().delete_objects(Bucket=S3_BUCKET, Delete={"Objects": keys})
    except Exception as exc:
        log.warning("clear receipts failed: %s", exc)


# ----------------------------------------------------------------------
# Журнал координатора
# ----------------------------------------------------------------------
def insert_order(cur, order_id, user, product, qty, amount, with_tx):
    cur.execute("INSERT INTO orders (order_id, user_id, product, qty, amount, status) "
                "VALUES (%s,%s,%s,%s,%s,'PENDING')", (order_id, user, product, qty, amount))
    if with_tx:
        cur.execute("INSERT INTO tx_log (tx_id, state) VALUES (%s,'STARTED')", (order_id,))


def write_decision(tx_id, decision, reason=None):
    """Рішення і статус замовлення фіксуються ОДНІЄЮ транзакцією БД."""
    def q(cur):
        cur.execute("UPDATE tx_log SET state=%s, decided_at=NOW(3) WHERE tx_id=%s AND state='STARTED'",
                    (decision, tx_id))
        if decision == "COMMIT":
            cur.execute("UPDATE orders SET status='CONFIRMED' WHERE order_id=%s", (tx_id,))
        else:
            cur.execute("UPDATE orders SET status='FAILED', reason=%s WHERE order_id=%s", (reason, tx_id))
    run_tx(pool, q)


def mark_ack(tx_id, col):
    assert col in ("wh_ack", "bank_ack")
    run_tx(pool, lambda cur: cur.execute("UPDATE tx_log SET %s=1 WHERE tx_id=%%s" % col, (tx_id,)))


def send_decision(tx_id, decision, to_wh=True, to_bank=True, timeout=(2, 3)):
    """Фаза 2: надіслати рішення; ack записується в tx_log."""
    path = "commit" if decision == "COMMIT" else "abort"
    want = "COMMITTED" if decision == "COMMIT" else "ABORTED"

    def one(base, col, name):
        st, data = call(base, "/tx/%s/%s" % (tx_id, path), {}, timeout=timeout)
        got = data.get("state") if isinstance(data, dict) else None
        if st == 200 and got == want:
            mark_ack(tx_id, col)
            log.info("tx %s: %s acknowledged %s", tx_id, name, decision)
            return True
        if st == 200 and got in ("COMMITTED", "ABORTED"):
            log.error("tx %s: %s is %s but decision is %s (protocol violation)", tx_id, name, got, decision)
        else:
            log.warning("tx %s: %s did not acknowledge %s yet", tx_id, name, decision)
        return False

    futures = []
    if to_wh:
        futures.append(EX.submit(one, WAREHOUSE_URL, "wh_ack", "warehouse"))
    if to_bank:
        futures.append(EX.submit(one, BANK_URL, "bank_ack", "bank"))
    for f in futures:
        f.result()


# ----------------------------------------------------------------------
# Фонове доведення рішень до учасників + дозапис чеків
# ----------------------------------------------------------------------
def finisher_pass():
    rows = run_tx(pool, lambda cur: fetch_all(
        cur, "SELECT tx_id, state, wh_ack, bank_ack FROM tx_log "
             "WHERE state IN ('COMMIT','ABORT') AND (wh_ack=0 OR bank_ack=0) "
             "AND decided_at < NOW(3) - INTERVAL 2 SECOND "
             "ORDER BY created_at LIMIT 50"))
    for r in rows:
        log.info("finisher: re-sending %s for tx %s (wh_ack=%s bank_ack=%s)",
                 r["state"], r["tx_id"], r["wh_ack"], r["bank_ack"])
        send_decision(r["tx_id"], r["state"], to_wh=not r["wh_ack"], to_bank=not r["bank_ack"])
    if S3_BUCKET:
        pending = run_tx(pool, lambda cur: fetch_all(
            cur, "SELECT order_id FROM orders WHERE status='CONFIRMED' AND receipt=0 "
                 "AND updated_at < NOW(3) - INTERVAL 3 SECOND LIMIT 50"))
        for r in pending:
            write_receipt(r["order_id"])


def finisher_loop():
    while True:
        try:
            finisher_pass()
        except Exception as exc:
            log.warning("finisher error: %s", exc)
        time.sleep(RETRY_INTERVAL)


def recover():
    """Відновлення координатора після перезапуску (читає журнал tx_log)."""
    started = run_tx(pool, lambda cur: fetch_all(cur, "SELECT tx_id FROM tx_log WHERE state='STARTED'"))
    for r in started:
        log.warning("RECOVERY: tx %s is STARTED without decision -> ABORT", r["tx_id"])
        write_decision(r["tx_id"], "ABORT", "coordinator_crash")
    incomplete = run_tx(pool, lambda cur: fetch_all(
        cur, "SELECT tx_id, state FROM tx_log WHERE state IN ('COMMIT','ABORT') AND (wh_ack=0 OR bank_ack=0)"))
    for r in incomplete:
        log.warning("RECOVERY: tx %s has decision %s, not acknowledged by all -> will re-send", r["tx_id"], r["state"])
    # замовлення без tx_log (режим simple), перервані збоєм
    n = run_tx(pool, lambda cur: cur.execute(
        "UPDATE orders SET status='FAILED', reason='recovered_after_crash' WHERE status='PENDING'"))
    if n:
        log.warning("RECOVERY: %d PENDING orders marked FAILED", n)


# ----------------------------------------------------------------------
# Обробка замовлення
# ----------------------------------------------------------------------
ERR_HTTP = {"out_of_stock": 409, "insufficient_funds": 402, "service_unavailable": 503}


def reply_error(reason):
    return jsonify({"error": reason}), ERR_HTTP.get(reason, 503)


def order_2pc(order_id, user, product, qty, amount):
    tx_id = order_id
    run_tx(pool, lambda cur: insert_order(cur, order_id, user, product, qty, amount, with_tx=True))
    log.info("tx %s STARTED (user=%s product=%s qty=%s amount=%s)", tx_id, user, product, qty, amount)

    # ---- Фаза 1: prepare (паралельно) ----
    fw = EX.submit(call, WAREHOUSE_URL, "/tx/%s/prepare" % tx_id,
                   {"product": product, "qty": qty}, "POST", (2, PREPARE_TIMEOUT))
    fb = EX.submit(call, BANK_URL, "/tx/%s/prepare" % tx_id,
                   {"user": user, "amount": amount}, "POST", (2, PREPARE_TIMEOUT))
    vw, vb = parse_vote(*fw.result()), parse_vote(*fb.result())
    log.info("tx %s votes: warehouse=%s%s bank=%s%s", tx_id, vw[0], "(%s)" % vw[1] if vw[1] else "",
             vb[0], "(%s)" % vb[1] if vb[1] else "")

    # ---- Рішення ----
    if vw[0] == "YES" and vb[0] == "YES":
        delay = CFG["decision_delay"]
        if delay > 0:  # вікно для імітації збою: обидва учасники в стані PREPARED
            log.warning("tx %s: DECISION_DELAY %.0fs (both participants are PREPARED)", tx_id, delay)
            time.sleep(delay)
        decision, reason = "COMMIT", None
    else:
        decision = "ABORT"
        if vw[0] == "NO":
            reason = vw[1]
        elif vb[0] == "NO":
            reason = vb[1]
        else:
            reason = "service_unavailable"
    write_decision(tx_id, decision, reason)  # рішення записано в tx_log
    log.warning("tx %s DECISION %s%s", tx_id, decision, " (%s)" % reason if reason else "")

    # ---- Фаза 2 ----
    send_decision(tx_id, decision)

    if decision == "COMMIT":
        write_receipt(order_id)
        return jsonify({"order_id": order_id, "status": "CONFIRMED"}), 201
    return reply_error(reason)


def release_with_retry(base, path, order_id):
    for _ in range(3):
        st, data = call(base, path, {"order_id": order_id}, timeout=(2, 3))
        if st == 200:
            return True
        time.sleep(1)
    log.error("order %s: compensation %s%s FAILED", order_id, base, path)
    return False


def fail_order(order_id, reason):
    run_tx(pool, lambda cur: cur.execute(
        "UPDATE orders SET status='FAILED', reason=%s WHERE order_id=%s", (reason, order_id)))
    return reply_error(reason)


def order_simple(order_id, user, product, qty, amount):
    """Рівень 1: Склад -> Банк -> запис; при відмові Банку - компенсація на Складі."""
    run_tx(pool, lambda cur: insert_order(cur, order_id, user, product, qty, amount, with_tx=False))
    st, data = call(WAREHOUSE_URL, "/reserve", {"order_id": order_id, "product": product, "qty": qty})
    if st != 200 or not isinstance(data, dict):
        return fail_order(order_id, "service_unavailable")
    if not data.get("ok"):
        return fail_order(order_id, data.get("reason") or "out_of_stock")

    st, data = call(BANK_URL, "/charge", {"order_id": order_id, "user": user, "amount": amount})
    if st != 200 or not isinstance(data, dict):
        release_with_retry(WAREHOUSE_URL, "/release", order_id)
        return fail_order(order_id, "service_unavailable")
    if not data.get("ok"):
        release_with_retry(WAREHOUSE_URL, "/release", order_id)
        return fail_order(order_id, data.get("reason") or "insufficient_funds")

    run_tx(pool, lambda cur: cur.execute("UPDATE orders SET status='CONFIRMED' WHERE order_id=%s", (order_id,)))
    write_receipt(order_id)
    log.info("order %s CONFIRMED (simple mode)", order_id)
    return jsonify({"order_id": order_id, "status": "CONFIRMED"}), 201


# ----------------------------------------------------------------------
# API-контракт Магазину (розділ 5)
# ----------------------------------------------------------------------
@app.post("/orders")
def create_order():
    d = request.get_json(force=True, silent=True) or {}
    user, product, qty = d.get("user"), d.get("product"), d.get("qty", 1)
    if (not isinstance(user, str) or not user or not isinstance(product, str) or not product
            or not isinstance(qty, int) or isinstance(qty, bool) or qty < 1):
        return jsonify({"error": "bad_request"}), 400
    price, status = price_of(product)
    if status == "unavailable":
        return reply_error("service_unavailable")
    if status == "unknown":
        return jsonify({"error": "unknown_product"}), 400
    order_id = str(uuid.uuid4())
    amount = price * qty
    try:
        if CFG["mode"] == "simple":
            return order_simple(order_id, user, product, qty, amount)
        return order_2pc(order_id, user, product, qty, amount)
    except Exception as exc:
        log.exception("order %s crashed: %s", order_id, exc)
        return jsonify({"error": "service_unavailable"}), 503


@app.get("/orders/<order_id>")
def get_order(order_id):
    def q(cur):
        cur.execute("SELECT order_id, user_id, product, qty, status, reason FROM orders WHERE order_id=%s",
                    (order_id,))
        return cur.fetchone()
    r = run_tx(pool, q)
    if not r:
        return jsonify({"error": "not_found"}), 404
    out = {"order_id": r["order_id"], "user": r["user_id"], "product": r["product"],
           "qty": r["qty"], "status": r["status"]}
    if r["reason"]:
        out["reason"] = r["reason"]
    return jsonify(out)


@app.get("/state")
def get_state():
    fw = EX.submit(call, WAREHOUSE_URL, "/state", None, "GET", (2, 5))
    fb = EX.submit(call, BANK_URL, "/state", None, "GET", (2, 5))

    def q(cur):
        cur.execute("SELECT status, COUNT(*) AS c FROM orders GROUP BY status")
        orders = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
        for r in cur.fetchall():
            orders[r["status"]] = r["c"]
        cur.execute("SELECT state, COUNT(*) AS c FROM tx_log GROUP BY state")
        txlog = {"STARTED": 0, "COMMIT": 0, "ABORT": 0}
        for r in cur.fetchall():
            txlog[r["state"]] = r["c"]
        return orders, txlog
    orders, txlog = run_tx(pool, q)
    (sw, dw), (sb, db) = fw.result(), fb.result()
    errors = []
    if sw != 200:
        errors.append("warehouse_unavailable")
    if sb != 200:
        errors.append("bank_unavailable")
    result = {
        "stock": dw["stock"] if sw == 200 else None,
        "balances": db["balances"] if sb == 200 else None,
        "orders": orders,
        "tx": {"coordinator": txlog,
               "warehouse": dw["tx"] if sw == 200 else None,
               "bank": db["tx"] if sb == 200 else None},
        "config": CFG,
    }
    if errors:
        result["errors"] = errors
    return jsonify(result)


@app.post("/admin/reset")
def admin_reset():
    sw, _ = call(WAREHOUSE_URL, "/admin/reset", {}, timeout=(2, 10))
    sb, _ = call(BANK_URL, "/admin/reset", {}, timeout=(2, 10))
    if sw != 200 or sb != 200:
        return reply_error("service_unavailable")

    def q(cur):
        cur.execute("DELETE FROM tx_log")
        cur.execute("DELETE FROM orders")
    run_tx(pool, q)
    PRICES.clear()
    clear_receipts()
    log.warning("RESET done")
    return jsonify({"status": "ok"})


# ---- службові endpoint-и для лабораторної ------------------------------
@app.get("/admin/config")
def admin_config_get():
    return jsonify(CFG)


@app.post("/admin/config")
def admin_config_set():
    """{"mode": "simple|2pc", "decision_delay": 30, "naive": true, "pause": 0.2}"""
    d = request.get_json(force=True, silent=True) or {}
    if d.get("mode") in ("simple", "2pc"):
        CFG["mode"] = d["mode"]
    if "decision_delay" in d:
        CFG["decision_delay"] = float(d["decision_delay"])
    forward = {}
    if "naive" in d:
        CFG["naive"] = bool(d["naive"])
        forward["naive"] = CFG["naive"]
    if "pause" in d:
        forward["pause"] = float(d["pause"])
    if forward:
        call(WAREHOUSE_URL, "/admin/config", forward, timeout=(2, 4))
        call(BANK_URL, "/admin/config", forward, timeout=(2, 4))
    log.warning("CONFIG now: %s", CFG)
    return jsonify(CFG)


@app.get("/admin/tx_log")
def admin_tx_log():
    limit = min(int(request.args.get("limit", "20")), 200)

    def q(cur):
        cur.execute("SELECT tx_id, state, wh_ack, bank_ack, created_at, decided_at FROM tx_log "
                    "ORDER BY created_at DESC LIMIT %s", (limit,))
        return cur.fetchall()
    rows = run_tx(pool, q)
    for r in rows:
        r["created_at"] = str(r["created_at"])
        r["decided_at"] = str(r["decided_at"]) if r["decided_at"] else None
    return jsonify(rows)


@app.get("/health")
def health():
    return jsonify({"status": "ok", "mode": CFG["mode"]})


if __name__ == "__main__":
    init_database("shop", DDL)
    recover()
    threading.Thread(target=finisher_loop, daemon=True, name="finisher").start()
    serve(app, PORT)
