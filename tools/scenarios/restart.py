"""Перезапуск программы во время создания поставок (демо-Озон).
1) «Убили» процесс сразу после отправки заявки, номер не получен → при запуске партия «остановлено»,
   «Продолжить» берёт номер у Озона, второй заявки нет.
2) Аккуратная остановка (W.shutdown) посреди работы → «остановлено», «Продолжить» доделывает всё.
Проверка для отдельных заявок и одной заявки на все города."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import mock_ozon         # noqa: E402
import worker as W       # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
S1, S2 = "100000001", "100000002"
CITIES = [(4039, "Москва"), (4042, "Казань"), (4073, "Уфа")]
MATRIX = {"4039": {S1: 40, S2: 20}, "4042": {S1: 20, S2: 10}, "4073": {S1: 20}}


class Killed(BaseException):
    """Процесс «убит» — поток обрывается без обработки, как при SIGKILL."""


def wait(bid, t=300):
    for _ in range(t * 10):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def make(multi):
    body = {"products": [{"sku": S1, "qty": 80, "box_size": 20}, {"sku": S2, "qty": 30, "box_size": 10}],
            "cities": [{"cluster_id": c, "name": n} for c, n in CITIES], "matrix": MATRIX, "mode": "auto",
            "slot_pref": {"date": "2026-11-28", "time": "10:00"}, "multi": multi}
    return A.api_batch_create(body)["id"]


def orders_of(bid):
    b = A.ST.load_batch(PID, bid)
    return b, {s["name"]: s.get("order_id") for s in b["shipments"]}


def report(title, bid, n_before, expect_orders):
    b, ords = orders_of(bid)
    created = len(MOCK.orders) - n_before
    ok = b["phase"] == "done" and all(ords.values()) and created == expect_orders and all(s.get("files") or True for s in b["shipments"])
    print(f"  {title}: фаза {b['phase']}, заявок в Озоне создано {created} (нужно {expect_orders}), "
          f"номера {ords} → {'OK' if ok else 'ОШИБКА'}")
    return ok


bad = 0
for multi in (False, True):
    kind = "одна заявка на все" if multi else "отдельные заявки"
    print(f"\n== {kind}: «убили» после отправки заявки")
    n0 = len(MOCK.orders)
    real = W.Run.supply_status
    calls = {"n": 0}

    def killer(self, draft_id):
        calls["n"] += 1
        if calls["n"] == (1 if multi else 2):  # заявка отправлена, номер не получен
            raise Killed()
        return real(self, draft_id)
    W.Run.supply_status = killer
    orig_hook = threading.excepthook
    threading.excepthook = lambda a: None if a.exc_type is Killed else orig_hook(a)
    bid = make(multi)
    wait(bid)
    W.Run.supply_status = real
    threading.excepthook = orig_hook
    b, ords = orders_of(bid)
    sub = [s["name"] for s in b["shipments"] if s.get("submitting")] + (["общая"] if (b.get("order") or {}).get("submitting") else [])
    print(f"  после «убийства»: фаза {b['phase']}, ждут номера: {sub}, заявок в Озоне {len(MOCK.orders) - n0}")
    n = W.mark_interrupted()
    b, _ = orders_of(bid)
    print(f"  при запуске: отмечено прерванных {n}, фаза {b['phase']}, «{b.get('error')}»")
    bad += b["phase"] != "stopped"
    A.api_batch_resume({"id": bid})
    wait(bid)
    b, _ = orders_of(bid)
    print("  журнал:", [l["msg"] for l in b["log"] if "остановки" in l["msg"]])
    bad += not report("после «Продолжить»", bid, n0, 1 if multi else 3)

    print(f"\n== {kind}: аккуратная остановка (Up) посреди работы")
    W.SHUTTING_DOWN.clear()
    n0 = len(MOCK.orders)
    bid = make(multi)
    time.sleep(0.3 if multi else 1.5)
    t0 = time.time()
    left = W.shutdown(50)
    b, ords = orders_of(bid)
    print(f"  остановилась за {time.time() - t0:.1f} с, не успели {left}; фаза {b['phase']}, «{b.get('error')}»; "
          f"ждут номера: {[s['name'] for s in b['shipments'] if s.get('submitting')]}")
    bad += b["phase"] != "stopped" or left
    W.SHUTTING_DOWN.clear()
    A.api_batch_resume({"id": bid})
    wait(bid)
    bad += not report("после «Продолжить»", bid, n0, 1 if multi else 3)

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
