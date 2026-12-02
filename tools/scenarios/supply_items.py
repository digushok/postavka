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


def make():
    return A.api_batch_create({"products": [{"sku": S1, "qty": 50, "box_size": 25}, {"sku": S2, "qty": 20, "box_size": 10}],
                               "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
                               "matrix": {"4039": {S1: 25, S2: 10}, "4042": {S1: 25, S2: 10}}, "mode": "none",
                               "slot_pref": {"date": "2026-12-05", "time": "10:00"}})["id"]


def ships(bid):
    b = A.ST.load_batch(PID, bid)
    return b, {s["name"]: s for s in b["shipments"]}


print("== 1. как у вас: в заявке Озона у товара другой артикул (раньше — SUPPLY_ITEM_NOT_FOUND)")
MOCK.offers = {S1: "ДЖ_хаки зеленый"}
real = W.Run.sync_supply_items
W.Run.sync_supply_items = lambda self, s: None          # старое поведение 1.17.0
bid = make()
wait(bid)
b, sh = ships(bid)
print("  старая версия:", {n: (s["status"], (s.get("error") or "")[:70]) for n, s in sh.items()})
W.Run.sync_supply_items = real
A.api_batch_resume({"id": bid})                          # обновили программу → «Продолжить»
wait(bid)
b, sh = ships(bid)
check(all(s["status"] == "done" for s in sh.values()) and b["phase"] == "done",
      f"после «Продолжить»: {[(n, s['status']) for n, s in sh.items()]}, партия {b['phase']}")
check(sh["Москва"]["offers"][S1] == "ДЖ_хаки зеленый", f"артикул из заявки: {sh['Москва']['offers']}")
print("  журнал:", [l["msg"] for l in b["log"] if "артикул" in l["msg"]][:1])

print("== 2. Озон не включил товар в заявку")
MOCK.offers = {}
os.environ["MOCK_DROP_SKU"] = S2
bid = make()
wait(bid)
os.environ["MOCK_DROP_SKU"] = ""
b, sh = ships(bid)
m = sh["Москва"]
check(m["status"] == "done" and set(m["items"]) == {S1} and all(x["sku"] == S1 for x in m["boxes"]),
      f"Москва {m['status']}, в поставке {m['items']}")
check(any("не включил" in w for w in m.get("warn", [])), f"предупреждение: {[w for w in m.get('warn', []) if 'не включил' in w][:1]}")
check(L.barcode_plan(b, S2) == [], f"штрихкоды S2 (нигде не едет): {L.barcode_plan(b, S2)}")

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
