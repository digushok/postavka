"""«Заменить товар» во всей партии (6.13.0): созданные заявки, отказ Озона, пересоздание, замена во время создания."""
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
        if not W.is_running(bid) and not W.SWAP.get(bid):
            return


def oz(s):
    sup = MOCK.supplies[int(s["supply_id"])]
    return ({str(i["sku"]): i["quantity"] for i in sup["items"]},
            sorted((c["value"]["items"][0]["offer_id"][-1], c["value"]["items"][0]["quantity"])
                   for c in sup["cargoes"].values()))


def cids(s, sku):
    """Номера грузомест товара в поставке."""
    return sorted(int(s["cargo_ids"][str(b["key"])]) for b in s["boxes"] if b["sku"] == sku)


def load(bid):
    b = A.ST.load_batch(PID, bid)
    return b, {s["name"]: s for s in b["shipments"] if not s.get("cancelled")}


def make(**kw):
    body = {"products": [{"sku": S1, "qty": 72, "box_size": 24}, {"sku": S2, "qty": 20, "box_size": 10}],
            "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4042, "name": "Казань"}],
            "matrix": {"4039": {S1: 48, S2: 20}, "4042": {S1: 24}}, "mode": "auto",
            "source": {"products": [{"sku": S1, "qty": 72}, {"sku": S2, "qty": 20}],
                       "rows": [{"cluster_id": "4039", "fixed": {S1: 48, S2: 20}}]},
            "slot_pref": {"date": (A.date.today() + A.timedelta(days=3)).isoformat(), "time": "10:00"}}
    body.update(kw)
    return A.api_batch_create(body)["id"]


print("== 1. готовая партия: S1 → S3 во всех кластерах, заявки и таймслоты те же")
bid = make()
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done", f"партия {b['phase']}")
before = {n: (s["order_id"], s["slot"]) for n, s in sh.items()}
s2_cargo, s2_pdf = cids(sh["Москва"], S2), open(os.path.join(A.ST.batch_dir(PID, bid), sh["Москва"]["labels"][f"{S2}x10"]), "rb").read()
for g in (f"{S1}x24", f"{S2}x10"):
    A.api_batch_label_done({"id": bid, "group": g, "done": True})
r = A.api_batch_swap({"id": bid, "old": S1, "new": S3})
check(r["count"] == 2, f"поставок с товаром: {r['count']}")
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and all(s["status"] == "done" for s in sh.values()), f"партия {b['phase']}")
check({n: (s["order_id"], s["slot"]) for n, s in sh.items()} == before, "номера заявок и таймслоты те же")
check(oz(sh["Москва"]) == ({S3: 48, S2: 20}, [("2", 10), ("2", 10), ("3", 24), ("3", 24)]), f"Москва в Озоне: {oz(sh['Москва'])}")
check(oz(sh["Казань"]) == ({S3: 24}, [("3", 24)]), f"Казань в Озоне: {oz(sh['Казань'])}")
qty = {p["sku"]: p["qty"] for p in b["products"]}
check(qty == {S1: 0, S2: 20, S3: 72}, f"итоги по товарам: {qty}")
check({g["id"] for g in b["groups"]} == {f"{S3}x24", f"{S2}x10"}, f"составы этикеток: {[g['id'] for g in b['groups']]}")
check((b.get("labels_check") or {}).get("ok"), f"проверка этикеток: {(b.get('labels_check') or {}).get('summary')}")
check(list(A.ST.load_labels_done(PID, bid)) == [f"{S2}x10"], "«Готово» снято только у заменённого товара")
check(cids(sh["Москва"], S2) == s2_cargo, f"грузоместа нетронутого товара те же: {s2_cargo}")
check(open(os.path.join(A.ST.batch_dir(PID, bid), sh["Москва"]["labels"][f"{S2}x10"]), "rb").read() == s2_pdf, "и этикетки те же")
check("Остальные прежние" in sh["Москва"]["warn"][-1] and not sh["Москва"].get("reprint_all"), sh["Москва"]["warn"][-1])
check([p["sku"] for p in b["source"]["products"]] == [S3, S2] and b["source"]["rows"][0]["fixed"] == {S3: 48, S2: 20},
      "«Создать заново» возьмёт новый товар")
