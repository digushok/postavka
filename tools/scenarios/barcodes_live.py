import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import worker as W       # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
PID = A.ST.get_profile()["id"]
S1 = "100000001"


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def view(bid):
    b = A.ST.load_batch(PID, bid)
    v = next(x for x in A._barcodes_view(PID, b) if x["sku"] == S1)
    d = A.ST.load_labels_done(PID, bid).get("sku:" + S1)
    return v, d


os.environ["MOCK_REFUSE"] = "4026"
bid = A.api_batch_create({"products": [{"sku": S1, "qty": 100, "box_size": 10}],
                          "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4007, "name": "Ростов"},
                                     {"cluster_id": 4026, "name": "Краснодар"}],
                          "matrix": {"4039": {S1: 60}, "4007": {S1: 30}, "4026": {S1: 10}}, "mode": "auto",
                          "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]
seen = set()
while W.is_running(bid):                 # пока партия создаётся — в штрихкодах только города с заявкой
    v, _ = view(bid)
    seen.add((tuple(v["plan"]), tuple(v["failed"])))
    time.sleep(0.2)
os.environ["MOCK_REFUSE"] = ""
print("во время создания:", sorted(seen, key=len))
v, _ = view(bid)
print("после:", v["plan"], "| пока без:", v["failed"], "| всего", v["units"], "шт")
ok = v["plan"] == [["Ростов", 30], ["Москва", 60]] or v["plan"] == [("Ростов", 30), ("Москва", 60)]
A.api_batch_label_done({"id": bid, "group": "sku:" + S1, "done": True})
v, d = view(bid)
print("отметка «Готово»:", d, "| совпадает:", d["sig"] == v["sig"])
ok = ok and d["sig"] == v["sig"]
b = A.ST.load_batch(PID, bid)
kr = next(s for s in b["shipments"] if s["name"] == "Краснодар")
ro = next(s for s in b["shipments"] if s["name"] == "Ростов")
A.api_batch_merge({"id": bid, "key": W.skey(kr), "to": W.skey(ro), "mode": "keep"})
wait(bid)
v, d = view(bid)
print("после «Краснодар → в Ростов»:", v["plan"], "| пока без:", v["failed"], "| всего", v["units"],
      "шт | отметка устарела:", d["sig"] != v["sig"])
ok = ok and [tuple(x) for x in v["plan"]] == [("Ростов", 40), ("Москва", 60)] and d["sig"] != v["sig"] and not v["failed"]
path, _ = A.barcodes_file(bid, S1) if os.path.isfile(A.ST.product_label_path(PID, S1)) else (None, None)
print("ИТОГ:", "ошибок нет" if ok else "ОШИБКА")
