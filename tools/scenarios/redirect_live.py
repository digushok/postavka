"""Заменить кластер прямо во время создания (4.6.0): пока черновик создаётся и пока город ждёт таймслотов."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import mock_ozon         # noqa: E402
import worker as W       # noqa: E402

W.WAIT_NO_SLOTS = 120    # без замены Краснодар ждал бы слотов 2 минуты
A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
MOCK = mock_ozon.get(PID)
orig = MOCK.handle
NO_SLOTS, MID = 4026, 4042           # Краснодар — без таймслотов, Казань — замена, пока создаётся черновик
st = {"bid": None, "mid": None}


def cl_of(draft_id):
    return [c["cluster"] for c in MOCK.drafts[draft_id]["clusters"]]


def handle(path, body):
    if path == "/v2/draft/timeslot/info" and cl_of(body["draft_id"]) == [NO_SLOTS]:
        code, r = orig(path, body)
        r["result"]["drop_off_warehouse_timeslots"]["days"] = []
        return code, r
    if path == "/v2/draft/create/info" and cl_of(body["draft_id"]) == [MID] and st["mid"] is None:
        try:                                  # пользователь нажал «Заменить кластер», пока черновик создаётся
            st["mid"] = A.api_batch_replace({"id": st["bid"], "key": str(MID), "cluster_id": 4040,
                                             "cluster_name": "Екатеринбург"})
        except Exception as e:
            st["mid"] = {"error": str(e)}
    return orig(path, body)
MOCK.handle = handle

ok = True


def check(name, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(("✓ " if cond else "✗ ОШИБКА ") + name + (f" — {extra}" if extra else ""))


def by_name(bid):
    return {s["name"]: s for s in A.ST.load_batch(PID, bid)["shipments"]}


bid = A.api_batch_create({"products": [{"sku": "100000001", "qty": 60, "box_size": 20}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": NO_SLOTS, "name": "Краснодар"},
                                     {"cluster_id": MID, "name": "Казань"}],
                          "matrix": {"4039": {"100000001": 20}, str(NO_SLOTS): {"100000001": 20}, str(MID): {"100000001": 20}},
                          "mode": "auto", "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
st["bid"] = bid

# ждём, пока Краснодар встанет ждать таймслотов, а Казань заменят посреди черновика
t0 = time.time()
while time.time() - t0 < 60:
    time.sleep(0.2)
    k = by_name(bid).get("Краснодар")
    if k and k["status"] == "draft_ok" and k.get("error") and st["mid"] is not None:
        break
k = by_name(bid)["Краснодар"]
check("Краснодар ждёт таймслотов", k["status"] == "draft_ok" and k.get("error"), k.get("error"))
check("Казань заменена, пока создавался черновик", st["mid"] == {"queued": True}, st["mid"])

t1 = time.time()
r = A.api_batch_replace({"id": bid, "key": str(NO_SLOTS), "cluster_id": 4071, "cluster_name": "Тверь"})
check("замена Краснодара принята во время работы", r == {"queued": True}, r)
while W.is_running(bid) and time.time() - t1 < 100:
    time.sleep(0.2)
took = time.time() - t1
sh = by_name(bid)
print("   итог:", {n: (s["status"], s.get("cluster_id"), s.get("replaced_from")) for n, s in sh.items()})
check("Краснодар → Тверь, не дожидаясь слотов", "Тверь" in sh and sh["Тверь"]["status"] == "done"
      and sh["Тверь"].get("replaced_from") == "Краснодар" and took < 60, f"{took:.0f} с")
check("Казань → Екатеринбург", "Екатеринбург" in sh and sh["Екатеринбург"]["status"] == "done"
      and sh["Екатеринбург"].get("replaced_from") == "Казань")
check("Москва создана как обычно", sh.get("Москва", {}).get("status") == "done")
clusters = sorted(s["cluster"] for s in MOCK.supplies.values())
check("в Озоне заявки только в Москву, Тверь и Екатеринбург", clusters == [4039, 4040, 4071], clusters)

# заявка уже отправляется — заменить нельзя
fake = {"shipments": [{"key": "1", "cluster_id": 1, "name": "А", "status": "supply"},
                      {"key": "2", "cluster_id": 2, "name": "Б", "status": "draft"}]}
try:
    W.check_redirectable(fake, "1")
    check("отправляемую заявку заменить нельзя", False)
except A.OzonError as e:
    check("отправляемую заявку заменить нельзя", "отправляется" in str(e), str(e))
check("черновик заменить можно", W.check_redirectable(fake, "2")["name"] == "Б")
fake["multi"] = True
try:
    W.check_redirectable(fake, "2")
    check("общая заявка: только не принятые", False)
except A.OzonError as e:
    check("общая заявка: только не принятые", True, str(e))
print("ИТОГ:", "ошибок нет" if ok else "ОШИБКА")
