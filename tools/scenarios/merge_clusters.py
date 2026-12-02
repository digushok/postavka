"""Краснодар не создался → его товары в Ростов (демо-Озон)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import labels as L       # noqa: E402
import mock_ozon         # noqa: E402
import worker as W       # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
S1, S2 = "100000001", "100000002"
bad = 0


def check(cond, text):
    global bad
    bad += not cond
    print(("  ✓ " if cond else "  ✗ ОШИБКА: ") + text)


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def make(multi=False):
    os.environ["MOCK_REFUSE"] = "4026"
    bid = A.api_batch_create({
        "products": [{"sku": S1, "qty": 15, "box_size": 10}, {"sku": S2, "qty": 15, "box_size": 10}],
        "cities": [{"cluster_id": 4007, "name": "Ростов"}, {"cluster_id": 4026, "name": "Краснодар"}],
        "matrix": {"4007": {S1: 10, S2: 10}, "4026": {S1: 5, S2: 5}}, "mode": "auto",
        "slot_pref": {"date": "2026-11-28", "time": "10:00"}, "multi": multi})["id"]
    wait(bid)
    os.environ["MOCK_REFUSE"] = ""
    return bid


def get(bid, name):
    b = A.ST.load_batch(PID, bid)
    return b, next(s for s in b["shipments"] if s["name"] == name and s.get("status") != "merged") \
        if name != "Краснодар" else next(s for s in b["shipments"] if s["name"] == name)


def summary(bid):
    b, ro = get(bid, "Ростов")
    _, kr = get(bid, "Краснодар")
    sup = MOCK.supplies.get(int(ro.get("supply_id") or 0), {})
    oz = {str(i["sku"]): i["quantity"] for i in sup.get("items", [])}
    return b, ro, kr, oz, len(sup.get("cargoes", {}))


for mode, title in (("keep", "грузоместа как есть"), ("sum", "сложить одинаковые")):
    print(f"\n== отдельные заявки, «{title}»")
    bid = make()
    b, ro = get(bid, "Ростов")
    _, kr = get(bid, "Краснодар")
    print(f"  до: Ростов {ro['status']} коробки {[x['qty'] for x in ro['boxes']]}, Краснодар {kr['status']}")
    old_ids = dict(ro["cargo_ids"])
    n_orders = len(MOCK.orders)
    A.api_batch_merge({"id": bid, "key": W.skey(kr), "to": W.skey(ro), "mode": mode})
    wait(bid)
    b, ro, kr, oz, ncargo = summary(bid)
    boxes = sorted((x["sku"][-1], x["qty"]) for x in ro["boxes"])
    want = [("1", 5), ("1", 10), ("2", 5), ("2", 10)] if mode == "keep" else [("1", 15), ("2", 15)]
    check(ro["status"] == "done" and b["phase"] == "done", f"Ростов {ro['status']}, партия {b['phase']}")
    check(boxes == want, f"коробки Ростова {boxes}")
    check(oz == {S1: 15, S2: 15}, f"состав заявки в Озоне {oz}")
    check(ncargo == len(want), f"грузомест в Озоне {ncargo}")
    kept = [k for k in old_ids if ro["cargo_ids"].get(k) == old_ids[k]]
    check(len(kept) == (2 if mode == "keep" else 0), f"прежние грузоместа сохранены: {len(kept)}")
    check(kr["status"] == "merged" and kr.get("cancelled"), f"Краснодар: {kr['status']}")
    check(L.barcode_plan(b, S1) == [("Ростов", 15)], f"штрихкоды S1: {L.barcode_plan(b, S1)}")
    paths, miss = L.cargo_plan(b, A.ST.batch_dir(PID, bid), S1)
    check(len(paths) == (2 if mode == "keep" else 1) and not miss, f"«Грузоместа» S1: файлов {len(paths)}, без этикеток {miss}")
    check(len(MOCK.orders) == n_orders, "новых заявок не создано")
    print("  примечания Ростова:", ro.get("warn"))

print("\n== Озон не даёт изменить состав → заявка Ростова пересоздаётся")
bid = make()
b, ro = get(bid, "Ростов")
_, kr = get(bid, "Краснодар")
old = ro["order_id"]
os.environ["MOCK_NO_CONTENT_UPDATE"] = "1"
A.api_batch_merge({"id": bid, "key": W.skey(kr), "to": W.skey(ro), "mode": "keep"})
wait(bid)
os.environ["MOCK_NO_CONTENT_UPDATE"] = ""
b, ro, kr, oz, ncargo = summary(bid)
check(MOCK.orders[old]["state"] == "CANCELLED", f"прежняя заявка {old}: {MOCK.orders[old]['state']}")
check(ro["status"] == "done" and ro["order_id"] != old and oz == {S1: 15, S2: 15} and ncargo == 4,
      f"новая заявка {ro['order_id']}: {ro['status']}, состав {oz}, грузомест {ncargo}")
check(any("пересоздана" in w for w in ro.get("warn", [])), "предупреждение о перепечатке есть")

print("\n== одна заявка на все: состав меняется; если нельзя — общую заявку не отменяем")
bid = make(multi=True)
b, ro = get(bid, "Ростов")
_, kr = get(bid, "Краснодар")
print(f"  до: Ростов {ro['status']}, Краснодар {kr['status']} ({(kr.get('error') or '')[:60]})")
os.environ["MOCK_NO_CONTENT_UPDATE"] = "1"
A.api_batch_merge({"id": bid, "key": W.skey(kr), "to": W.skey(ro), "mode": "sum"})
wait(bid)
os.environ["MOCK_NO_CONTENT_UPDATE"] = ""
b, ro, kr, oz, _ = summary(bid)
check(MOCK.orders[ro["order_id"]]["state"] != "CANCELLED" and kr["status"] == "error",
      f"общая заявка цела ({MOCK.orders[ro['order_id']]['state']}), Краснодар {kr['status']}: {(kr.get('error') or '')[:70]}")
A.api_batch_merge({"id": bid, "key": W.skey(kr), "to": W.skey(ro), "mode": "sum"})
wait(bid)
b, ro, kr, oz, ncargo = summary(bid)
check(ro["status"] == "done" and oz == {S1: 15, S2: 15} and ncargo == 2 and kr["status"] == "merged",
      f"с изменением состава: Ростов {ro['status']}, {oz}, грузомест {ncargo}, Краснодар {kr['status']}")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
