"""Правка созданной поставки (добавить/убрать товар), «+ Новая поставка» в партии (3.3.0)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import mock_ozon         # noqa: E402
import worker as W       # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
S1, S2, S3 = "100000001", "100000002", "100000003"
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


def ship(bid, name):
    b = A.ST.load_batch(PID, bid)
    return b, next(s for s in b["shipments"] if s["name"] == name and not s.get("cancelled"))


print("== 1. партия: Москва и Казань")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 72, "box_size": 24}, {"sku": S2, "qty": 20, "box_size": 10}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                          "matrix": {"4039": {S1: 48, S2: 20}, "4042": {S1: 24}}, "mode": "auto",
                          "slot_pref": {"date": (A.date.today() + A.timedelta(days=3)).isoformat(), "time": "10:00"}})["id"]
wait(bid)
b, m = ship(bid, "Москва")
check(b["phase"] == "done" and m["status"] == "done", f"партия {b['phase']}, Москва {m['status']}")

print("== 2. «Изменить»: в Москву добавить новый товар S3 (2×12), убрать S2")
n_orders = len(MOCK.orders)
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[2, 24]], S3: [[2, 12]]}})
wait(bid)
b, m = ship(bid, "Москва")
items, cargo = oz(m)
check(m["status"] == "done" and items == {S1: 48, S3: 24} and cargo == [12, 12, 24, 24],
      f"Москва {m['status']}: в Озоне {items}, грузоместа {cargo}")
check(len(MOCK.orders) == n_orders, "заявка та же")
p3 = next((p for p in b["products"] if p["sku"] == S3), None)
p2 = next(p for p in b["products"] if p["sku"] == S2)
check(p3 is not None and p3.get("offer_id") and p3["qty"] == 24 and p2["qty"] == 0,
      f"товар S3 в партии: {p3}; S2 итог {p2['qty']}")
check(any(g["sku"] == S3 for g in b["groups"]) and m["labels"].get(f"{S3}x12"), f"этикетки S3: {sorted(m['labels'])}")
check(any("+" in l["msg"] and "Коробки изменены" in l["msg"] for l in b["log"]), "в журнале видно, что добавлено/убрано")

print("== 4. «+ Новая поставка»: Екатеринбург, S1 1×24 + S2 2×10")
n_orders = len(MOCK.orders)
A.api_batch_new_supply({"id": bid, "cluster_id": "4040", "cluster_name": "Екатеринбург", "name": "Екатеринбург",
                        "layout": {S1: [[1, 24]], S2: [[2, 10]]}})
wait(bid)
b, e = ship(bid, "Екатеринбург")
items, cargo = oz(e)
check(e["status"] == "done" and e.get("added") and items == {S1: 24, S2: 20} and cargo == [10, 10, 24],
      f"Екатеринбург {e['status']}: в Озоне {items}, грузоместа {cargo}")
check(len(MOCK.orders) == n_orders + 1 and e.get("slot"), f"своя заявка, слот {e.get('slot')}")
check(b["phase"] == "done" and any(c["name"] == "Екатеринбург" for g in b["groups"] for c in g["cities"]),
      f"партия {b['phase']}, Екатеринбург в этикетках")
p1 = next(p for p in b["products"] if p["sku"] == S1)
check(p1["qty"] == 48 + 24 + 24, f"итог S1 по партии: {p1['qty']}")

print("== 5. новая поставка без таймслота во второй раз в тот же кластер")
A.api_batch_new_supply({"id": bid, "cluster_id": "4040", "cluster_name": "Екатеринбург", "name": "Екатеринбург 2",
                        "layout": {S1: [[1, 24]]}, "noslot": True})
wait(bid)
b, e2 = ship(bid, "Екатеринбург 2")
check(e2["status"] == "done" and e2.get("no_slot") and W.skey(e2) == "4040#2", f"{e2['status']}, ключ {W.skey(e2)}, без слота {e2.get('no_slot')}")

print("== 6. ошибки ввода")
for body, want in [({"cluster_id": "", "layout": {S1: [[1, 1]]}}, "кластер"), ({"cluster_id": "4050", "layout": {}}, "товар"),
                   ({"cluster_id": "4050", "layout": {S1: [[300, 24]]}}, "5000")]:
    try:
        A.api_batch_new_supply(dict(body, id=bid))
        check(False, f"ожидалась ошибка «{want}»")
    except A.OzonError as ex:
        check(want in str(ex), str(ex))

print("== 7. общая заявка на все города: новая поставка — отдельной заявкой")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 48, "box_size": 24}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                          "matrix": {"4039": {S1: 24}, "4042": {S1: 24}}, "mode": "auto", "multi": True,
                          "slot_pref": {"date": (A.date.today() + A.timedelta(days=3)).isoformat(), "time": "10:00"}})["id"]
wait(bid)
b, m = ship(bid, "Москва")
check(b["phase"] == "done", f"общая заявка: {b['phase']}")
A.api_batch_new_supply({"id": bid, "cluster_id": "4040", "cluster_name": "Екатеринбург", "name": "Екатеринбург",
                        "layout": {S1: [[1, 24]]}})
wait(bid)
b, e = ship(bid, "Екатеринбург")
check(e["status"] == "done" and str(e["order_id"]) != str(b["order"]["order_id"]), f"Екатеринбург {e['status']}, своя заявка")

print("== 8. без таймслота: через 10 минут программа подтягивает таймслот, выбранный в кабинете")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 48, "box_size": 24}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                          "matrix": {"4039": {S1: 24}, "4042": {S1: 24}}, "mode": "none"})["id"]
wait(bid)
b, m = ship(bid, "Москва")
check(m.get("no_slot") and not m.get("slot") and m.get("slot_checked_at"), f"Москва без слота: {m['status']}")
check(W.pull_slots(PID, bid) == 0, "сразу после создания Озон не спрашиваем")
check(W.pull_slots(PID, bid, now=time.time() + 601) == 0, "через 10 минут: в кабинете слот ещё не выбран")
cab = ["2026-12-20T10:00:00", "2026-12-20T11:00:00"]
MOCK.orders[int(m["order_id"])]["timeslot"] = {"from_in_timezone": cab[0], "to_in_timezone": cab[1]}
check(W.pull_slots(PID, bid, now=time.time() + 700) == 0, "проверка была меньше 10 минут назад — ждём")
check(W.pull_slots(PID, bid, now=time.time() + 1300) == 1, "ещё через 10 минут — подтянут")
b, m = ship(bid, "Москва")
b, k = ship(bid, "Казань")
check(m["slot"] == cab and not m.get("no_slot") and k.get("no_slot"), f"Москва {m['slot']}, Казань всё ещё без слота")
check("20.12" in b["chosen_slot_human"] and "без таймслота — 1" in b["chosen_slot_human"], b["chosen_slot_human"])
MOCK.orders[int(k["order_id"])]["state"] = "CANCELLED"
W.pull_slots(PID, bid, force=True)
b, k = ship(bid, "Казань")
check(k.get("slot_watch_off"), "отменённую заявку больше не проверяем")
check(W.slot_watch_tick(now=time.time() + 5000) == 0, "общий проход по магазинам работает")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
