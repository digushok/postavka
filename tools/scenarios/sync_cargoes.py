"""«Сверить с Озоном»: грузоместа изменили в кабинете Озона — партия принимает их состав и заново
запрашивает этикетки изменённых грузомест."""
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


def ship(name):
    return next(s for s in A.ST.load_batch(PID, bid)["shipments"] if s["name"] == name)


print("== 1. партия создана, всё готово")
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 120, "box_size": 24}, {"sku": S2, "qty": 30, "box_size": 10}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                          "matrix": {"4039": {S1: 72, S2: 30}, "4042": {S1: 48}}, "mode": "none",
                          "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
wait(bid)
m, k = ship("Москва"), ship("Казань")
check(m["status"] == "done" and k["status"] == "done", f"Москва {m['status']}, Казань {k['status']}")

print("== 2. сверка без изменений — партия не трогается")
r = A.api_batch_sync({"id": bid}); print("   ", r["text"])
check(r["changed"] == 0 and not r.get("started"), f"ответ {r}")
check(ship("Москва")["boxes"] == m["boxes"], "коробки Москвы прежние")

print("== 3. в кабинете: у Москвы одно грузоместо S1 24 → 20, одно S2 удалено, добавлено S1 × 5")
sup = MOCK.supplies[int(m["supply_id"])]
c24 = next(c for c in sup["cargoes"].values() if c["value"]["items"][0]["quantity"] == 24)
c24["value"]["items"][0]["quantity"] = 20
del sup["cargoes"][next(cid for cid, c in sup["cargoes"].items() if c["value"]["items"][0]["offer_id"].endswith(S2[-4:]))]
new_cid = 59000001
sup["cargoes"][new_cid] = {"key": "x", "value": {"type": "BOX", "items": [{"offer_id": "ART-" + S1[-4:], "quantity": 5}]}}
r = A.api_batch_sync({"id": bid}); print("   ", r["text"])
check(r["changed"] == 1 and r.get("started"), f"ответ {r}")
wait(bid)
m2 = ship("Москва")
q1 = sorted(b["qty"] for b in m2["boxes"] if b["sku"] == S1)
q2 = sorted(b["qty"] for b in m2["boxes"] if b["sku"] == S2)
check(q1 == [5, 20, 24, 24] and q2 == [10, 10], f"коробки: S1 {q1}, S2 {q2}")
check(m2["items"] == {S1: 73, S2: 20}, f"состав: {m2['items']}")
check(new_cid in m2["cargo_ids"].values() and len(m2["cargo_ids"]) == 6, f"номера грузомест: {len(m2['cargo_ids'])}")
check(m2["status"] == "done" and all(m2["labels"].get(g) for g in (f"{S1}x5", f"{S1}x20", f"{S1}x24", f"{S2}x10")),
      f"Москва {m2['status']}, этикетки: {sorted(m2.get('labels') or {})}")
check(any("кабинете Озона" in w for w in m2.get("warn", [])), "предупреждение о перепечатке")
check(ship("Казань")["boxes"] == k["boxes"], "Казань не тронута")
b = A.ST.load_batch(PID, bid)
check(any("изменён в Озоне" in l["msg"] for l in b["log"]), "запись в журнале")

print("== 4. повторная сверка — изменений больше нет")
r = A.api_batch_sync({"id": bid}); print("   ", r["text"])
check(r["changed"] == 0, f"ответ {r}")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
