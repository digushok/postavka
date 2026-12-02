"""Добавление в партию поставок, созданных «вручную в кабинете» (демо-Озон)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import labels as L       # noqa: E402
import mock_ozon         # noqa: E402
import worker as W       # noqa: E402
from pypdf import PdfReader  # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
S1, S2, S3 = "100000001", "100000002", "100000003"
bad = 0


def wait(bid, t=300):
    for _ in range(t * 10):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def make(multi=False):
    body = {"products": [{"sku": S1, "qty": 60, "box_size": 20}, {"sku": S2, "qty": 20, "box_size": 10}],
            "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
            "matrix": {"4039": {S1: 40, S2: 10}, "4042": {S1: 20, S2: 10}}, "mode": "auto",
            "slot_pref": {"date": "2026-11-28", "time": "10:00"}, "multi": multi}
    return A.api_batch_create(body)["id"]


def check(cond, text):
    global bad
    bad += not cond
    print(("  ✓ " if cond else "  ✗ ОШИБКА: ") + text)


def ozon_cargo_count(sid):
    return len(MOCK.supplies[int(sid)]["cargoes"])


print("== 1. готовая партия + поставка с грузоместами из кабинета (номер с пробелами), новый товар")
bid = make()
wait(bid)
num = MOCK.make_manual_order(4074, {S1: 40, S3: 15}, box=20)      # Пермь: 20+20 и 15
spaced = num[:5] + " " + num[5:]
sid_cnt_before = None
r = A.api_batch_add_supply({"id": bid, "numbers": spaced})
check(r["added"] == ["Пермь"], f"добавлена: {r['added']} (номер «{spaced}»)")
wait(bid)
b = A.ST.load_batch(PID, bid)
s = next(x for x in b["shipments"] if x.get("imported"))
check(b["phase"] == "done" and s["status"] == "done", f"фаза партии {b['phase']}, поставка {s['status']}")
check(len(s["boxes"]) == 3 and ozon_cargo_count(s["supply_id"]) == 3, f"грузомест {len(s['boxes'])}, в Озоне {ozon_cargo_count(s['supply_id'])} — свои не пересоздавались")
check(all(s["labels"].get(g) for g in {f"{x['sku']}x{x['qty']}" for x in s["boxes"]}), f"этикетки: {sorted(s['labels'])}")
p3 = next((p for p in b["products"] if p["sku"] == S3), None)
check(p3 and p3["qty"] == 15, f"новый товар S3 в партии: {p3 and p3['qty']} шт")
check(dict(L.barcode_plan(b, S1)).get("Пермь") == 40, f"штрихкоды S1: {L.barcode_plan(b, S1)}")
paths, _ = L.cargo_plan(b, A.ST.batch_dir(PID, bid), S1)
check(len(paths) == 3, f"«Грузоместа» S1: файлов {len(paths)} (Казань, Москва, Пермь)")
path, _ = A.cargo_file(bid, S3)
txt = [pg.extract_text() for pg in PdfReader(path).pages]
check(len(txt) == 2 and "15 шт" in txt[0], f"«Грузоместа» S3: {len(txt)} стр., «15 шт» на этикетке")

print("== 2. поставка без грузомест (по ID заявки) — программа создаёт сама по «В коробке, шт»")
num2 = MOCK.make_manual_order(4073, {S2: 30})
n_orders = len(MOCK.orders)
oid2 = next(o for o, x in MOCK.orders.items() if x["order_number"] == num2)
r = A.api_batch_add_supply({"id": bid, "numbers": str(oid2)})
wait(bid)
b = A.ST.load_batch(PID, bid)
s = next(x for x in b["shipments"] if x.get("supply_id") == MOCK.orders[oid2]["supplies"][0])
check(s["status"] == "done" and [x["qty"] for x in s["boxes"]] == [10, 10, 10], f"Уфа: {s['status']}, коробки {[x['qty'] for x in s['boxes']]}")
check(len(MOCK.orders) == n_orders, "новых заявок в Озоне не создано")

print("== 3. повтор того же номера")
try:
    A.api_batch_add_supply({"id": bid, "numbers": num})
    check(False, "повтор принят")
except A.OzonError as e:
    check("уже есть" in str(e), f"отказ: {e}")

print("== 4. неизвестный номер и смешанная коробка")
try:
    A.api_batch_add_supply({"id": bid, "numbers": "9999999999999"})
    check(False, "неизвестный номер принят")
except A.OzonError as e:
    check("не найдена" in str(e), f"отказ: {e}")
num4 = MOCK.make_manual_order(4044, {S1: 10, S2: 10}, box=10)
sid4 = MOCK.orders[max(MOCK.orders)]["supplies"][0]
c1, c2 = list(MOCK.supplies[sid4]["cargoes"])
MOCK.supplies[sid4]["cargoes"][c1]["value"]["items"].append({"offer_id": "ART-0002", "quantity": 1})
MOCK.m_v1_supply_order_bundle.__func__  # noqa
orig = MOCK.m_v1_supply_order_bundle


def mixed(body):
    r = orig(body)
    if any(str(x).endswith(str(c1)) for x in body.get("bundle_ids") or []):
        r["items"].append({"sku": int(S2), "offer_id": "ART-0002", "quantity": 1})
    return r
MOCK.m_v1_supply_order_bundle = mixed
try:
    A.api_batch_add_supply({"id": bid, "numbers": num4})
    check(False, "смешанная коробка принята")
except A.OzonError as e:
    check("монокоробами" in str(e), f"отказ: {e}")
MOCK.m_v1_supply_order_bundle = orig

print("== 5. добавление, пока партия создаётся")
bid2 = make()
time.sleep(0.5)
num5 = MOCK.make_manual_order(4074, {S1: 20}, box=20)
r = A.api_batch_add_supply({"id": bid2, "numbers": num5})
running = W.is_running(bid2)
wait(bid2)
b = A.ST.load_batch(PID, bid2)
check(b["phase"] == "done" and len(b["shipments"]) == 3 and all(x["status"] == "done" for x in b["shipments"]),
      f"во время работы: {running}; итог {b['phase']}, {[(x['name'], x['status']) for x in b['shipments']]}")

print("== 6. партия «одной заявкой на все» + добавленная поставка")
bid3 = make(multi=True)
wait(bid3)
num6 = MOCK.make_manual_order(4074, {S2: 10}, box=10)
A.api_batch_add_supply({"id": bid3, "numbers": num6})
wait(bid3)
b = A.ST.load_batch(PID, bid3)
check(b["phase"] == "done" and all(x["status"] == "done" for x in b["shipments"]) and len({x["order_id"] for x in b["shipments"]}) == 2,
      f"итог {b['phase']}, заявок {len({x['order_id'] for x in b['shipments']})}: {[(x['name'], x['status']) for x in b['shipments']]}")

print("== 7. отмена добавленной поставки")
s = next(x for x in b["shipments"] if x.get("imported"))
A.api_batch_cancel({"id": bid3, "cluster_ids": [W.skey(s)]})
wait(bid3)
b = A.ST.load_batch(PID, bid3)
st = {x["name"]: x.get("cancelled", False) for x in b["shipments"]}
check(st == {"Москва, МО и Дальние регионы": False, "Казань": False, "Пермь": True} or (st.get("Пермь") and not st.get("Казань")),
      f"отменена только добавленная: {st}; в Озоне {MOCK.orders[s['order_id']]['state']}")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
