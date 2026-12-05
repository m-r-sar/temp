#!/usr/bin/env python3
"""lab6.py - клієнт, скрипт навантаження і перевірки для ЛР6 (лише стандартна бібліотека).

Адреса Магазину: змінна SHOP_URL або deploy/state.env (її створює up.sh).

Команди:
  state                       GET /state
  reset                       POST /admin/reset
  buy --user u1 [--qty 1]     одне замовлення
  config [--mode simple|2pc] [--delay N] [--naive on|off] [--pause 0.2]
  txlog [--limit N]           журнал координатора tx_log
  last-tx                     tx_id останньої транзакції
  tx-ids                      усі tx_id (від найстарішої)
  sale [--users 20]           одночасний розпродаж: u1..uN купують по 1 станції (+ перевірки)
  double [--user u1]          «подвійне натискання»: два одночасні замовлення одного покупця
  check                       перевірки розділу 8 (код виходу 0 = усе гаразд)
  scenario 1.1|1.2|1.3|2.6    готові сценарії (HTTP-частина)
"""
import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

INITIAL_STOCK = 10
PRICE = 1000
INITIAL_BALANCE = 1500
ACCOUNTS = 20


def base_url():
    url = os.getenv("SHOP_URL")
    if url:
        return url.rstrip("/")
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", "deploy", "state.env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if line.startswith("SHOP_URL="):
                return line.split("=", 1)[1].strip()
    sys.exit("Не знайдено адресу Магазину: задайте SHOP_URL=http://<IP>:8080 або запустіть deploy/up.sh")


BASE = None


