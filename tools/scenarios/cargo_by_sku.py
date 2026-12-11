"""Сверка «Грузоместа по товарам» на демо-Озоне: каждая этикетка в файле товара —
его грузоместо (номер и артикул), все его грузоместа есть, ни одного дважды, города по возрастанию."""
import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ["OZON_SUPPLIES_DATA"] = sys.argv[1]
import app as A          # noqa: E402
import worker as W       # noqa: E402
from pypdf import PdfReader  # noqa: E402

A.api_profile_new({"name": "Демо", "demo": True})
S1, S2, S3 = "100000001", "100000002", "100000003"
CITIES = [(4039, "Москва"), (4042, "Казань"), (4073, "Уфа"), (4074, "Пермь"), (4002, "Петербург")]
MATRIX = {"4039": {S1: 100, S2: 45, S3: 7}, "4042": {S1: 20, S2: 12}, "4073": {S1: 40, S2: 5, S3: 3},
          "4074": {S1: 20}, "4002": {S2: 30, S3: 13}}
PRODUCTS = [{"sku": S1, "qty": 0, "box_size": 20, "name": "Карта 32"}, {"sku": S2, "qty": 0, "box_size": 10, "name": "Карта 64"},
            {"sku": S3, "qty": 0, "box_size": 5, "name": "Кабель"}]


def run(title, **kw):
    body = {"products": PRODUCTS, "cities": [{"cluster_id": c, "name": n} for c, n in CITIES], "matrix": MATRIX,
            "mode": "auto", "slot_pref": {"date": "2026-11-26", "time": "10:00"}}
    body.update(kw)
    bid = A.api_batch_create(body)["id"]
    wait(bid)
    return bid


def wait(bid):
    for _ in range(3000):
        time.sleep(0.1)
        if not W.is_running(bid):
            return


def check(title, bid):
    pid = A.ST.get_profile()["id"]
    b = A.ST.load_batch(pid, bid)
    bad = 0
    print(f"\n== {title}: фаза {b['phase']}, поставки: " +
          ", ".join(f"{s['name']}:{s['status']}{'/отм' if s.get('cancelled') else ''}" for s in b["shipments"]))
    for sku in (S1, S2, S3):
        offer = "ART-" + sku[-4:]
        live = sorted([(int(s["items"].get(sku) or 0), n, s) for n, s in enumerate(b["shipments"])
                       if not s.get("cancelled") and not (not s.get("order_id") and (s.get("status") == "error" or s.get("excluded")))
                       and int(s["items"].get(sku) or 0) > 0], key=lambda x: (x[0], x[1]))
        expected, order, missing = [], [], 0
        gids = [g["id"] for g in b.get("groups") or [] if str(g["sku"]) == sku]
        for _, _, s in live:
            ids = [int(s["cargo_ids"][str(x["key"])]) for x in s["boxes"] if x["sku"] == sku and str(x["key"]) in (s.get("cargo_ids") or {})]
            has = all(s.get("labels", {}).get(f"{x['sku']}x{x['qty']}") for x in s["boxes"] if x["sku"] == sku)
            if s.get("labels") and has:
                expected += ids
                # грузоместа по размеру коробки (по возрастанию; в файле — обратный порядок), при равенстве — города как в штрихкодах
                bx = sorted((x for x in s["boxes"] if x["sku"] == sku), key=lambda x: gids.index(f"{x['sku']}x{x['qty']}"))
                order += [(int(x["qty"]), len(order), str(s["supply_id"])) for x in bx]
            else:
                missing += 1
        try:
            path, _ = A.cargo_file(bid, sku)
        except A.OzonError as e:
            print(f"  {sku}: нет файла ({e}); ожидалось этикеток: {len(expected)}")
            bad += bool(expected)
            continue
        allp = [p.extract_text() for p in PdfReader(path).pages]
        short = next(x for x in b["products"] if x["sku"] == sku)["name"]
        info_ok = short in allp[-1] and "CARGO" not in allp[-1]       # порядок обратный — лист последний
        pages = allp[:-1][::-1]                                          # возвращаем к прямому порядку для сверки
        got = [int(re.search(r"CARGO (\d+)", t).group(1)) for t in pages]
        offers = {re.search(r"(ART-\d+) x", t).group(1) for t in pages}
        sup_seq = [re.search(r"Supply (\d+)", t).group(1) for t in pages]
        order = [sid for _, _, sid in sorted(order)]
        view = next(x for x in A._barcodes_view(pid, b) if x["sku"] == sku)
        bc_cities = [r[0] for r in A.L.barcode_box_plan(b, sku)]
        cg_cities = [next(x["name"] for x in b["shipments"] if str(x.get("supply_id")) == sid) for sid in sup_seq]
        same_order = bc_cities == cg_cities or bool(missing)
        ok = info_ok and same_order and (sorted(got) == sorted(expected) and len(got) == len(set(got)) and offers == {offer}
              and sup_seq == order and view["cargo_missing"] == missing)
        bad += not ok
        print(f"  {sku}: инфо-лист «{short}» {'есть' if info_ok else 'НЕТ'}, этикеток {len(pages)}, ожидалось {len(expected)}, дублей {len(got) - len(set(got))}, "
              f"артикулы {sorted(offers)}, порядок городов {'верный' if sup_seq == order else 'НЕВЕРНЫЙ'}, "
              f"«не все»: {view['cargo_missing']} (ожидалось {missing}), штрихкоды↔грузоместа: {'совпадает' if same_order else 'РАЗНЫЙ'} {bc_cities}"
              f"{', без: ' + ','.join(view['failed']) if view['failed'] else ''} → {'OK' if ok else 'ОШИБКА'}")
    return bad


bad = 0
bid = run("отдельные заявки")
bad += check("отдельные заявки", bid)

bid = run("одна заявка на все", multi=True)
bad += check("одна заявка на все кластеры", bid)

os.environ["MOCK_REFUSE"] = "4073"
bid = run("отказ кластера")
os.environ["MOCK_REFUSE"] = ""
bad += check("Озон отказал Уфе (поставка с ошибкой)", bid)
A.api_batch_retry({"id": bid, "key": "4073"})
wait(bid)
bad += check("…после повтора в Уфу", bid)

bid = run("отмена")
pid = A.ST.get_profile()["id"]
A.api_batch_cancel({"id": bid, "cluster_ids": ["4042"]})
wait(bid)
bad += check("отменена поставка в Казань", bid)

bid = run("перезапрос")
A.api_batch_relabel({"id": bid})
wait(bid)
bad += check("после «Перезапросить этикетки» (по одной на грузоместо)", bid)

print("\nИТОГ:", "ошибок нет" if not bad else f"ошибок: {bad}")
