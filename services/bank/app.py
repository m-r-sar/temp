"""Банк (порт 8082). База даних: bank. Доступний лише з Магазину.

Ресурс: accounts.balance. Перевірка і списання - одна атомарна операція:
    UPDATE accounts SET balance = balance - A WHERE user_id = U AND balance >= A
Два одночасні списання з одного рахунку серіалізуються рядковим блокуванням
InnoDB: друге бачить уже зменшений баланс і не проходить умову balance >= A.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from flask import Flask, jsonify

from common import Pool, init_database, run_tx, serve, env, env_bool, log
from participant import Participant, register_routes

PORT = int(env("PORT", "8082"))
app = Flask(__name__)
pool = Pool("bank")
cfg = {"naive": env_bool("NAIVE_RESERVE", False), "pause": float(env("NAIVE_PAUSE", "0.2"))}
P = Participant("accounts", "user_id", "balance", "insufficient_funds")

DDL = [
    "CREATE TABLE IF NOT EXISTS accounts ("
    " user_id VARCHAR(32) PRIMARY KEY, balance INT NOT NULL,"
    " CONSTRAINT chk_balance_nonneg CHECK (balance >= 0)) ENGINE=InnoDB",
    Participant.tx_ddl(),
]


def seed(cur):
    for i in range(1, 21):
        cur.execute("INSERT IGNORE INTO accounts (user_id, balance) VALUES (%s, 1500)", ("u%d" % i,))


register_routes(app, P, pool, "user", "amount", "/charge", "/refund", cfg)


@app.get("/state")
def state():
    def q(cur):
        cur.execute("SELECT user_id, balance FROM accounts")
        balances = {r["user_id"]: r["balance"] for r in cur.fetchall()}
        return {"balances": balances, "tx": P.counts(cur)}
    return jsonify(run_tx(pool, q))


@app.post("/admin/reset")
def reset():
    def q(cur):
        cur.execute("DELETE FROM tx")
        cur.execute("DELETE FROM accounts")
        seed(cur)
    run_tx(pool, q)
    log.warning("RESET: accounts u1-u20 = 1500")
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    init_database("bank", DDL)
    run_tx(pool, seed)
    serve(app, PORT)