def http(method, path, body=None, timeout=180):
    """Повертає (status, json|None, секунд). Помилку з'єднання повертає як status=0."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except Exception as e:  # noqa: BLE001
        return 0, {"error": "connection: %s" % e}, time.time() - t0
    try:
        parsed = json.loads(raw.decode() or "null")
    except ValueError:
        parsed = None
    return status, parsed, time.time() - t0


def pp(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


# ----------------------------------------------------------------------
def cmd_state(_):
    st, js, _ = http("GET", "/state")
    print("HTTP", st)
    pp(js)


def cmd_reset(_):
    st, js, _ = http("POST", "/admin/reset", {})
    print("HTTP", st, js)
    return st == 200


def cmd_buy(a):
    st, js, dt = http("POST", "/orders", {"user": a.user, "product": a.product, "qty": a.qty})
    print("HTTP %s  %s  (%.2f s)" % (st, json.dumps(js, ensure_ascii=False), dt))


def cmd_config(a):
    body = {}
    if a.mode:
        body["mode"] = a.mode
    if a.delay is not None:
        body["decision_delay"] = a.delay
    if a.naive:
        body["naive"] = a.naive == "on"
    if a.pause is not None:
        body["pause"] = a.pause
    st, js, _ = http("POST", "/admin/config", body) if body else http("GET", "/admin/config")
    print("HTTP", st, json.dumps(js))


def tx_rows(limit):
    st, rows, _ = http("GET", "/admin/tx_log?limit=%d" % limit)
    if st != 200 or not isinstance(rows, list):
        print("Магазин недоступний або повернув помилку (HTTP %s): %s" % (st, rows), file=sys.stderr)
        return None
    return rows


def cmd_txlog(a):
    rows = tx_rows(a.limit)
    if rows is None:
        return
    print("%-38s %-8s %-6s %-8s %s" % ("tx_id", "state", "wh_ack", "bank_ack", "decided_at"))
    for r in reversed(rows or []):
        print("%-38s %-8s %-6s %-8s %s" % (r["tx_id"], r["state"], r["wh_ack"], r["bank_ack"], r["decided_at"]))


def cmd_last_tx(_):
    rows = tx_rows(1)
    if not rows:
        sys.exit("tx_log порожній або Магазин недоступний")
    print(rows[0]["tx_id"])


def cmd_tx_ids(_):
    for r in reversed(tx_rows(200) or []):
        print(r["tx_id"])


# ---------------------------------------------------------------------- навантаження
def burst(users, product="p1"):
    """Усі запити стартують одночасно (Barrier). Повертає список (user, status, body, sec)."""
    barrier = threading.Barrier(len(users))
    results = []
    lock = threading.Lock()

    def worker(u):
        barrier.wait()
        st, js, dt = http("POST", "/orders", {"user": u, "product": product, "qty": 1})
        with lock:
            results.append((u, st, js, dt))

    threads = [threading.Thread(target=worker, args=(u,)) for u in users]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def wait_settled(timeout=60):
    """Чекає, поки не залишиться PENDING-замовлень і PREPARED-транзакцій."""
    end = time.time() + timeout
    js = None
    while time.time() < end:
        st, js, _ = http("GET", "/state")
        if st == 200 and js:
            prepared = sum(((js["tx"].get(k) or {}).get("PREPARED", 0)) for k in ("warehouse", "bank"))
            if js["orders"].get("PENDING", 0) == 0 and prepared == 0 and not js.get("errors"):
                return js
        time.sleep(1)
    return js


def summarize(results, title):
    codes = {}
    for _, st, _, _ in results:
        codes[st] = codes.get(st, 0) + 1
    avg = sum(r[3] for r in results) / max(len(results), 1)
    print("\n=== %s ===" % title)
    print("відповіді:", ", ".join("%s x %d" % (k, v) for k, v in sorted(codes.items())))
    print("середній час відповіді: %.3f с, максимум: %.3f с" % (avg, max(r[3] for r in results)))
    return codes, avg


def check_invariants(js, quiet=False):
    """Перевірки розділу 8. Повертає True, якщо всі виконуються."""
    ok_all = True

    def check(name, cond, detail=""):
        nonlocal ok_all
        ok_all &= bool(cond)
        if not quiet:
            print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, detail))

    if js is None or js.get("stock") is None or js.get("balances") is None:
        print("  [FAIL] немає даних GET /state (сервіс недоступний?)")
        return False
    stock = js["stock"].get("p1", 0)
    confirmed = js["orders"].get("CONFIRMED", 0)
    balances = js["balances"]
    debited = INITIAL_BALANCE * ACCOUNTS - sum(balances.values())
    prepared = sum(((js["tx"].get(k) or {}).get("PREPARED", 0)) for k in ("warehouse", "bank"))
    started = (js["tx"].get("coordinator") or {}).get("STARTED", 0)
    check("залишок на складі не від'ємний", stock >= 0, "(stock=%s)" % stock)
    check("продано + залишок = %d" % INITIAL_STOCK, confirmed + stock == INITIAL_STOCK,
          "(CONFIRMED=%s + stock=%s)" % (confirmed, stock))
    check("баланс жодного покупця не від'ємний", all(v >= 0 for v in balances.values()),
          "(min=%s)" % min(balances.values()))
    check("списано = CONFIRMED x %d грн" % PRICE, debited == confirmed * PRICE,
          "(списано=%s, CONFIRMED x %d=%s)" % (debited, PRICE, confirmed * PRICE))
    check("немає PENDING-замовлень", js["orders"].get("PENDING", 0) == 0,
          "(PENDING=%s)" % js["orders"].get("PENDING", 0))
    check("немає транзакцій PREPARED у учасників", prepared == 0, "(PREPARED=%s)" % prepared)
    check("немає STARTED у журналі координатора", started == 0, "(STARTED=%s)" % started)
    return ok_all


def cmd_check(_):
    st, js, _ = http("GET", "/state")
    print("GET /state:")
    pp(js)
    print("\nПеревірки (розділ 8):")
    ok = check_invariants(js)
    print("РЕЗУЛЬТАТ:", "УСЕ ГАРАЗД" if ok else "Є ПОРУШЕННЯ")
    sys.exit(0 if ok else 1)


def do_sale(n, title):
    users = ["u%d" % i for i in range(1, n + 1)]
    t0 = time.time()
    results = burst(users)
    total = time.time() - t0
    codes, avg = summarize(results, title)
    print("загальний час: %.2f с" % total)
    js = wait_settled()
    print("\nGET /state:")
    pp(js)
    debited = INITIAL_BALANCE * ACCOUNTS - sum((js["balances"] or {}).values()) if js and js.get("balances") else None
    print("\nТаблиця результатів:")
    print("| 201 | 409 | 402 | 503 | залишок на складі | списано грн |")
    print("| %d | %d | %d | %d | %s | %s |" % (codes.get(201, 0), codes.get(409, 0), codes.get(402, 0),
                                               codes.get(503, 0), (js or {}).get("stock"), debited))
    print("\nПеревірки (розділ 8):")
    ok = check_invariants(js)
    return codes, avg, ok


def cmd_sale(a):
    do_sale(a.users, "Розпродаж: %d покупців одночасно, режим %s" % (a.users, a.label or ""))


def do_double(user):
    results = burst([user, user])
    for _, st, js, dt in results:
        print("HTTP %s %s (%.2f c)" % (st, json.dumps(js, ensure_ascii=False), dt))
    js = wait_settled()
    print("\nGET /state:")
    pp(js)
    print("\nбаланс %s = %s (має бути 500, не від'ємний)" % (user, (js["balances"] or {}).get(user)))
    print("Перевірки (розділ 8):")
    return check_invariants(js)


def cmd_double(a):
    do_double(a.user)


def seq_latency(n=5):
    """Середній час ОДНОГО замовлення без конкуренції (послідовно)."""
    http("POST", "/admin/reset", {})
    times = []
    for i in range(1, n + 1):
        st, _, dt = http("POST", "/orders", {"user": "u%d" % i, "product": "p1", "qty": 1})
        if st == 201:
            times.append(dt)
    return sum(times) / max(len(times), 1)


def setup(mode, naive=False, delay=0):
    http("POST", "/admin/config", {"mode": mode, "naive": naive, "decision_delay": delay})
    if not cmd_reset(None):
        sys.exit("reset не пройшов - перевірте сервіси")


def cmd_scenario(a):
    sid = a.id
    if sid == "1.1":
        setup("simple")
        print("\n--- POST /orders u1 ---")
        st, js, dt = http("POST", "/orders", {"user": "u1", "product": "p1", "qty": 1})
        print("HTTP", st, js)
        print("\n--- GET /orders/{id} ---")
        pp(http("GET", "/orders/%s" % js["order_id"])[1])
        print("\n--- GET /state ---")
        pp(http("GET", "/state")[1])
    elif sid == "1.2":
        for naive in (True, False):
            setup("simple", naive=naive)
            do_sale(20, "Сценарій 1.2, %s версія резервування" % ("НАЇВНА (SELECT + пауза + UPDATE)" if naive else "АТОМАРНА (UPDATE ... WHERE qty >= N)"))
        print("\nОчікування правильної версії: 10 x 201, 10 x 409, залишок 0, списано 10000.")
    elif sid == "1.3":
        setup("simple")
        print("Подвійне натискання u1 (рівень 1):")
        do_double("u1")
    elif sid == "2.6":
        print("Порівняння середнього часу одного замовлення (5 послідовних покупок):")
        setup("simple")
        t1 = seq_latency()
        setup("2pc")
        t2 = seq_latency()
        setup("simple")
        _, avg1, _ = do_sale(20, "Рівень 1 (без 2PC), розпродаж")
        setup("2pc")
        _, avg2, ok = do_sale(20, "Рівень 2 (2PC), розпродаж")
        print("\n=== ПІДСУМОК ПОРІВНЯННЯ ===")
        print("послідовно, 1 замовлення: рівень 1 = %.3f с, 2PC = %.3f с (x%.1f)" % (t1, t2, t2 / t1 if t1 else 0))
        print("розпродаж, середній час:  рівень 1 = %.3f с, 2PC = %.3f с" % (avg1, avg2))
        print("перевірки 2PC:", "PASS" if ok else "FAIL")
    else:
        sys.exit("Невідомий сценарій. Для 2.1-2.5 використовуйте tools/run_scenarios.sh")


def main():
    global BASE
    try:  # Windows: UTF-8 і LF замість cp125x і CRLF (інакше tx_id у bash матиме зайвий \r)
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    except Exception:  # noqa: BLE001
        pass
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("state").set_defaults(fn=cmd_state)
    sub.add_parser("reset").set_defaults(fn=cmd_reset)
    b = sub.add_parser("buy")
    b.add_argument("--user", required=True)
    b.add_argument("--product", default="p1")
    b.add_argument("--qty", type=int, default=1)
    b.set_defaults(fn=cmd_buy)
    c = sub.add_parser("config")
    c.add_argument("--mode", choices=["simple", "2pc"])
    c.add_argument("--delay", type=float)
    c.add_argument("--naive", choices=["on", "off"])
    c.add_argument("--pause", type=float)
    c.set_defaults(fn=cmd_config)
    t = sub.add_parser("txlog")
    t.add_argument("--limit", type=int, default=20)
    t.set_defaults(fn=cmd_txlog)
    sub.add_parser("last-tx").set_defaults(fn=cmd_last_tx)
    sub.add_parser("tx-ids").set_defaults(fn=cmd_tx_ids)
    s = sub.add_parser("sale")
    s.add_argument("--users", type=int, default=20)
    s.add_argument("--label", default="")
    s.set_defaults(fn=cmd_sale)
    d = sub.add_parser("double")
    d.add_argument("--user", default="u1")
    d.set_defaults(fn=cmd_double)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    sc = sub.add_parser("scenario")
    sc.add_argument("id", choices=["1.1", "1.2", "1.3", "2.6"])
    sc.set_defaults(fn=cmd_scenario)
    args = p.parse_args()
    BASE = base_url()
    args.fn(args)


if __name__ == "__main__":
    main()