res = b["swap_results"][0]
check(len(res["done"]) == 2 and not res["failed"] and not b.get("swap"), f"итог: {res['done']}")
A.api_batch_ack({"id": bid, "swap": True})
check(not load(bid)[0].get("swap_results"), "итог закрыт")

print("== 2. новый товар в поставке уже есть: S3 → S2 складываются")
A.api_batch_swap({"id": bid, "old": S3, "new": S2})
wait(bid)
b, sh = load(bid)
check(oz(sh["Москва"]) == ({S2: 68}, [("2", 10), ("2", 10), ("2", 24), ("2", 24)]), f"Москва в Озоне: {oz(sh['Москва'])}")

print("== 3. Озон отказал в одном кластере: он остаётся как был, потом заявка пересоздаётся")
real = MOCK.m_v1_supply_order_content_update
kzn = int(sh["Казань"]["supply_id"])


def refuse(body):
    if int(body["supply_id"]) == kzn:
        return {"errors": ["ORDER_STATE_NOT_ALLOWED"]}
    return real(body)


MOCK.m_v1_supply_order_content_update = refuse
A.api_batch_swap({"id": bid, "old": S2, "new": S1})
wait(bid)
b, sh = load(bid)
res = b["swap_results"][-1]
check(res["done"] == ["Москва"] and [x["name"] for x in res["failed"]] == ["Казань"], f"итог: {res['done']}, отказ: {res['failed']}")
check(oz(sh["Казань"]) == ({S2: 24}, [("2", 24)]) and sh["Казань"]["status"] == "done" and sh["Казань"]["items"] == {S2: 24},
      f"Казань не изменилась: {oz(sh['Казань'])}")
check(b["phase"] == "done", f"партия {b['phase']}")
old_order = sh["Казань"]["order_id"]
A.api_batch_swap({"id": bid, "old": S2, "new": S1, "keys": [x["key"] for x in res["failed"]], "recreate": True})
wait(bid)
b, sh = load(bid)
check(MOCK.orders[int(old_order)]["state"] == "CANCELLED" and sh["Казань"]["order_id"] != old_order, "прежняя заявка отменена, создана новая")
check(oz(sh["Казань"]) == ({S1: 24}, [("1", 24)]) and sh["Казань"]["status"] == "done", f"Казань: {oz(sh['Казань'])}")
res = b["swap_results"]
check(len(res) == 1 and not res[0]["failed"], f"в итоге отказов нет: {res}")
MOCK.m_v1_supply_order_content_update = real

print("== 4. замена, пока партия ещё создаётся")
bid = make()
time.sleep(0.4)
r = A.api_batch_swap({"id": bid, "old": S1, "new": S3})
check(r.get("queued"), "принято во время работы")
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and oz(sh["Москва"])[0] == {S3: 48, S2: 20} and oz(sh["Казань"])[0] == {S3: 24},
      f"партия {b['phase']}: {oz(sh['Москва'])}, {oz(sh['Казань'])}")
live = [o for o in MOCK.orders.values() if o["state"] != "CANCELLED"]
check(len({s["order_id"] for s in sh.values()}) == 2 and len(live) == 4, f"лишних заявок нет: {len(live)}")

print("== 5. общая заявка на все кластеры")
bid = make(multi=True)
wait(bid)
order = load(bid)[0]["order"]["order_id"]
A.api_batch_swap({"id": bid, "old": S1, "new": S3})
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and all(s["order_id"] == order for s in sh.values()) and oz(sh["Казань"])[0] == {S3: 24}
      and oz(sh["Москва"])[0] == {S3: 48, S2: 20}, f"партия {b['phase']}, заявка та же")

