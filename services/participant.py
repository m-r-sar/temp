"""Учасник розподіленої транзакції (спільна логіка Складу і Банку).

Реалізація 2PC за способом «запис-резерв» (розділ 7 завдання):

  prepare : АТОМАРНО зменшує ресурс (UPDATE ... WHERE res >= amount) і створює
            рядок tx зі станом PREPARED в ТІЙ САМІЙ транзакції БД -> стан
            «голос YES» переживає перезапуск процесу.
  commit  : PREPARED -> COMMITTED (ресурс уже списано)
  abort   : PREPARED -> ABORTED + повернення ресурсу
            невідома tx -> створюється «надгробок» ABORTED, щоб запізнілий
            prepare (після тайм-ауту координатора) не утримав ресурс назавжди.

Рівень 1 (без 2PC) використовує reserve/charge (= prepare+commit в одній
транзакції) та release/refund (компенсація).

Усі операції ідемпотентні: повторний commit/abort нічого не змінює.
"""
import time

import pymysql
from flask import jsonify, request

from common import run_tx, log

STATES = ("PREPARED", "COMMITTED", "ABORTED", "RELEASED")


class Participant:
    def __init__(self, table, key_col, value_col, no_reason):
        # table/key_col/value_col - довірені константи (не вхід користувача)
        self.table, self.key_col, self.value_col = table, key_col, value_col
        self.no_reason = no_reason

    # ---- DDL ---------------------------------------------------------
    @staticmethod
    def tx_ddl():
        return ("CREATE TABLE IF NOT EXISTS tx ("
                " tx_id VARCHAR(64) PRIMARY KEY,"
                " item VARCHAR(32) NULL,"
                " amount INT NULL,"
                " state VARCHAR(16) NOT NULL,"
                " reason VARCHAR(64) NULL,"
                " updated_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)"
                "   ON UPDATE CURRENT_TIMESTAMP(3)"
                ") ENGINE=InnoDB")

    # ---- Фаза 1 ------------------------------------------------------
    def prepare(self, cur, tx_id, item, amount, final_state="PREPARED"):
        """Повертає (vote, reason). Атомарно: INSERT tx + UPDATE ресурсу."""
        try:
            cur.execute("INSERT INTO tx (tx_id, item, amount, state) VALUES (%s,%s,%s,%s)",
                        (tx_id, item, amount, final_state))
        except pymysql.err.IntegrityError:
            # повторний prepare (ретрай координатора) або вже існує надгробок
            cur.execute("SELECT state, reason FROM tx WHERE tx_id=%s FOR UPDATE", (tx_id,))
            row = cur.fetchone()
            if row["state"] in ("PREPARED", "COMMITTED"):
                return "YES", None
            return "NO", row["reason"] or "aborted"
        # перевірка І зміна - ОДНА атомарна операція на боці БД
        cur.execute(
            "UPDATE %s SET %s = %s - %%s WHERE %s = %%s AND %s >= %%s"
            % (self.table, self.value_col, self.value_col, self.key_col, self.value_col),
            (amount, item, amount))
        if cur.rowcount == 1:
            return "YES", None
        cur.execute("UPDATE tx SET state='ABORTED', reason=%s WHERE tx_id=%s",
                    (self.no_reason, tx_id))
        return "NO", self.no_reason

    def reserve_naive(self, conn, tx_id, item, amount, pause):
        """НАЇВНА версія для демонстрації втраченого оновлення (сценарій 1.2):
        окремі SELECT і UPDATE з паузою між ними. НЕ використовувати в бою."""
        with conn.cursor() as cur:
            cur.execute("INSERT IGNORE INTO tx (tx_id, item, amount, state) VALUES (%s,%s,%s,'COMMITTED')",
                        (tx_id, item, amount))
            conn.commit()
            cur.execute("SELECT %s AS v FROM %s WHERE %s=%%s" % (self.value_col, self.table, self.key_col), (item,))
            row = cur.fetchone()
            conn.commit()
            time.sleep(pause)  # за цей час інші покупці проходять ту саму перевірку
            if row and row["v"] >= amount:
                cur.execute("UPDATE %s SET %s=%%s WHERE %s=%%s" % (self.table, self.value_col, self.key_col),
                            (row["v"] - amount, item))  # перезаписує чужі зміни
                conn.commit()
                return "YES", None
            cur.execute("UPDATE tx SET state='ABORTED', reason=%s WHERE tx_id=%s", (self.no_reason, tx_id))
            conn.commit()
            return "NO", self.no_reason

    # ---- Фаза 2 ------------------------------------------------------
    def commit(self, cur, tx_id):
        cur.execute("SELECT state FROM tx WHERE tx_id=%s FOR UPDATE", (tx_id,))
        row = cur.fetchone()
        if row is None:
            return None
        if row["state"] == "PREPARED":
            cur.execute("UPDATE tx SET state='COMMITTED' WHERE tx_id=%s", (tx_id,))
            return "COMMITTED"
        if row["state"] == "ABORTED":
            log.error("tx %s: commit requested but tx is ABORTED (protocol violation)", tx_id)
        return row["state"]

    def abort(self, cur, tx_id):
        cur.execute("SELECT item, amount, state FROM tx WHERE tx_id=%s FOR UPDATE", (tx_id,))
        row = cur.fetchone()
        if row is None:
            try:  # надгробок: запізнілий prepare побачить ABORTED
                cur.execute("INSERT INTO tx (tx_id, state, reason) VALUES (%s,'ABORTED','tombstone')", (tx_id,))
                return "ABORTED"
            except pymysql.err.IntegrityError:
                cur.execute("SELECT item, amount, state FROM tx WHERE tx_id=%s FOR UPDATE", (tx_id,))
                row = cur.fetchone()
        if row["state"] == "PREPARED":
            cur.execute("UPDATE %s SET %s = %s + %%s WHERE %s = %%s"
                        % (self.table, self.value_col, self.value_col, self.key_col),
                        (row["amount"], row["item"]))
            cur.execute("UPDATE tx SET state='ABORTED' WHERE tx_id=%s", (tx_id,))
            return "ABORTED"
        return row["state"]

    def release(self, cur, tx_id):
        """Компенсація для рівня 1: повернути ресурс уже «зафіксованої» операції."""
        cur.execute("SELECT item, amount, state FROM tx WHERE tx_id=%s FOR UPDATE", (tx_id,))
        row = cur.fetchone()
        if row is None:
            return None
        if row["state"] == "COMMITTED":
            cur.execute("UPDATE %s SET %s = %s + %%s WHERE %s = %%s"
                        % (self.table, self.value_col, self.value_col, self.key_col),
                        (row["amount"], row["item"]))
            cur.execute("UPDATE tx SET state='RELEASED' WHERE tx_id=%s", (tx_id,))
            return "RELEASED"
        return row["state"]

    def get(self, cur, tx_id):
        cur.execute("SELECT state FROM tx WHERE tx_id=%s", (tx_id,))
        row = cur.fetchone()
        return row["state"] if row else None

    def counts(self, cur):
        cur.execute("SELECT state, COUNT(*) AS c FROM tx GROUP BY state")
        result = {s: 0 for s in STATES}
        for r in cur.fetchall():
            result[r["state"]] = r["c"]
        return result


