"""«Повторить все»: Озон не принял два кластера → одной кнопкой оба снова, пока ждут — «ждёт очереди»."""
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
orig = MOCK.handle
BAD = {4026, 4038}
state = {"refuse": True}


def handle(path, body):
    if state["refuse"] and path == "/v2/draft/supply/create" and MOCK.drafts[body["draft_id"]]["clusters"][0]["cluster"] in BAD:
        return 400, {"code": 3, "message": "cluster is not available"}
    return orig(path, body)
MOCK.handle = handle


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def by_name(bid):
    return {s["name"]: s for s in A.ST.load_batch(PID, bid)["shipments"]}


bid = A.api_batch_create({"products": [{"sku": "100000001", "qty": 60, "box_size": 20}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4026, "name": "Краснодар"},
                                     {"cluster_id": 4038, "name": "Казань"}],
                          "matrix": {"4039": {"100000001": 20}, "4026": {"100000001": 20}, "4038": {"100000001": 20}},
                          "mode": "none", "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
wait(bid)
sh = by_name(bid)
bad = [n for n, s in sh.items() if s["status"] == "error"]
print("1) не принял Озон:", sorted(bad))
ok = sorted(bad) == ["Казань", "Краснодар"]

# программа занята — повтор ждёт очереди и это видно
real = W.is_running
W.is_running = lambda b: True
r = A.api_batch_retry_all({"id": bid})
view = A.api_batch({"id": bid})["batch"]
q = sorted(s["name"] for s in view["shipments"] if s.get("queued"))
print("2) пока занята:", r, "| ждут очереди:", q)
ok = ok and r.get("count") == 2 and q == ["Казань", "Краснодар"]
try:
    A.api_batch_retry_all({"id": bid})
    ok = False
except A.OzonError as e:
    print("   второй раз:", e)
W.REPLACE.pop(bid, None)
W.is_running = real

# программа свободна — сразу «ждёт очереди», потом создаются
state["refuse"] = False
r = A.api_batch_retry_all({"id": bid})
sh0 = by_name(bid)
print("3) запуск:", r, "| сразу после:", {n: (s["status"], bool(s.get("queued"))) for n, s in sh0.items() if n != "Москва"})
ok = ok and all(sh0[n].get("queued") or sh0[n]["status"] != "new" for n in ("Казань", "Краснодар"))
wait(bid)
sh = by_name(bid)
print("4) итог:", {n: (s["status"], s.get("order_id") is not None, bool(s.get("queued"))) for n, s in sh.items()})
ok = ok and all(s["status"] == "done" and not s.get("queued") for s in sh.values())
print("ИТОГ:", "ошибок нет" if ok else "ОШИБКА")