print("== 6. партия ждёт выбора таймслота: заявок ещё нет")
for multi in (False, True):
    bid = make(mode="manual", multi=multi)
    wait(bid)
    check(load(bid)[0]["phase"] == "await_slot", f"ждёт таймслота, общая заявка: {multi}")
    A.api_batch_swap({"id": bid, "old": S1, "new": S3})
    wait(bid)
    v = A.api_batch({"id": bid})["batch"]
    check(v["phase"] == "await_slot" and v["slot_options"], f"снова ждёт таймслота: {v['phase']}")
    A.api_batch_slot({"id": bid, "slot": v["slot_options"][0]["slot"]})
    wait(bid)
    b, sh = load(bid)
    check(b["phase"] == "done" and oz(sh["Москва"])[0] == {S3: 48, S2: 20}, f"партия {b['phase']}: {oz(sh['Москва'])[0]}")

print("== 7. программу остановили посреди замены — «Продолжить» доделывает")
b, sh = load(bid)
b["swap"] = {"old": S3, "new": S1, "todo": [W.skey(s) for s in sh.values()], "total": 2, "done": [], "failed": [], "recreate": False}
b["phase"] = "stopped"
A.ST.save_batch(PID, b)
A.api_batch_resume({"id": bid})
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and not b.get("swap") and oz(sh["Москва"])[0] == {S1: 48, S2: 20} and oz(sh["Казань"])[0] == {S1: 24},
      f"партия {b['phase']}: {oz(sh['Москва'])[0]}, {oz(sh['Казань'])[0]}")

print("== 8. убрать товар из всей партии: где был только он — заявка отменена, остальное пересобрано")
bid = make()
wait(bid)
b, sh = load(bid)
msk, kzn_order, s2_cargo = sh["Москва"]["order_id"], sh["Казань"]["order_id"], cids(sh["Москва"], S2)
A.api_batch_swap({"id": bid, "old": S1, "remove": True})
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and list(sh) == ["Москва"] and sh["Москва"]["order_id"] == msk, f"партия {b['phase']}, остались: {list(sh)}")
check(oz(sh["Москва"]) == ({S2: 20}, [("2", 10), ("2", 10)]), f"Москва в Озоне: {oz(sh['Москва'])}")
check(cids(sh["Москва"], S2) == s2_cargo and "прежние" in sh["Москва"]["warn"][-1], f"грузоместа остального те же: {s2_cargo}")
check(MOCK.orders[int(kzn_order)]["state"] == "CANCELLED", "заявка Казани отменена")
check([g["id"] for g in b["groups"]] == [f"{S2}x10"] and b["labels_check"]["ok"], f"этикетки: {[g['id'] for g in b['groups']]}")
check([p["sku"] for p in b["source"]["products"]] == [S2] and b["source"]["rows"][0]["fixed"] == {S2: 20}, "«Создать заново» — без него")
A.api_batch_resume({"id": bid})
wait(bid)
check(load(bid)[0]["phase"] == "done" and list(load(bid)[1]) == ["Москва"], "«Продолжить» отменённую не воскрешает")
try:
    A.api_batch_swap({"id": bid, "old": S2, "remove": True})
    check(False, "последний товар убирать нельзя")
except A.OzonError as ex:
    check("Отменить заявки" in str(ex), str(ex))

print("== 9. убрать товар, пока партия создаётся")
bid = make()
time.sleep(1.5)
A.api_batch_swap({"id": bid, "old": S1, "remove": True})
wait(bid)
b, sh = load(bid)
check(b["phase"] == "done" and list(sh) == ["Москва"] and oz(sh["Москва"])[0] == {S2: 20}, f"партия {b['phase']}: {list(sh)}, {oz(sh['Москва'])[0]}")
kz = next(s for s in b["shipments"] if s["name"] == "Казань")
check(kz["cancelled"] and (not kz.get("order_id") or MOCK.orders[int(kz["order_id"])]["state"] == "CANCELLED"), "в Казань ничего не едет")

print("== 10. общая заявка: кластер, где был только этот товар, остаётся с понятной причиной")
bid = make(multi=True)
wait(bid)
A.api_batch_swap({"id": bid, "old": S1, "remove": True})
wait(bid)
b, sh = load(bid)
f = b["swap_results"][-1]["failed"]
check([x["name"] for x in f] == ["Казань"] and "общая" in f[0]["why"] and not f[0]["order"], f"отказ: {f}")
check(oz(sh["Москва"])[0] == {S2: 20} and oz(sh["Казань"])[0] == {S1: 24} and b["phase"] == "done", f"Москва пересобрана, партия {b['phase']}")

