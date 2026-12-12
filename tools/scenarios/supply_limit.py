"""Озон пускает в кластер не всё (PARTIAL_AVAILABLE) или ничего (NOT_AVAILABLE_MATRIX):
программа не шлёт заявку вслепую (404), а показывает, сколько пускает, и по выбору создаёт поставку на это количество.
«Нет в матрице» на всё, хотя часть Озон пускает (Калининград: 16 из 20, число API не сообщает) — ищется пробными
черновиками (3.11.2), дальше тот же выбор; не пускает даже 1 шт (Самара) — понятная ошибка.
Грузоместа — по заявке; штрихкоды — по новому составу или по плану."""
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
MOCK.limits[4026] = {"100000001": 17}      # Краснодар: товара 1 пускает 17 из 20, товар 2 — весь
MOCK.matrix_off.add(4053)                  # Самара: не пускает ничего
MOCK.matrix_cap[4060] = {"100000001": 16}  # Калининград: больше 16 — «нет в матрице» на всё
errors = 0


def check(ok, msg):
    global errors
    print(("✓ " if ok else "✗ ОШИБКА ") + msg)
    errors += 0 if ok else 1


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def ship(bid, name):
    b = A.ST.load_batch(PID, bid)
    return b, next(s for s in b["shipments"] if s["name"] == name)


def new_batch():
    return A.api_batch_create({
        "products": [{"sku": "100000001", "qty": 80, "box_size": 10}, {"sku": "100000002", "qty": 10, "box_size": 10}],
        "cities": [{"cluster_id": 4039, "name": "Москва"}, {"cluster_id": 4026, "name": "Краснодар"},
                   {"cluster_id": 4053, "name": "Самара"}, {"cluster_id": 4060, "name": "Калининград"}],
        "matrix": {"4039": {"100000001": 20}, "4026": {"100000001": 20, "100000002": 10}, "4053": {"100000001": 20}, "4060": {"100000001": 20}},
        "mode": "none", "slot_pref": {"date": "2026-11-28", "time": "10:00"}})["id"]


for labels in ("plan", "new"):
    print(f"--- штрихкоды: {labels}")
    MOCK.calls.clear()
    bid = new_batch()
    wait(bid)
    b, kr = ship(bid, "Краснодар")
    _, sa = ship(bid, "Самара")
    _, mo = ship(bid, "Москва")
    _, kg = ship(bid, "Калининград")
    check(kg["status"] == "error" and kg.get("limit") == {"100000001": 16} and "16 из 20" in kg["error"],
          f"Калининград: найдено 16 из 20: {kg.get('limit')} | {kg['error']}")
    check(mo["status"] == "done", f"Москва создана: {mo['status']}")
    check(kr["status"] == "error" and kr.get("limit") == {"100000001": 17, "100000002": 10},
          f"Краснодар остановлен с выбором: {kr['status']} {kr.get('limit')} | {kr['error']}")
    check(sa["status"] == "error" and not sa.get("limit") and "не принимает" in sa["error"] and "матриц" in sa["error"],
          f"Самара — понятная ошибка: {sa['error']}")
    n404 = sum(1 for c in MOCK.calls if c == "/v2/draft/supply/create")
    check(n404 == 1, f"заявки вслепую не отправлялись (только Москва): {n404}")

    A.api_batch_limit({"id": bid, "key": W.skey(kr), "labels": labels})
    wait(bid)
    A.api_batch_limit({"id": bid, "key": W.skey(kg), "labels": labels})
    wait(bid)
    _, kg = ship(bid, "Калининград")
    check(kg["status"] == "done" and kg["items"] == {"100000001": 16}, f"Калининград создан на 16: {kg['status']} {kg.get('error') or ''}")
    b, kr = ship(bid, "Краснодар")
    check(kr["status"] == "done", f"Краснодар создан после выбора: {kr['status']} {kr.get('error') or ''}")
    check(kr["items"] == {"100000001": 17, "100000002": 10}, f"состав заявки урезан: {kr['items']}")
    q = sorted(x["qty"] for x in kr["boxes"] if x["sku"] == "100000001")
    check(q == [7, 10], f"коробки товара 1 урезаны с конца: {q}")
    sup = next(v for v in MOCK.supplies.values() if v["cluster"] == 4026)
    check({str(i["sku"]): i["quantity"] for i in sup["items"]} == {"100000001": 17, "100000002": 10},
          "в Озоне заявка на 17 + 10")
    plan = dict(L.barcode_plan(b, "100000001"))
    packs = [x for x in L.barcode_box_plan(b, "100000001") if x[0] == "Краснодар"]
    if labels == "plan":
        check(plan.get("Краснодар") == 20, f"штрихкоды Краснодара по плану: {plan.get('Краснодар')}")
        check([x[1] for x in packs] == [10, 10], f"пачки штрихкодов по плановым коробкам: {packs}")
    else:
        check(plan.get("Краснодар") == 17, f"штрихкоды Краснодара по заявке: {plan.get('Краснодар')}")
        check(sorted(x[1] for x in packs) == [7, 10], f"пачки штрихкодов по коробкам заявки: {packs}")
    check(any("Озон пустил не всё" in w for w in kr.get("warn") or []), "примечание у поставки")

print("ИТОГ: ошибок нет" if not errors else f"ИТОГ: ошибок: {errors}")
sys.exit(1 if errors else 0)
