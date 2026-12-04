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


def check(c, t):
    global bad
    bad += not c
    print(("  ✓ " if c else "  ✗ ОШИБКА: ") + t)


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def oz(s):
    sup = MOCK.supplies[int(s["supply_id"])]
    return ({str(i["sku"]): i["quantity"] for i in sup["items"]},
            sorted(c["value"]["items"][0]["quantity"] for c in sup["cargoes"].values()))


print("== 1. партия со своими коробками: геймпады 10×24+14+10")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 304, "box_size": 24}, {"sku": S2, "qty": 30, "box_size": 10}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                          "matrix": {"4039": {S1: 264, S2: 30}, "4042": {S1: 40}},
                          "layouts": {"4039": {S1: [[10, 24], [1, 14], [1, 10]]}}, "mode": "none",
                          "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
wait(bid)
b = A.ST.load_batch(PID, bid)
m = next(s for s in b["shipments"] if s["name"] == "Москва")
k = next(s for s in b["shipments"] if s["name"] == "Казань")
items, cargo = oz(m)
check(m["status"] == "done" and sorted(x["qty"] for x in m["boxes"] if x["sku"] == S1) == [10, 14] + [24] * 10,
      f"Москва {m['status']}: коробки S1 {sorted(x['qty'] for x in m['boxes'] if x['sku'] == S1)}")
check(sorted(x["qty"] for x in k["boxes"]) == [16, 24], f"Казань по «В коробке»: {sorted(x['qty'] for x in k['boxes'])}")
check(cargo == sorted([24] * 10 + [14, 10, 10, 10, 10]), f"грузоместа в Озоне: {cargo}")
check(all(m["labels"].get(g) for g in (f"{S1}x24", f"{S1}x14", f"{S1}x10")), f"этикетки: {sorted(m['labels'])}")
path, _ = A.cargo_file(bid, S1)
from pypdf import PdfReader  # noqa: E402
stamps = sorted(t.strip().split()[-2] for t in (pg.extract_text() for pg in PdfReader(path).pages) if t.strip().endswith("шт"))
check(sorted(map(int, stamps)) == sorted([10, 14] + [24] * 10 + [16, 24]), f"«Грузоместа по товарам» S1: {len(stamps)} этикеток с «N шт»")

cseq = [q for pth, q in L.cargo_plan(b, A.ST.batch_dir(PID, bid), S1)[0] for _ in PdfReader(pth).pages]
bseq = [r[1] for r in L.barcode_box_plan(b, S1)]
check(cseq == bseq, f"пачки штрихкодов по коробкам в порядке грузомест: {bseq}")

print("== 2. заявка создана → «Коробки»: та же сумма, другая раскладка (Москва S1 → 11×24)")
n_orders = len(MOCK.orders)
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[11, 24]], S2: [[3, 10]]}})
wait(bid)
b = A.ST.load_batch(PID, bid)
m = next(s for s in b["shipments"] if s["name"] == "Москва")
items, cargo = oz(m)
check(m["status"] == "done" and cargo == sorted([24] * 11 + [10] * 3) and items == {S1: 264, S2: 30},
      f"Москва {m['status']}: в Озоне {cargo}, состав {items}")
check(len(MOCK.orders) == n_orders and any("перепечатайте" in w for w in m.get("warn", [])), "заявка та же, есть предупреждение о перепечатке")

print("== 3. «Коробки» с другим количеством (S1 264 → 250: 10×24+10) — меняется состав заявки")
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[10, 24], [1, 10]], S2: [[3, 10]]}})
wait(bid)
b = A.ST.load_batch(PID, bid)
m = next(s for s in b["shipments"] if s["name"] == "Москва")
items, cargo = oz(m)
check(m["status"] == "done" and items == {S1: 250, S2: 30} and cargo == sorted([24] * 10 + [10] * 4),
      f"Москва {m['status']}: состав {items}, грузоместа {cargo}")
check(dict(L.barcode_plan(b, S1)).get("Москва") == 250, f"штрихкоды S1: {L.barcode_plan(b, S1)}")

print("== 4. Озон не даёт изменить состав → коробки не меняются, ошибка")
os.environ["MOCK_NO_CONTENT_UPDATE"] = "1"
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[11, 24]], S2: [[3, 10]]}})
wait(bid)
os.environ["MOCK_NO_CONTENT_UPDATE"] = ""
b = A.ST.load_batch(PID, bid)
m = next(s for s in b["shipments"] if s["name"] == "Москва")
items, cargo = oz(m)
check(items == {S1: 250, S2: 30} and m["items"] == {S1: 250, S2: 30} and m["status"] == "done",
      f"остались прежние: {m['items']}; журнал: {[l['msg'] for l in b['log'] if 'не изменены' in l['msg']][-1:]}")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