print("== 11. Озон занят, потом удаляет; не даёт удалить; сам удалил прежние грузоместа")
r_del, r_upd = MOCK.m_v1_cargoes_delete, MOCK.m_v1_supply_order_content_update
busy = []


def locked(body):
    busy.append(1)
    return {"errors": {"supply_error_reasons": ["SUPPLY_CARGOES_LOCKED"]}} if len(busy) < 3 else r_del(body)


def wiped(body):
    MOCK.supplies[int(body["supply_id"])]["cargoes"] = {}
    return r_upd(body)


for title, dele, upd, kept in [("занят, со второго-третьего раза удалил", locked, r_upd, True),
                               ("удалять нельзя", lambda b: {"errors": {"supply_error_reasons": ["SUPPLY_CARGOES_IS_FINALIZED"]}}, r_upd, False),
                               ("метода нет", lambda b: {}["нет"], r_upd, False),
                               ("при смене состава грузоместа пропали", r_del, wiped, False)]:
    MOCK.m_v1_cargoes_delete, MOCK.m_v1_supply_order_content_update = r_del, r_upd
    bid = make()
    wait(bid)
    s2_cargo = cids(load(bid)[1]["Москва"], S2)
    MOCK.m_v1_cargoes_delete, MOCK.m_v1_supply_order_content_update = dele, upd
    A.api_batch_swap({"id": bid, "old": S1, "new": S3})
    wait(bid)
    b, sh = load(bid)
    m = sh["Москва"]
    check(b["phase"] == "done" and oz(m) == ({S3: 48, S2: 20}, [("2", 10), ("2", 10), ("3", 24), ("3", 24)])
          and (cids(m, S2) == s2_cargo) == kept and bool(m.get("reprint_all")) == (not kept) and b["labels_check"]["ok"],
          f"{title}: {b['phase']}, прежние {'сохранены' if kept else 'созданы заново'}, {m['warn'][-1]}")
MOCK.m_v1_cargoes_delete, MOCK.m_v1_supply_order_content_update = r_del, r_upd

print("== 12. «Изменить состав» одной поставки: меняются только изменённые коробки")
bid = make()
wait(bid)
m = load(bid)[1]["Москва"]
one, s2_cargo = cids(m, S1), cids(m, S2)
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[1, 24], [2, 12]], S2: [[2, 10]], S3: [[1, 5]]}})
wait(bid)
b, sh = load(bid)
m = sh["Москва"]
check(b["phase"] == "done" and oz(m) == ({S1: 48, S2: 20, S3: 5}, [("1", 12), ("1", 12), ("1", 24), ("2", 10), ("2", 10), ("3", 5)]), f"{oz(m)}")
check(cids(m, S2) == s2_cargo and len(set(cids(m, S1)) & set(one)) == 1, "нетронутые грузоместа те же")
A.api_batch_relayout({"id": bid, "key": W.skey(m), "layout": {S1: [[1, 24], [2, 12]], S2: [[3, 10]], S3: [[1, 5]]}})
wait(bid)
b, sh = load(bid)
m = sh["Москва"]
check(b["phase"] == "done" and set(s2_cargo) < set(cids(m, S2)) and b["labels_check"]["ok"], f"добавлена одна коробка: {m['warn'][-1]}")

print("== 13. ошибки ввода")
for body, want in [({"old": S1, "new": S1}, "тот же"), ({"old": S1, "new": ""}, "Выберите"), ({"old": "5", "new": S1}, "нет в поставках")]:
    try:
        A.api_batch_swap(dict(body, id=bid))
        check(False, f"ожидалась ошибка «{want}»")
    except A.OzonError as ex:
        check(want in str(ex), str(ex))

print("ИТОГ: " + ("ошибок нет" if not bad else f"ошибок: {bad}"))
sys.exit(1 if bad else 0)
