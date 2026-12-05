"""Склад (порт 8081). База даних: warehouse. Доступний лише з Магазину.

Ресурс: stock.qty. Перевірка і зменшення залишку - одна атомарна операція:
    UPDATE stock SET qty = qty - N WHERE product = P AND qty >= N
(плюс CHECK (qty >= 0) як друга лінія захисту).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from flask import Flask, jsonify

from common import Pool, init_database, run_tx, serve, env, env_bool, log
from participant import Participant, register_routes

PORT = int(env("PORT", "8081"))
app = Flask(__name__)
pool = Pool("warehouse")
cfg = {"naive": env_bool("NAIVE_RESERVE", False), "pause": float(env("NAIVE_PAUSE", "0.2"))}
P = Participant("stock", "product", "qty", "out_of_stock")

DDL = [
    "CREATE TABLE IF NOT EXISTS stock ("
    " product VARCHAR(32) PRIMARY KEY, name VARCHAR(100) NOT NULL,"
    " qty INT NOT NULL, price INT NOT NULL,"
    " CONSTRAINT chk_qty_nonneg CHECK (qty >= 0)) ENGINE=InnoDB",
    Participant.tx_ddl(),
]

INITIAL = ("p1", "Зарядна станція", 10, 1000)


def seed(cur):
    cur.execute("INSERT IGNORE INTO stock (product, name, qty, price) VALUES (%s,%s,%s,%s)", INITIAL)


register_routes(app, P, pool, "product", "qty", "/reserve", "/release", cfg)


@app.get("/products")
def products():
    def q(cur):
        cur.execute("SELECT product, qty, price FROM stock")
        return cur.fetchall()
    return jsonify({r["product"]: {"qty": r["qty"], "price": r["price"]} for r in run_tx(pool, q)})


@app.get("/state")
def state():
    def q(cur):
        cur.execute("SELECT product, qty FROM stock")
        stock = {r["product"]: r["qty"] for r in cur.fetchall()}
        return {"stock": stock, "tx": P.counts(cur)}
    return jsonify(run_tx(pool, q))


@app.post("/admin/reset")
def reset():
    def q(cur):
        cur.execute("DELETE FROM tx")
        cur.execute("DELETE FROM stock")
        seed(cur)
    run_tx(pool, q)
    log.warning("RESET: stock p1=10, price=1000")
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    init_database("warehouse", DDL)
    run_tx(pool, seed)
    serve(app, PORT)
