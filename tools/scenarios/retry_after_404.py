"""Озон отвечает 404 на создание заявки (как у Краснодара) → повтор не должен «зависать» на проверке."""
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
state = {"refuse": True}


def handle(path, body):
    if state["refuse"] and path == "/v2/draft/supply/create" and MOCK.drafts[body["draft_id"]]["clusters"][0]["cluster"] == 4026:
        return 404, {"code": 5, "message": f'Status(StatusCode="NotFound", Detail="Draft {body["draft_id"]} can\'t find available warehouse scoring result in cluster variant x")'}
    if path == "/v2/draft/supply/create/status" and body["draft_id"] not in [d for d, x in MOCK.drafts.items() if x.get("order")]:
        return 404, {"code": 5, "message": f'Status(StatusCode="NotFound", Detail="Draft {body["draft_id"]} there is no active order creation process")'}
    return orig(path, body)
MOCK.handle = handle


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def ship(bid):
    b = A.ST.load_batch(PID, bid)
    return b, next(s for s in b["shipments"] if s["name"] == "Краснодар")


bid = A.api_batch_create({"products": [{"sku": "100000001", "qty": 40, "box_size": 20}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4026, "name": "Краснодар"}],
                          "matrix": {"4039": {"100000001": 20}, "4026": {"100000001": 20}}, "mode": "none",
                          "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
wait(bid)
b, s = ship(bid)
print("1) отказ:", s["status"], "| отметка «отправляется»:", bool(s.get("submitting")), "|", s["error"][:90])
A.api_batch_retry({"id": bid, "key": "4026"})
wait(bid)
b, s = ship(bid)
print("2) повтор (снова отказ):", s["status"], "| отметка:", bool(s.get("submitting")), "|", (s["error"] or "")[:90])
bad = bool(s.get("submitting")) or "уже отправлялась" in (b.get("error") or "")
# старая партия с «зависшей» отметкой (как сейчас у Краснодара)
s["submitting"] = {"draft_id": s.get("draft_id") or 1, "slot": None, "at": time.time()}
A.ST.save_batch(PID, b)
state["refuse"] = False
A.api_batch_retry({"id": bid, "key": "4026"})
wait(bid)
b, s = ship(bid)
print("3) зависшая отметка + повтор, Озон принял:", s["status"], "| заявка", s.get("order_id"), "| ошибка партии:", b.get("error"))
print("   журнал:", [l["msg"] for l in b["log"] if l["city"] == "Краснодар"][-3:])
bad = bad or s["status"] != "done"
print("ИТОГ:", "ошибок нет" if not bad else "ОШИБКА")
