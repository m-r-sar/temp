"""Спільні утиліти для всіх трьох сервісів (Магазин, Склад, Банк).

* env()            - читання змінних середовища
* Pool             - простий пул з'єднань з MySQL (RDS)
* init_database()  - CREATE DATABASE / CREATE TABLE IF NOT EXISTS з очікуванням RDS
* run_tx()         - виконує функцію в одній транзакції БД з повтором при deadlock
* serve()          - запуск HTTP-сервера (waitress, або вбудований Flask)

Усі секрети (пароль БД тощо) приходять зі змінних середовища (/etc/lab6.env).
"""
import logging
import os
import queue
import threading
import time
from contextlib import contextmanager

import pymysql
from pymysql.cursors import DictCursor

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("lab6")


def env(name, default=None):
    value = os.getenv(name)
    return default if value is None or value == "" else value


def env_bool(name, default=False):
    return str(env(name, str(default))).lower() in ("1", "true", "yes", "on")


DB_HOST = env("DB_HOST", "127.0.0.1")
DB_PORT = int(env("DB_PORT", "3306"))
DB_USER = env("DB_USER", "admin")
DB_PASSWORD = env("DB_PASSWORD", "")


class Pool:
    """Мінімальний пул з'єднань. З'єднання береться лише на час короткої
    транзакції (ніколи під час HTTP-викликів до інших сервісів)."""

    def __init__(self, db_name, size=None):
        self.db_name = db_name
        self.size = size or int(env("DB_POOL", "12"))
        self.q = queue.Queue()
        self.created = 0
        self.lock = threading.Lock()

    def _new(self):
        return pymysql.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
            database=self.db_name, charset="utf8mb4", cursorclass=DictCursor,
            autocommit=False, connect_timeout=5,
        )

    def get(self, timeout=15):
        try:
            conn = self.q.get_nowait()
        except queue.Empty:
            make = False
            with self.lock:
                if self.created < self.size:
                    self.created += 1
                    make = True
            if make:
                try:
                    return self._new()
                except Exception:
                    with self.lock:
                        self.created -= 1
                    raise
            conn = self.q.get(timeout=timeout)
        try:
            conn.ping(reconnect=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = self._new()
        return conn

    def put(self, conn):
        try:
            conn.rollback()  # завершуємо можливу незакриту транзакцію
            self.q.put(conn)
        except Exception:
            with self.lock:
                self.created -= 1
            try:
                conn.close()
            except Exception:
                pass

    @contextmanager
    def connection(self):
        conn = self.get()
        try:
            yield conn
        finally:
            self.put(conn)


def init_database(db_name, ddl_list, wait_seconds=900):
    """Чекає на доступність RDS, створює власну БД сервісу та таблиці."""
    deadline = time.time() + wait_seconds
    while True:
        try:
            conn = pymysql.connect(host=DB_HOST, port=DB_PORT, user=DB_USER,
                                   password=DB_PASSWORD, connect_timeout=5,
                                   charset="utf8mb4")
            with conn.cursor() as cur:
                cur.execute("CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4" % db_name)
                cur.execute("USE `%s`" % db_name)
                for ddl in ddl_list:
                    cur.execute(ddl)
            conn.commit()
            conn.close()
            log.info("database '%s' is ready", db_name)
            return
        except Exception as exc:  # RDS ще піднімається
            if time.time() > deadline:
                raise
            log.warning("waiting for database (%s)", exc)
            time.sleep(5)


def run_tx(pool, fn, attempts=4):
    """fn(cursor) виконується в одній транзакції; commit після успіху.
    При deadlock (1213) / lock wait timeout (1205) транзакція повторюється."""
    for attempt in range(attempts):
        with pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    result = fn(cur)
                conn.commit()
                return result
            except pymysql.err.OperationalError as exc:
                conn.rollback()
                if exc.args and exc.args[0] in (1213, 1205) and attempt < attempts - 1:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
            except Exception:
                conn.rollback()
                raise


def fetch_all(cur, sql, args=None):
    """execute() повертає КІЛЬКІСТЬ рядків (int), а не дані - тому окремий helper."""
    cur.execute(sql, args)
    return cur.fetchall()


def serve(app, port):
    threads = int(env("THREADS", "64"))
    try:
        from waitress import serve as waitress_serve
        log.info("serving on :%s (waitress, %s threads)", port, threads)
        waitress_serve(app, host="0.0.0.0", port=port, threads=threads,
                       connection_limit=500, backlog=256)
    except ImportError:
        log.info("serving on :%s (flask dev server)", port)
        app.run(host="0.0.0.0", port=port, threaded=True)
