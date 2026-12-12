"""«Заполнить таймслоты» у партии, созданной без таймслота (3.11.0)."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import mock_ozon         # noqa: E402
import slots as S        # noqa: E402
import worker as W       # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
S1 = "100000001"
bad = 0


def check(c, t):
    global bad
    bad += not c
    print(("  ✓ " if c else "  ✗ ОШИБКА: ") + t)


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid) and not W.filling(bid):
            return


def ship(b, name):
    return next(s for s in b["shipments"] if s["name"] == name and not s.get("cancelled"))


CITIES = [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"},
          {"cluster_id": 4040, "name": "Екатеринбург"}]
DAY = (A.date.today() + A.timedelta(days=3)).isoformat()
PREF = {"date": DAY, "time": "12:00"}

print("== 1. партия без таймслота: три заявки")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 72, "box_size": 24}], "cities": CITIES,
                          "matrix": {"4039": {S1: 24}, "4042": {S1: 24}, "4040": {S1: 24}}, "mode": "none"})["id"]
wait(bid)
b = A.ST.load_batch(PID, bid)
check(all(s.get("no_slot") and s.get("order_id") for s in b["shipments"]), f"партия {b['phase']}, все без слота")

print("== 2. окно: слоты каждой заявки; у Екатеринбурга слотов нет")
MOCK.no_slots = {4040}
r = A.api_batch_slots_options({"id": bid})
by = {o["names"]: o for o in r["orders"]}
check(len(r["orders"]) == 3 and r["total"] == 2 and r["options"], f"заявок {len(r['orders'])}, со слотами {r['total']}")
check(by["Екатеринбург"]["count"] == 0 and "нет" in by["Екатеринбург"]["why"], by["Екатеринбург"]["why"])
check(any(o["count"] == 2 for o in r["options"]), "есть слоты, общие для Москвы и Казани")

print("== 3. «Авто»: желаемый день и время; слот Москвы успели занять — берётся следующий")
want = W.plan_fill(W.FILL_CACHE[bid][1], "auto", PREF)
moscow_oid = str(ship(b, "Москва")["order_id"])
MOCK.slots_steal = {(int(moscow_oid), want[moscow_oid][0])}
A.api_batch_slots_fill({"id": bid, "mode": "auto", "pref": PREF})
check(A.api_batch({"id": bid})["batch"].get("filling") is not None or not W.filling(bid), "идёт в фоне")
wait(bid)
b = A.ST.load_batch(PID, bid)
m, k, e = ship(b, "Москва"), ship(b, "Казань"), ship(b, "Екатеринбург")
check(m.get("slot") and not m.get("no_slot") and m["slot"] != want[moscow_oid], f"Москва {m.get('slot')} (занятый {want[moscow_oid][0]})")
check(k.get("slot") == want[str(k["order_id"])], f"Казань {k.get('slot')}")
check(MOCK.orders[int(k["order_id"])]["timeslot"]["from_in_timezone"] == k["slot"][0], "в Озоне слот Казани стоит")
check(not e.get("slot") and e.get("no_slot") and "нет" in (e.get("slot_fill_error") or ""), f"Екатеринбург: {e.get('slot_fill_error')}")
check("без таймслота — 1" in b["chosen_slot_human"], b["chosen_slot_human"])
check(b["slot_fill"]["ok"] == 2 and b["slot_fill"]["failed"] == 1, b["slot_fill"]["text"])

print("== 4. «Из списка»: Екатеринбургу — выбранный слот или ближайший к нему")
MOCK.no_slots = set()
r = A.api_batch_slots_options({"id": bid})
check(len(r["orders"]) == 1, "осталась одна заявка без слота")
pick = r["options"][len(r["options"]) // 2]["slot"]
A.api_batch_slots_fill({"id": bid, "mode": "pick", "slot": pick})
wait(bid)
b = A.ST.load_batch(PID, bid)
e = ship(b, "Екатеринбург")
check(e.get("slot") == pick and not e.get("slot_fill_error"), f"Екатеринбург {e.get('slot')}")
check("без таймслота" not in b["chosen_slot_human"], b["chosen_slot_human"])
try:
    A.api_batch_slots_options({"id": bid})
    check(False, "без заявок без слота окно не открывается")
except A.OzonError as x:
    check("нет" in str(x), str(x))

print("== 5. общая заявка на все города")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 48, "box_size": 24}], "cities": CITIES[:2],
                          "matrix": {"4039": {S1: 24}, "4042": {S1: 24}}, "mode": "none", "multi": True})["id"]
wait(bid)
b = A.ST.load_batch(PID, bid)
check(b["phase"] == "done" and all(s.get("no_slot") for s in b["shipments"]), f"партия {b['phase']}")
r = A.api_batch_slots_options({"id": bid})
check(len(r["orders"]) == 1 and "Москва" in r["orders"][0]["names"] and "Казань" in r["orders"][0]["names"], r["orders"][0]["names"])
A.api_batch_slots_fill({"id": bid, "mode": "auto", "pref": PREF})
wait(bid)
b = A.ST.load_batch(PID, bid)
check(all(s.get("slot") == b["order"].get("slot") and s.get("slot") for s in b["shipments"]), f"обоим городам {b['order'].get('slot')}")

print("== 6. отменённая заявка: Озон не даёт менять — причина в строке")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 24, "box_size": 24}], "cities": CITIES[:1],
                          "matrix": {"4039": {S1: 24}}, "mode": "none"})["id"]
wait(bid)
b = A.ST.load_batch(PID, bid)
MOCK.orders[int(b["shipments"][0]["order_id"])]["state"] = "CANCELLED"
A.api_batch_slots_fill({"id": bid, "mode": "auto", "pref": PREF})
wait(bid)
b = A.ST.load_batch(PID, bid)
check("статус" in (b["shipments"][0].get("slot_fill_error") or ""), b["shipments"][0].get("slot_fill_error"))

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