def _vote_json(vote, reason):
    return {"vote": "YES"} if vote == "YES" else {"vote": "NO", "reason": reason}


def _valid(item, amount):
    return (isinstance(item, str) and item != "" and isinstance(amount, int)
            and not isinstance(amount, bool) and amount > 0)


def register_routes(app, P, pool, item_field, amount_field, reserve_path, release_path, cfg):
    """Контракт учасника (розділ 7) + endpoints рівня 1 + /admin/config."""

    @app.post("/tx/<tx_id>/prepare")
    def tx_prepare(tx_id):
        d = request.get_json(force=True, silent=True) or {}
        item, amount = d.get(item_field), d.get(amount_field)
        if not _valid(item, amount):
            return jsonify({"error": "bad_request"}), 400
        vote, reason = run_tx(pool, lambda cur: P.prepare(cur, tx_id, item, amount))
        log.info("tx %s PREPARE %s=%s %s=%s -> %s %s", tx_id, item_field, item, amount_field, amount, vote, reason or "")
        return jsonify(_vote_json(vote, reason))

    @app.post("/tx/<tx_id>/commit")
    def tx_commit(tx_id):
        state = run_tx(pool, lambda cur: P.commit(cur, tx_id))
        log.info("tx %s COMMIT -> %s", tx_id, state)
        if state is None:
            return jsonify({"error": "unknown_tx"}), 404
        return jsonify({"state": state})

    @app.post("/tx/<tx_id>/abort")
    def tx_abort(tx_id):
        state = run_tx(pool, lambda cur: P.abort(cur, tx_id))
        log.info("tx %s ABORT -> %s", tx_id, state)
        return jsonify({"state": state})

    @app.get("/tx/<tx_id>")
    def tx_get(tx_id):
        state = run_tx(pool, lambda cur: P.get(cur, tx_id))
        if state is None:
            return jsonify({"error": "unknown_tx"}), 404
        return jsonify({"state": state})

    # ---- рівень 1 (без 2PC) -------------------------------------------
    @app.post(reserve_path)
    def level1_reserve():
        d = request.get_json(force=True, silent=True) or {}
        order_id, item, amount = d.get("order_id"), d.get(item_field), d.get(amount_field)
        if not order_id or not _valid(item, amount):
            return jsonify({"error": "bad_request"}), 400
        if cfg["naive"]:
            with pool.connection() as conn:
                vote, reason = P.reserve_naive(conn, order_id, item, amount, cfg["pause"])
        else:
            vote, reason = run_tx(pool, lambda cur: P.prepare(cur, order_id, item, amount, "COMMITTED"))
        log.info("order %s %s -> %s %s%s", order_id, reserve_path, vote, reason or "",
                 " (NAIVE)" if cfg["naive"] else "")
        return jsonify({"ok": vote == "YES", "reason": reason})

    @app.post(release_path)
    def level1_release():
        d = request.get_json(force=True, silent=True) or {}
        order_id = d.get("order_id")
        if not order_id:
            return jsonify({"error": "bad_request"}), 400
        state = run_tx(pool, lambda cur: P.release(cur, order_id))
        log.info("order %s %s -> %s", order_id, release_path, state)
        return jsonify({"state": state})

    @app.post("/admin/config")
    def admin_config():
        d = request.get_json(force=True, silent=True) or {}
        if "naive" in d:
            cfg["naive"] = bool(d["naive"])
        if "pause" in d:
            cfg["pause"] = float(d["pause"])
        log.warning("CONFIG now: %s", cfg)
        return jsonify(cfg)

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})
