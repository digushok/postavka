"""Поставки Ozon FBO. Запуск: python app.py

Windows (.exe): открывает в браузере http://127.0.0.1:8765, работает только на этом компьютере.
Сервер (Docker): переменная OZON_SUPPLIES_SERVER=1 — слушает HOST:PORT для всех,
без браузера, без поиска старых настроек и без кнопок «Открыть папку» и «Закрыть программу».
"""
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import date, timedelta
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adalerts
import tgbot as TG
import progress as PR
import labels as L
import planner as P
import tls
import storage as ST
import worker as W
import newcards as NC
from ozon_api import OzonError

ROOT = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
from version import CHANGES, RELEASE_DATE, REPO, VERSION
import version as V

SERVER_MODE = os.environ.get("OZON_SUPPLIES_SERVER", "").lower() in ("1", "true", "yes")
COOKIE = "postavka_shop"   # своё имя: на том же адресе сервера могут жить другие программы


def client():
    return W.make_client(ST.get_profile())


def pub_profile(p):
    q = dict(p)
    q["api_key_set"] = bool(p.get("api_key"))
    q["api_key"] = ""
    return q


# ------------------------------------------------------------------ API
def migrate_clusters():
    """Версия 1.0 брала неверные ID кластеров. Один раз сбрасываем их во всех шаблонах —
    города заново привяжутся к кластерам по названию."""
    path = os.path.join(ST.DATA, "profiles.json")
    if not os.path.exists(path):
        return
    d = ST._read(path, {"active": None, "profiles": []})   # сырые данные, без значений по умолчанию
    changed = False
    for p in d["profiles"]:
        ts = p.get("timeslot") or {}
        if "days_to" in ts or "time_to" in ts:          # 1.5.1 и раньше: диапазон → желаемые день и время
            p["timeslot"] = {"mode": "auto", "days_from": ts.get("days_from", 2) or 2,
                             "time_from": ts.get("time_from") or "10:00"}
            changed = True
        if p.get("clusters_v") == 2:
            continue
        for t in p.get("templates") or []:
            for c in t.get("cities") or []:
                c["match"] = c.get("match") or c.get("cluster_name") or c.get("name")
                c["cluster_id"] = None
                c["cluster_name"] = None
        if p.get("remainder_city") not in (None, "largest"):
            p["remainder_city"] = "largest"
        p["clusters_v"] = 2
        changed = True
    if changed:
        ST._write(path, d)


_NOTE = {"v": None, "taken": False}


def _note():
    if not _NOTE["taken"]:
        _NOTE["v"] = ST.take_import_note()
        _NOTE["taken"] = True
    return _NOTE["v"]


def api_export(_):
    """Все магазины и их настройки — для резервной копии или переноса на другой компьютер."""
    d = ST.load_profiles()
    return {"app": "ozon-supplies", "exported": time.strftime("%Y-%m-%d %H:%M"), "profiles": d["profiles"],
            "active": d["active"]}


def api_import(b):
    data = b.get("data") or {}
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles or not all(isinstance(p, dict) and p.get("id") for p in profiles):
        raise OzonError("Это не файл настроек программы «Поставки Ozon»")
    d = ST.load_profiles()
    had_key = any(p.get("api_key") for p in d["profiles"])
    by_id = {p["id"]: i for i, p in enumerate(d["profiles"])}
    for p in profiles:
        if p["id"] in by_id:
            d["profiles"][by_id[p["id"]]] = p
        else:
            d["profiles"].append(p)
    # пустой «Мой магазин», созданный при первом запуске, убираем
    d["profiles"] = [p for p in d["profiles"] if p.get("api_key") or p.get("demo") or p["id"] in {x["id"] for x in profiles}
                     or p.get("client_id") or p.get("products")]
    if not had_key or d["active"] not in {p["id"] for p in d["profiles"]}:
        d["active"] = data.get("active") if data.get("active") in {p["id"] for p in d["profiles"]} else profiles[0]["id"]
    ST.save_profiles(d)
    ST.set_current(d["active"])
    return {"imported": len(profiles)}


def _local_only():
    if SERVER_MODE:
        raise OzonError("На сервере это недоступно")


def api_legacy_find(_):
    _local_only()
    return {"found": [{"path": p, "date": time.strftime("%d.%m.%Y %H:%M", time.localtime(t))}
                      for p, t in ST.find_legacy(max_depth=5, time_limit=20)]}


def api_legacy_import(b):
    _local_only()
    path = b.get("path") or ""
    src = os.path.join(path, "profiles.json")
    if not os.path.isfile(src):
        raise OzonError("В этой папке нет настроек программы")
    with open(src, "r", encoding="utf-8") as f:
        data = json.load(f)
    shops = os.path.join(path, "shops")
    if os.path.isdir(shops):                      # партии поставок
        ST.copy_tree(shops, os.path.join(ST.DATA, "shops"))
    api_import({"data": data})                    # магазины добавляются к текущим, а не заменяют их
    return {"ok": True}


def api_state(_):
    d = ST.load_profiles()
    return {"version": VERSION, "release_date": RELEASE_DATE, "repo": REPO,
            "changes": [{"version": v, "date": dt, "items": it} for v, dt, it in CHANGES],
            "active": ST.get_profile()["id"], "data_dir": ST.DATA, "import_note": _note(),
            "server": SERVER_MODE,
            "profiles": [{"id": p["id"], "name": p["name"], "demo": p.get("demo")} for p in d["profiles"]],
            "profile": pub_profile(ST.get_profile())}


def api_profile_save(b):
    p = ST.get_profile()
    new = b.get("profile") or {}
    src = (p.get("ozon_data_db"), p.get("ozon_data_shop"))
    for k, v in new.items():
        if k in ("id", "api_key_set"):
            continue
        if k == "api_key" and not v:
            continue           # пустое поле — ключ не меняем
        p[k] = v
    ST.save_profile(p)
    if (p.get("ozon_data_db"), p.get("ozon_data_shop")) != src:
        start_plan_job([p["id"]], "сменилась база или магазин «Статистики»")   # прежний расчёт — по другим данным
    return {"profile": pub_profile(p)}


def api_profile_new(b):
    p = ST.new_profile(b.get("name") or "Новый магазин", demo=bool(b.get("demo")))
    if p.get("demo"):
        import mock_ozon
        d0 = mock_ozon.DROPOFFS[0]
        p["dropoff"] = {"warehouse_id": d0[0], "name": d0[1], "warehouse_type": d0[2], "address": d0[3]}
        p["dropoffs"] = [p["dropoff"]]
        p["pass"] = {"enabled": True, "driver_name": "Иванов Иван Иванович", "driver_phone": "+79990000000",
                     "vehicle_model": "ГАЗель", "vehicle_number": "А123ВС777"}
        ST.save_profile(p)
    ST.set_current(p["id"])
    return api_state({})


def api_profile_select(b):
    ST.set_active(b["id"])          # выбор по умолчанию для нового браузера
    ST.set_current(b["id"])         # выбор этого браузера (cookie)
    return api_state({})


def api_profile_delete(b):
    ST.delete_profile(b["id"])
    ST.load_profiles()
    return api_state({})


def api_check(_):
    r = client().post("/v1/roles", {})
    roles = r.get("roles") or []
    methods = sorted({m for x in roles for m in (x.get("methods") or [])})
    need = ["/v1/draft/crossdock/create", "/v2/draft/supply/create", "/v1/cargoes/create",
            "/v1/cargoes-label/create", "/v3/product/info/list"]
    missing = [m for m in need if methods and m not in methods]
    exp = str(r.get("expires_at") or "")[:10]          # ключ живёт 3 месяца
    if len(exp) == 10:
        exp = "%s.%s.%s" % (exp[8:10], exp[5:7], exp[:4])
    return {"ok": True, "roles": [x.get("name") for x in roles], "missing": missing, "expires": exp}


def api_clusters(_):
    """Кластеры для поставок. Нужен именно macrolocal_cluster_id — его ждут методы черновиков.
    Основной источник — /v2/cluster/list (макролокальные кластеры). В /v1/cluster/list поле `id` —
    это другой справочник, его использовать нельзя: поставка уедет не в тот кластер."""
    c = client()
    out = {}
    try:
        r = c.post("/v2/cluster/list", {})
        for x in r.get("result") or []:
            cid = x.get("macrolocal_cluster_id")
            name = (((x.get("data") or {}).get("macrolocal_cluster") or {}).get("name"))
            if cid and int(cid) > 0:
                out[str(cid)] = name or str(cid)
    except OzonError:
        pass
    if not out:
        r = c.post("/v1/cluster/list", {"cluster_type": "CLUSTER_TYPE_OZON"})
        for x in r.get("clusters") or []:
            cid = x.get("macrolocal_cluster_id")
            if not cid:
                for lc in x.get("logistic_clusters") or []:
                    if lc.get("macrolocal_cluster_id"):
                        cid = lc["macrolocal_cluster_id"]
                        break
            if cid and int(cid) > 0 and str(cid) not in out:   # без macrolocal_cluster_id — пропускаем
                out[str(cid)] = x.get("name") or str(cid)
    return {"clusters": sorted([{"id": k, "name": v} for k, v in out.items()], key=lambda x: x["name"])}


def _search_variants(q):
    """Варианты запроса точки отгрузки. ПВЗ Озон находит только по полному названию в точности как у него
    («МОСКВА_10704» — заглавными, через «_»), поэтому пробуем и заглавными, и с «_» вместо пробела."""
    q = " ".join((q or "").split())
    out = []
    for v in (q, q.upper()):
        out += [v, v.replace(" ", "_"), v.replace("_", " ")]
    out += re.findall(r"\d{4,}", q)
    return [v for i, v in enumerate(out) if v and v not in out[:i]]


def api_dropoff(b):
    q = b.get("q", "")
    c = W.make_client(ST.get_profile(), log=_search_log)
    found = {}
    for v in _search_variants(q):
        r = c.post("/v1/warehouse/fbo/list", {"filter_by_supply_type": ["CREATE_TYPE_CROSSDOCK"], "search": v})
        for x in r.get("search") or []:
            found.setdefault(x.get("warehouse_id"), _wh(x))
    items = list(found.values())
    ql = q.strip().lower()
    items.sort(key=lambda x: (ql not in (x.get("name") or "").lower(), x.get("name") or ""))
    return {"items": items}


def _search_log(s):
    """Ответы Озона на поиск точек — в search.log (папка данных), чтобы было видно, что он вернул."""
    try:
        with open(os.path.join(ST.DATA, "search.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%d.%m %H:%M:%S ") + s + "\n")
    except OSError:
        pass


def _wh(x):
    return {"warehouse_id": x.get("warehouse_id"), "name": x.get("name"),
            "warehouse_type": x.get("warehouse_type"), "address": x.get("address")}


def api_dropoff_resolve(_):
    """Ищет в Озоне точки из списка «найти и добавить» (СЦ Кавказский, СЦ Строгино и т.п.).
    Однозначно найденные добавляет в избранные, по остальным возвращает варианты для выбора."""
    p = ST.get_profile()
    favs = p.get("dropoffs") or []
    if p.get("dropoff") and not any(f["warehouse_id"] == p["dropoff"]["warehouse_id"] for f in favs):
        favs.insert(0, p["dropoff"])
    pending, left = [], []
    can_call = p.get("demo") or (p.get("client_id") and p.get("api_key"))
    for seed in p.get("dropoff_seeds") or []:
        if not can_call:
            pending.append({"seed": seed, "candidates": [], "error": "нужен API-ключ"})
            left.append(seed)
            continue
        try:
            r = client().post("/v1/warehouse/fbo/list",
                              {"filter_by_supply_type": ["CREATE_TYPE_CROSSDOCK"], "search": seed})
        except OzonError as e:
            pending.append({"seed": seed, "candidates": [], "error": str(e)})
            left.append(seed)
            continue
        found = [_wh(x) for x in r.get("search") or [] if seed.lower() in (x.get("name") or "").lower()]
        sc = [x for x in found if "SORTING_CENTER" in (x.get("warehouse_type") or "")
              or "сц" in (x.get("name") or "").lower()]
        pick = sc if len(sc) == 1 else found if len(found) == 1 else None
        if pick:
            if not any(f["warehouse_id"] == pick[0]["warehouse_id"] for f in favs):
                favs.append(pick[0])
        else:
            pending.append({"seed": seed, "error": None,
                            "candidates": sc or found or [_wh(x) for x in r.get("search") or []]})
            left.append(seed)
    p["dropoffs"] = favs
    p["dropoff_seeds"] = left
    if not p.get("dropoff") and favs:
        p["dropoff"] = favs[0]
    ST.save_profile(p)
    return {"profile": pub_profile(p), "pending": pending}


def api_dropoff_fav(b):
    """Добавить / убрать избранную точку, сделать основной, отказаться от поиска."""
    p = ST.get_profile()
    favs = p.get("dropoffs") or []
    act, x = b.get("action"), b.get("item")
    if act == "add" and x and not any(f["warehouse_id"] == x["warehouse_id"] for f in favs):
        favs.append(_wh(x))
    if act in ("add", "default") and b.get("make_default"):
        p["dropoff"] = _wh(x)
    if act == "default":
        p["dropoff"] = _wh(x)
    if act == "remove":
        favs = [f for f in favs if f["warehouse_id"] != x["warehouse_id"]]
        if p.get("dropoff") and p["dropoff"]["warehouse_id"] == x["warehouse_id"]:
            p["dropoff"] = favs[0] if favs else None
    if b.get("seed"):
        p["dropoff_seeds"] = [s for s in p.get("dropoff_seeds") or [] if s != b["seed"]]
    p["dropoffs"] = favs
    ST.save_profile(p)
    return {"profile": pub_profile(p)}


INFO_MAX = 1000          # товаров в одном запросе /v3/product/info/list (предел Озона; «Статистика» берёт столько же)


def lookup_products(skus):
    skus = [str(s).strip() for s in skus if str(s).strip().isdigit()]
    if not skus:
        return {}
    out = {}
    c = client()
    for i in range(0, len(skus), INFO_MAX):
        part = skus[i:i + INFO_MAX]
        r = c.post("/v3/product/info/list", {"sku": [int(s) for s in part]})
        for it in r.get("items") or []:
            ids = {str(it.get("sku") or "")} | {str(x.get("sku")) for x in it.get("sources") or [] if x.get("sku")}
            for s in part:
                if s in ids:
                    out[s] = {"offer_id": it.get("offer_id"), "name": it.get("name"),
                              "barcode": (it.get("barcodes") or [None])[0]}
    return out


def api_products(b):
    found = lookup_products(b.get("skus") or [])
    p = ST.get_profile()
    for sku, info in found.items():
        cur = p["products"].get(sku, {})
        cur.update({"offer_id": info["offer_id"], "name": info["name"]})
        p["products"][sku] = cur
    ST.save_profile(p)
    return {"found": found, "missing": [s for s in b.get("skus") or [] if str(s) not in found]}


def _plan_products(b):
    return [{"sku": str(x["sku"]), "qty": int(x.get("qty") or 0), "box_size": int(x.get("box_size") or 0) or None,
             "multiple": x.get("multiple") or False, "short": x.get("short"), "name": x.get("name")}
            for x in b.get("products") or [] if str(x.get("sku") or "").strip()]


def api_plan(b):
    """Расчёт таблицы «Новая поставка»: количество по кластерам и грузоместа.

    Количество из долей; строки с ручными количествами (fixed) берутся как есть."""
    products = _plan_products(b)
    rows = [{"cluster_id": str(r["key"]), "share": r.get("share") or 0, "name": r.get("name"),
             "fixed": r.get("fixed"), "layout": r.get("layout") if r.get("fixed") else None}
            for r in b.get("rows") or []]
    order = [r["cluster_id"] for r in rows]
    names = {r["cluster_id"]: r["name"] for r in rows}
    # остаток при округлении — всегда весь в кластер с наибольшей долей (настройку убрали в 3.4.0)
    calc, unassigned = P.distribute(products, rows, P.METHOD_REMAINDER_CITY, None)
    matrix = {}
    for r in rows:
        fixed = r.get("fixed")
        matrix[r["cluster_id"]] = ({p["sku"]: max(0, int((fixed or {}).get(p["sku"]) or 0)) for p in products}
                                   if fixed else calc[r["cluster_id"]])
    boxes = P.build_boxes(matrix, products, order, {r["cluster_id"]: r["layout"] for r in rows if r.get("layout")})
    groups = P.group_boxes(boxes, products, order, names)
    return {"matrix": matrix, "calc": calc, "unassigned": unassigned, "groups": groups,
            "boxes": {k: len(v) for k, v in boxes.items()}}


def _db_cats(skus):
    """Типы товаров Озона из «Статистики Ozon» для SKU, которых не понять по названию; нет базы — {}."""
    try:
        import demand as DM
        p = ST.get_profile()
        path = DM.db_path(p)
        shop, _ = DM.pick_shop(path, p)
        c = DM.connect(path)
        try:
            cats = DM._cat_rows(c, shop)
        finally:
            c.close()
        return {s: cats[s] for s in skus if s in cats}
    except Exception:                                   # noqa: BLE001 — название партии не важнее создания
        return {}


def batch_name(b):
    """Как партия называется в списке и в карточке."""
    if b.get("renamed") and b.get("title"):
        return b["title"]
    return b.get("auto_title") or P.auto_title(b.get("products"), b.get("created"))


def api_ext_supplies(b):
    """Для «Статистики Ozon» (только чтение): партии магазина и номера их заявок — партия там одна поставка."""
    client = str(b.get("client_id") or "").strip()
    out = []
    for p in ST.load_profiles()["profiles"]:
        if not client or p.get("demo") or str(p.get("client_id") or "").strip() != client:
            continue
        for bt in ST.list_batches(p["id"]):
            ids = [s.get("order_id") for s in bt.get("shipments") or [] if not s.get("cancelled")]
            ids.append((bt.get("order") or {}).get("order_id"))            # мультикластерная заявка
            ids = sorted({str(x) for x in ids if x})
            if ids and not bt.get("demo"):
                d = bt["id"]                                                  # ГГГГММДД-ЧЧММСС
                out.append({"id": bt["id"], "name": batch_name(bt), "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}",
                            "order_ids": ids})
    return {"batches": out}


def api_batch_create(b):
    p = ST.get_profile()
    products = []
    for x in b["products"]:
        sku = str(x["sku"]).strip()
        saved = p["products"].get(sku, {})
        products.append({"sku": sku, "qty": int(x.get("qty") or 0),
                         "name": x.get("name") or saved.get("name") or sku,
                         "short": x.get("short") or saved.get("short") or "",
                         "offer_id": saved.get("offer_id") or x.get("offer_id"),
                         "box_size": int(x.get("box_size") or 0) or None})
    missing = [x["sku"] for x in products if not x["offer_id"]]
    if missing:
        found = lookup_products(missing)
        for x in products:
            if not x["offer_id"] and x["sku"] in found:
                x["offer_id"] = found[x["sku"]]["offer_id"]
        missing = [x["sku"] for x in products if not x["offer_id"]]
        if missing:
            raise OzonError("Озон не нашёл товары с SKU: " + ", ".join(missing))
    # запоминаем товары (название, короткое имя, размер коробки) для следующих поставок
    for x in products:
        cur = p["products"].setdefault(x["sku"], {})
        cur.update({k: v for k, v in (("offer_id", x["offer_id"]), ("short", x["short"]),
                                      ("box_size", x["box_size"])) if v})
        if x["name"] != x["sku"]:
            cur.setdefault("name", x["name"])
    ST.save_profile(p)
    if not p.get("dropoff") and not b.get("dropoff"):
        raise OzonError("Выберите точку отгрузки")
    cities = [c for c in b["cities"] if c.get("cluster_id")]
    order = [str(c["cluster_id"]) for c in cities]
    matrix = {str(k): {str(s): int(q or 0) for s, q in v.items()} for k, v in b["matrix"].items()}
    boxes = P.build_boxes(matrix, products, order, {str(k): v for k, v in (b.get("layouts") or {}).items()})
    shipments = []
    for c in cities:
        cid = str(c["cluster_id"])
        items = {s: q for s, q in matrix.get(cid, {}).items() if q > 0}
        if not items:
            continue
        units = sum(items.values())
        if units > 5000:
            raise OzonError(f"{c['name']}: {units} шт — Озон принимает не больше 5000 шт в одной поставке")
        shipments.append({"cluster_id": cid, "name": c["name"], "cluster_name": c.get("cluster_name"),
                          "items": items, "boxes": boxes[cid], "status": "new", "error": None, "warn": []})
    if not shipments:
        raise OzonError("Нет ни одной поставки с товаром")
    if b.get("multi") and len(shipments) > 20:
        raise OzonError("Одной заявкой Озон принимает не больше 20 кластеров")
    ids = [s["cluster_id"] for s in shipments]
    if len(set(ids)) != len(ids):
        raise OzonError("Один и тот же кластер выбран для двух городов")
    bid = ST.new_batch_id()
    names = {s["cluster_id"]: s["name"] for s in shipments}
    created = time.strftime("%d.%m.%Y %H:%M")
    unknown = [x["sku"] for x in products if not (P.item_category(x["name"]) or P.item_category(x["short"]))]
    batch = {
        "id": bid, "created": created, "title": "",
        "auto_title": P.auto_title(products, created, _db_cats(unknown) if unknown else None),
        "mode": b.get("mode", "manual"), "slot_pref": b.get("slot_pref"), "multi": bool(b.get("multi")),
        "dropoff": b.get("dropoff") or p["dropoff"],
        "pass": b.get("pass") if b.get("pass") is not None else p.get("pass"),
        "products": products, "shipments": shipments, "phase": "new", "chosen_slot": None,
        "groups": P.group_boxes({s["cluster_id"]: s["boxes"] for s in shipments}, products,
                                [s["cluster_id"] for s in shipments], names),
        "log": [], "files": None, "demo": bool(p.get("demo")),
        "source": b.get("source"),
    }
    os.makedirs(ST.batch_dir(p["id"], bid), exist_ok=True)
    ST.save_batch(p["id"], batch)
    W.start(p["id"], bid)
    return {"id": bid}


def _batch_view(pid, b):
    b = dict(b)
    b["running"] = W.is_running(b["id"])
    f = W.FILLING.get(b["id"])
    if f and W.filling(b["id"]):
        b["filling"] = {"done": f["done"], "total": f["total"]}
    wait = {x[0] for x in W.REPLACE.get(b["id"], [])} | {x[0] for x in W.LIMIT.get(b["id"], [])}
    if wait and b["running"]:                    # нажали «Повторить», а программа ещё занята — «ждёт очереди»
        b["shipments"] = [dict(s, queued=True) if W.skey(s) in wait and not s.get("order_id") else s
                          for s in b["shipments"]]
    if W.SWAP.get(b["id"]) and b["running"] and not b.get("swap"):
        b["swap"] = {"total": 0, "todo": []}     # замену товара нажали, программа ещё не дошла до неё
    b["labels_done"] = ST.load_labels_done(pid, b["id"])
    b["barcodes"] = _barcodes_view(pid, b)
    b["name"], b["auto_name"] = batch_name(b), b.get("auto_title") or P.auto_title(b.get("products"), b.get("created"))
    if not b.get("renamed"):
        b["title"] = ""
    return b


def api_batches(_):
    pid = ST.get_profile()["id"]
    out = []
    for b in ST.list_batches(pid):
        ships = b["shipments"]
        if all(s.get("cancelled") for s in ships):      # отменённая партия — показываем её состав
            ships = [dict(s, cancelled=False) for s in ships]
        done = ST.load_labels_done(pid, b["id"]) if b.get("files") else {}
        out.append({"id": b["id"], "created": b["created"], "title": b.get("title") if b.get("renamed") else "",
                    "name": batch_name(b), "phase": b["phase"],
                    "cities": len([s for s in ships if not s.get("cancelled")]),
                    "boxes": sum(len(s["boxes"]) for s in ships if not s.get("cancelled")),
                    "done": len([s for s in ships if s["status"] == "done"]),
                    "slot": b.get("chosen_slot_human"), "running": W.is_running(b["id"]) or W.filling(b["id"]),
                    "demo": b.get("demo"),
                    "api_log": os.path.isfile(os.path.join(ST.batch_dir(pid, b["id"]), "api.log")),
                    "labels": len(b.get("groups") or []) if b.get("files") else 0,
                    "labels_done": len([g for g in b.get("groups") or [] if g["id"] in done])})
    return {"batches": out}


def api_batch(b):
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Партия не найдена")
    v = _batch_view(pid, bt)
    if bt["phase"] == "await_slot":
        import slots as S
        if bt.get("multi"):
            lists = [(bt.get("order") or {}).get("slots") or []]      # одна заявка — общие слоты
        else:
            ok = [s for s in bt["shipments"] if s.get("slots") and not s.get("cancelled") and s.get("status") == "draft_ok"]
            lists = [s["slots"] for s in ok]
        v["slot_options"] = [{"slot": sl, "count": n, "human": S.human(sl)} for sl, n in S.slot_counts(lists)]
        v["slot_total"] = len(lists)
    return {"batch": v}


def api_batch_slot(b):
    import slots as S
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    bt["chosen_slot"] = b["slot"]
    bt["chosen_slot_human"] = S.human(b["slot"])
    bt.setdefault("log", []).append({"t": time.strftime("%H:%M:%S"), "city": "",
                                     "msg": f"Выбран таймслот {S.human(b['slot'])}", "lvl": "info"})
    ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"ok": True}


def api_batch_slots_options(b):
    """«Заполнить таймслоты»: свободные слоты каждой заявки партии без таймслота."""
    pid = ST.get_profile()["id"]
    return W.fill_options(pid, b["id"])


def api_batch_slots_fill(b):
    pid = ST.get_profile()["id"]
    W.start_fill_slots(pid, b["id"], b.get("mode") or "auto", b.get("pref"), b.get("slot"))
    return {"ok": True}


def api_batch_resume(b):
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if b.get("reset_slot"):
        bt["chosen_slot"] = None
        bt["chosen_slot_human"] = None
        ST.save_batch(pid, bt)
    return {"started": W.start(pid, b["id"])}


def api_batch_stop(b):
    W.stop(b["id"])
    return {"ok": True}


def api_batch_cancel(b):
    """Запускает отмену в фоне (если поставки создаются — сначала останавливает)."""
    pid = ST.get_profile()["id"]
    W.start_cancel(pid, b["id"], b.get("cluster_ids"))
    return {"started": True}


def api_batch_replace(b):
    """Перенаправить поставку в другой кластер: которую Озон не принял или прямо во время создания (4.6.0)."""
    cid, name = str(b.get("cluster_id") or ""), b.get("cluster_name") or ""
    if not cid:
        raise OzonError("Выберите кластер")
    return _redo_shipment(b["id"], b["key"], cid, name, False)


def replace_options(bt, key, clusters, plan_fn):
    """Куда лучше отправить товары поставки, которую Озон не принял (3.12.0). «По спросу» считается заново на все
    штуки этих товаров в партии, без этого кластера и без кластеров, куда Озон тоже не принял; из того, сколько
    расчёт дал бы каждому кластеру, вычитается то, что уже едет туда в этой партии. Больше всего не хватает —
    рекомендация. plan_fn(products, clusters, skip) — demand.plan. Возвращает [{id, name, short, need, in_batch}]."""
    s = next((x for x in bt.get("shipments") or [] if W.skey(x) == key), None)
    if s is None:
        raise OzonError("Поставка не найдена")
    skus = [k for k, q in (s.get("items") or {}).items() if int(q or 0) > 0]
    if not skus:
        return []
    live = [x for x in bt["shipments"] if not x.get("cancelled") and x.get("status") != "merged"]
    bad = {str(x["cluster_id"]) for x in live if x is s or (not x.get("order_id") and x.get("status") == "error")}
    total = {k: sum(int((x.get("items") or {}).get(k) or 0) for x in live) for k in skus}
    have = {}
    for x in live:
        if str(x["cluster_id"]) in bad:
            continue
        for k in skus:
            have.setdefault(str(x["cluster_id"]), {})[k] = have.get(str(x["cluster_id"]), {}).get(k, 0) + int((x.get("items") or {}).get(k) or 0)
    prods = {str(p["sku"]): p for p in bt.get("products") or []}
    products = [{"sku": k, "qty": total[k], "box_size": (prods.get(k) or {}).get("box_size") or None,
                 "name": (prods.get(k) or {}).get("short") or (prods.get(k) or {}).get("name") or k} for k in skus]
    r = plan_fn(products, clusters, sorted(bad))
    blocked = {str(c) for c in (r.get("blocked") or {})}
    names = {str(c["id"]): c["name"] for c in clusters}
    need = {}
    for p in r.get("products") or []:
        k = str(p.get("sku"))
        for cid, q in (p.get("send") or {}).items():
            cid = str(cid)
            if cid in bad or cid in blocked or cid not in names:
                continue
            need[cid] = need.get(cid, 0) + max(0, int(q or 0) - (have.get(cid) or {}).get(k, 0))
    in_batch = {str(x["cluster_id"]) for x in live if str(x["cluster_id"]) not in bad}
    out = [{"id": cid, "name": names[cid], "need": n, "in_batch": cid in in_batch}
           for cid, n in sorted(need.items(), key=lambda x: -x[1]) if n > 0]
    return out[:3]


def api_batch_recommend(b):
    """Рекомендованный кластер для «Заменить кластер» — по спросу (база «Статистики Ozon»)."""
    import demand as DM
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    prof = ST.get_profile()
    try:
        opts = replace_options(bt, b["key"], b.get("clusters") or [],
                               lambda pr, cl, skip: DM.plan(prof, pr, cl, skip=skip))
    except DM.DemandError as e:
        return {"options": [], "note": f"Рекомендации нет: {e}"}
    return {"options": opts, "note": "" if opts else "Рекомендации нет: по спросу всем кластерам этих товаров уже хватает"}


def api_batch_add_supply(b):
    """Добавить в партию уже созданные в Озоне поставки по номеру заявки / поставки (несколько — через запятую)."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") in ("cancelling", "cancelled"):
        raise OzonError("Партия отменена — добавлять в неё нельзя")
    numbers = [x.strip() for x in re.split(r"[,;\n]+", str(b.get("numbers") or "")) if x.strip()]
    if not numbers:
        raise OzonError("Введите номер заявки или поставки")
    added, errors = [], []
    for i, num in enumerate(numbers):
        PR.report(i, len(numbers), f"ищу {num} у Озона")
        try:
            ships, info = W.fetch_import(pid, b["id"], num, bt)
        except OzonError as e:
            errors.append(str(e))
            continue
        prof = ST.get_profile()["products"]
        miss = [k for k, v in info.items() if not v.get("offer_id") and not (prof.get(k) or {}).get("offer_id")]
        found = lookup_products(miss) if miss else {}
        for sku, v in info.items():
            saved = prof.get(sku) or {}
            v["offer_id"] = v.get("offer_id") or saved.get("offer_id") or (found.get(sku) or {}).get("offer_id")
            v["name"] = saved.get("name") or v.get("name") or (found.get(sku) or {}).get("name") or sku
            v["short"] = saved.get("short") or ""
            v["box_size"] = saved.get("box_size")
        if W.is_running(b["id"]):
            W.ADD.setdefault(b["id"], []).append((ships, info))
            added += [s["name"] for s in ships]
            bt["shipments"] += ships              # только для проверки дублей в этом же запросе
            continue
        bt = ST.load_batch(pid, b["id"])
        new = W.merge_import(bt, ships, info)
        added += [s["name"] for s in new]
        if bt.get("phase") in ("done", "cancelled"):
            bt["phase"] = "partial"
        ST.save_batch(pid, bt)
    if added and not W.is_running(b["id"]) and bt.get("phase") != "await_slot":
        W.start(pid, b["id"])
    if not added:
        raise OzonError("; ".join(errors) or "Ничего не добавлено")
    return {"added": added, "errors": errors}


def api_batch_merge(b):
    """Товары несозданной поставки — в другую поставку этой партии (mode: keep | sum)."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") == "cancelling":
        raise OzonError("Сейчас отменяются заявки — дождитесь окончания")
    mode = "sum" if b.get("mode") == "sum" else "keep"
    W.check_redirectable(bt, str(b["key"]))
    W.MERGE.setdefault(b["id"], []).append((str(b["key"]), str(b["to"]), mode))
    if W.is_running(b["id"]):
        return {"queued": True}
    if bt.get("phase") in ("done", "cancelled"):
        bt["phase"] = "partial"
        ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": True}


def api_batch_relayout(b):
    """Свои коробки у поставки партии: layout {sku: [[коробок, шт], …]}. Если заявка уже создана —
    грузоместа в Озоне пересоздаются (а при другом количестве — меняется и состав заявки)."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") == "cancelling":
        raise OzonError("Сейчас отменяются заявки — дождитесь окончания")
    lay = _parse_layout(b.get("layout"))
    s = next((x for x in bt["shipments"] if W.skey(x) == str(b["key"]) and not x.get("cancelled")), None)
    if not s:
        raise OzonError("Поставка не найдена")
    if not lay:
        raise OzonError("В поставке не осталось ни одной коробки")
    units = sum(P.layout_total(v) for v in lay.values())
    if units > 5000:
        raise OzonError(f"{units} шт — Озон принимает не больше 5000 шт в одной поставке")
    prods = _new_products(bt, lay)
    W.RELAYOUT.setdefault(b["id"], []).append((str(b["key"]), lay, prods))
    if W.is_running(b["id"]):
        return {"queued": True}
    if bt.get("phase") in ("done", "cancelled"):
        bt["phase"] = "partial"
        ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": True}


def api_batch_swap(b):
    """Заменить товар во всей партии (6.13.0): old → new во всех её поставках, штуки и коробки те же.
    remove — не заменить, а убрать товар; поставки, где был только он, отменяются.
    keys — только эти поставки (повтор после отказа), recreate — где Озон не даёт изменить состав, отменить
    заявку и создать новую."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") in ("cancelling", "cancelled"):
        raise OzonError("Заявки этой партии отменены — менять товар негде")
    old, new = str(b.get("old") or "").strip(), str(b.get("new") or "").strip()
    if b.get("remove"):
        new = None
    elif not new.isdigit():
        raise OzonError("Выберите товар, на который заменить")
    if old == new:
        raise OzonError("Выбран тот же самый товар")
    keys = [str(k) for k in b.get("keys") or []] or None
    n = sum(1 for s in bt["shipments"] if W.swap_affects(s, old, keys))
    if not n:
        raise OzonError("Этого товара нет в поставках партии")
    if not new and not any(W.swap_items(s["items"], old, None) for s in bt["shipments"] if not s.get("cancelled")):
        raise OzonError("Других товаров в партии нет — чтобы убрать всё, нажмите «Отменить заявки»")
    W.SWAP.setdefault(b["id"], []).append({"old": old, "new": new, "prods": _new_products(bt, {new: 1}) if new else {}, "keys": keys,
                                           "recreate": bool(b.get("recreate"))})
    if W.is_running(b["id"]):
        return {"queued": True, "count": n}
    if bt.get("phase") in ("done", "error", "stopped"):
        bt["phase"] = "partial"
        ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": True, "count": n}


def _parse_layout(raw):
    """{sku: [[коробок, шт], …]} без пустых строк и товаров."""
    out = {}
    for k, v in (raw or {}).items():
        sku = str(k).strip()
        rows = [[int(n), int(q)] for n, q in v or [] if int(n) > 0 and int(q) > 0]
        if rows:
            if not sku.isdigit():
                raise OzonError(f"SKU «{sku}» — должны быть только цифры")
            out[sku] = rows
    return out


def _new_products(bt, lay):
    """Сведения о товарах раскладки, которых ещё нет в партии: из настроек магазина, иначе из Озона."""
    have = {p["sku"] for p in bt["products"]}
    new = [k for k in lay if k not in have]
    if not new:
        return {}
    prof = ST.get_profile()["products"]
    miss = [k for k in new if not (prof.get(k) or {}).get("offer_id")]
    found = lookup_products(miss) if miss else {}
    out, bad = {}, []
    for k in new:
        saved, f = prof.get(k) or {}, found.get(k) or {}
        offer = saved.get("offer_id") or f.get("offer_id")
        if not offer:
            bad.append(k)
            continue
        out[k] = {"offer_id": offer, "name": saved.get("name") or f.get("name") or k,
                  "short": saved.get("short") or "", "box_size": saved.get("box_size")}
    if bad:
        raise OzonError("Озон не нашёл товары с SKU: " + ", ".join(bad))
    return out


def api_batch_new_supply(b):
    """Новая поставка в партию: кластер + товары по коробкам. Программа создаёт заявку (таймслот — как у партии
    или ближайший к нему; или без таймслота), грузоместа и этикетки, как у остальных поставок партии."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") in ("cancelling", "cancelled"):
        raise OzonError("Партия отменена — добавлять в неё нельзя")
    if bt.get("phase") in ("new", "drafts", "await_slot"):
        raise OzonError("Партия ещё не создала заявки — сначала дождитесь выбора таймслота")
    cid = str(b.get("cluster_id") or "").strip()
    if not cid:
        raise OzonError("Выберите кластер")
    name = (b.get("name") or b.get("cluster_name") or cid).strip()
    lay = _parse_layout(b.get("layout"))
    if not lay:
        raise OzonError("Добавьте хотя бы один товар")
    items = {k: P.layout_total(v) for k, v in lay.items()}
    if sum(items.values()) > 5000:
        raise OzonError(f"{name}: {sum(items.values())} шт — Озон принимает не больше 5000 шт в одной поставке")
    prods = _new_products(bt, lay)
    boxes, n = [], 0
    for sku, rows in lay.items():
        for q in P.layout_boxes(rows):
            n += 1
            boxes.append({"key": f"n{n:03d}-{sku}-{q}", "sku": sku, "qty": int(q)})
    s = {"cluster_id": cid, "name": name, "cluster_name": b.get("cluster_name") or name, "items": items,
         "boxes": boxes, "status": "new", "error": None, "warn": [], "added": True,
         "want_noslot": bool(b.get("noslot")) or bt.get("mode") == "none"}
    W.NEWSUP.setdefault(b["id"], []).append((s, prods))
    if W.is_running(b["id"]):
        return {"queued": True}
    if bt.get("phase") in ("done", "cancelled", "error", "stopped"):
        bt["phase"] = "partial"
        ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": True}


# ------------------------------------------------------------------ расчёт по спросу (база ozon_data)
def api_demand_status(_):
    """Для «Настроек»: где база «Статистики Ozon», какие в ней магазины, какой выбран, правила и их журнал."""
    import demand as DM
    p = ST.get_profile()
    path = DM.db_path(p)
    out = {"path": path, "ok": False, "shops": [], "shop": None, "error": None,
           "rules": DM.merged_rules(p.get("calc_rules")), "defaults": DM.DEFAULT_RULES, "help": DM.RULES_HELP,
           "log": (p.get("calc_rules_log") or [])[-30:][::-1]}
    try:
        out["shop"], out["shops"] = DM.pick_shop(path, p)
        out["ok"] = True
    except DM.DemandError as e:
        out["error"] = str(e)
        try:
            out["shops"] = DM.shops_of(path)
        except DM.DemandError:
            pass
    return out


def api_demand_settings(b):
    """Сохранить: путь к базе, магазин ozon_data и/или правила расчёта (с записью в журнал «что и почему»)."""
    import demand as DM
    p = ST.get_profile()
    if "path" in b:
        p["ozon_data_db"] = str(b.get("path") or "").strip()
    if "shop" in b:
        p["ozon_data_shop"] = str(b.get("shop") or "")
    if "rules" in b:
        try:
            new = DM.check_rules(b["rules"])
        except DM.DemandError as e:
            raise OzonError(str(e))
        old = DM.merged_rules(p.get("calc_rules"))
        diff = [k for k in new if new[k] != old.get(k)]
        if diff:
            why = str(b.get("why") or "").strip()[:300]
            p.setdefault("calc_rules_log", []).append({
                "at": time.strftime("%d.%m.%Y %H:%M"), "keys": diff, "why": why,
                "before": {k: old.get(k) for k in diff}, "after": {k: new[k] for k in diff}})
            p["calc_rules_log"] = p["calc_rules_log"][-200:]
        p["calc_rules"] = {k: v for k, v in new.items() if v != DM.DEFAULT_RULES[k]}
    ST.save_profile(p)
    return api_demand_status({})


def _demand_log(kind, r):
    """Журнал расчётов (data/demand_log.jsonl): какие данные и правила взяты, что получилось."""
    try:
        path = os.path.join(ST.DATA, "demand_log.jsonl")
        if os.path.isfile(path) and os.path.getsize(path) > 5_000_000:
            os.replace(path, path + ".1")
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "shop": r.get("shop"),
               "window": r.get("window"), "rules": r.get("rules"), "skip": r.get("skip"), "blocked": r.get("blocked"),
               "refs": [x.get("key") for x in r.get("refs") or []],
               "products": [{"sku": p.get("sku"), "qty": sum((p.get("send") or {}).values()), "send": p.get("send"),
                             "stock_date": p.get("stock_date"), "days_used": p.get("days_used"),
                             "partial_days": p.get("partial_days"), "demand_total": p.get("demand_total")}
                            for p in r.get("products") or []],
               "uplift_estimate": r.get("uplift_estimate"), "warnings": r.get("warnings")}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return r


def api_demand_plan(b):
    """Рассчитать распределение формы «Новая поставка» по спросу."""
    import demand as DM
    try:
        return _demand_log("demand", DM.plan(ST.get_profile(), b.get("products") or [], b.get("clusters") or [],
                                             rules=b.get("rules"), skip=b.get("skip"),
                                             undated=b.get("undated") or None))
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_demand_groups(b):
    """Группы SKU (прошлые партии) из «Статистики Ozon» — образцы для режима «Новая партия»."""
    import newbatch as NB
    try:
        return NB.groups(ST.get_profile(), with_empty=bool(b.get("with_empty")))
    except NB.DM.DemandError as e:
        raise OzonError(str(e))


def _plan_inbound(pid, today):
    """Поставки этой программы (заявки с датой сдачи) за последние 14 дней и вперёд: [{date, sku, qty, what}]."""
    out = []
    since = (today - timedelta(days=14)).isoformat()
    for bt in ST.list_batches(pid):
        for s in bt.get("shipments") or []:
            if s.get("cancelled") or not s.get("order_id"):
                continue
            slot = s.get("slot")
            day = str((slot[0] if isinstance(slot, (list, tuple)) else slot) or "")[:10]
            if not day or day < since:
                continue
            for sku, q in (s.get("items") or {}).items():
                if int(q or 0) > 0:
                    out.append({"date": day, "sku": str(sku), "qty": int(q), "what": s.get("name") or "",
                                "batch": batch_name(bt), "order_id": s.get("order_id"),
                                "cluster_id": s.get("cluster_id")})
    return out


# ---------------- Планирование: расчёт в фоне, сохранённый результат, полоса прогресса
PLAN_MINUTE = 40   # сам считает каждый час в :40 — «Статистика Ozon» начинает сбор в :00 и к этому времени успевает
PLAN_JOB = {"running": False, "done": 0.0, "profiles": [], "what": "", "started": None, "finished": None,
            "error": None}
PLAN_LOCK = threading.Lock()
PLAN_AGAIN = {}          # просили пересчитать, пока шёл другой расчёт: {id магазина: зачем} — посчитать сразу после


def _msk_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)


def _plan_file(pid):
    return os.path.join(ST.DATA, "plan", f"{pid}.json")


PLAN_READ = {}           # {id магазина: (время и размер файла, расчёт)}: расписание и бот смотрят его каждую минуту


def _plan_cached(pid):
    """Сохранённый расчёт магазина; файл не менялся — из памяти. Результат не менять на месте."""
    try:
        st = os.stat(_plan_file(pid))
        sig, hit = (st.st_mtime_ns, st.st_size, st.st_ino), PLAN_READ.get(pid)
        if hit and hit[0] == sig:
            return hit[1]
        with open(_plan_file(pid), "r", encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, ValueError):
        PLAN_READ.pop(pid, None)
        return None
    PLAN_READ[pid] = (sig, res)
    return res


def _plan_one(p, today, progress=None):
    """Планирование одного магазина «Поставок» → {today, computed_at, shops: [sp], todo}."""
    import demand as DM
    import planning as PL
    try:
        path = DM.db_path(p)
        DM.pick_shop(path, p)
        sp = PL.shop_plan(p, None, p.get("plan_manual") or {}, _plan_inbound(p["id"], today), today=today,
                          path=path, progress=progress)
    except DM.DemandError as e:
        sp = {"profile_id": p["id"], "profile": p.get("name"), "error": str(e), "items": []}
    for it in sp.get("items", []):                   # функции прогноза не сохраняются
        for k in [k for k, v in it.items() if callable(v)]:
            it.pop(k)
    return {"today": today.isoformat(), "computed_at": _msk_now().strftime("%Y-%m-%d %H:%M"), "shops": [sp],
            "todo": PL.todo([sp] if not sp.get("error") else [], today)}


def _plan_sig(p, today):
    """Отпечаток всего, от чего зависит расчёт: база «Статистики Ozon» (время и размер файла и его журнала -wal),
    настройки и ручные записи магазина, поставки этой программы, день, версия. Не изменился — считать заново незачем."""
    import hashlib
    import demand as DM
    path = DM.db_path(p)
    files = []
    for f in (path, path + "-wal"):
        try:
            st = os.stat(f)
            files.append([st.st_mtime_ns, st.st_size])
        except OSError:
            files.append(None)
    keep = {k: p.get(k) for k in ("calc_rules", "plan_manual", "products", "ozon_data_db", "ozon_data_shop",
                                   "client_id", "plan_lines", "plan_line_rules", "plan_hidden")}
    raw = json.dumps([VERSION, today.isoformat(), path, files, keep, _plan_inbound(p["id"], today)],
                     sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _plan_job(pids, why):
    """Считает «Планирование» магазинов pids по очереди, результат — в DATA/plan/<id>.json."""
    try:
        profs = [p for p in ST.load_profiles()["profiles"] if p["id"] in pids]
        today = _msk_now().date()
        for i, p in enumerate(profs):
            PLAN_JOB["what"] = p.get("name") or ""

            def prog(done, total, i=i):
                PLAN_JOB["done"] = (i + (done / total if total else 1)) / len(profs)
            try:
                sig = _plan_sig(p, today)
                old = _plan_cached(p["id"])
                if old and old.get("sig") == sig and not old["shops"][0].get("error"):
                    res = dict(old, computed_at=_msk_now().strftime("%Y-%m-%d %H:%M"), same=True)  # данные те же
                else:
                    res = dict(_plan_one(p, today, prog), sig=sig, same=False)
            except Exception as e:                   # один магазин не должен ронять остальные
                traceback.print_exc()
                res = {"today": today.isoformat(), "computed_at": _msk_now().strftime("%Y-%m-%d %H:%M"), "todo": [],
                       "shops": [{"profile_id": p["id"], "profile": p.get("name"), "items": [],
                                  "error": f"Ошибка расчёта: {e}"}]}
            res["why"] = why
            ST._write(_plan_file(p["id"]), res)
            PLAN_JOB["done"] = (i + 1) / len(profs)
    except Exception as e:
        traceback.print_exc()
        PLAN_JOB["error"] = str(e)
    finally:
        with PLAN_LOCK:                          # просили ещё во время расчёта — сразу следующий, без паузы
            again = dict(PLAN_AGAIN)
            PLAN_AGAIN.clear()
            if again:
                PLAN_JOB.update(done=0.0, profiles=list(again), what="", error=None, t0=time.time(),
                                started=_msk_now().strftime("%Y-%m-%d %H:%M"), finished=None)
            else:
                PLAN_JOB.update(running=False, finished=_msk_now().strftime("%Y-%m-%d %H:%M"))
        if again:
            threading.Thread(target=_plan_job, args=(list(again), next(iter(again.values()))), daemon=True,
                             name="plan").start()


def start_plan_job(pids, why, queue=True):
    """Запускает расчёт в фоне. Уже идёт — с queue магазины посчитаются сразу после него (изменили настройки или
    скрыли товар во время расчёта). → True, если запущен."""
    with PLAN_LOCK:
        if not pids:
            return False
        if PLAN_JOB["running"]:
            for pid in (pids if queue else []):
                PLAN_AGAIN.setdefault(pid, why)
            return False
        PLAN_JOB.update(running=True, done=0.0, profiles=list(pids), what="", error=None, t0=time.time(),
                        started=_msk_now().strftime("%Y-%m-%d %H:%M"), finished=None)
    threading.Thread(target=_plan_job, args=(list(pids), why), daemon=True, name="plan").start()
    return True


def _plan_last_slot(now):
    """Последнее время по расписанию (каждый час в PLAN_MINUTE, МСК), которое уже наступило: «ГГГГ-ММ-ДД ЧЧ:ММ»."""
    t = now.replace(minute=PLAN_MINUTE, second=0, microsecond=0)
    if t > now:
        t -= timedelta(hours=1)
    return t.strftime("%Y-%m-%d %H:%M")


def plan_tick():
    """Раз в минуту: магазины, у которых расчёт старше последнего времени по расписанию (или его нет), — пересчитать.
    Так и после перезапуска программы недостающий расчёт делается сам."""
    slot = _plan_last_slot(_msk_now())
    stale = [p["id"] for p in ST.load_profiles()["profiles"]
             if (_plan_cached(p["id"]) or {}).get("computed_at", "") < slot]
    if stale:
        start_plan_job(stale, "по расписанию", queue=False)


def start_plan_watch(every=60):
    def loop():
        time.sleep(5)
        while not W.SHUTTING_DOWN.is_set():
            try:
                plan_tick()
            except Exception:
                traceback.print_exc()
            W.SHUTTING_DOWN.wait(every)
    threading.Thread(target=loop, daemon=True, name="plan-watch").start()


def _plan_status():
    el = time.time() - PLAN_JOB["t0"] if PLAN_JOB.get("running") and PLAN_JOB.get("t0") else None
    return dict(PLAN_JOB, done=round(PLAN_JOB["done"] * 100, 1), elapsed=el, minute=PLAN_MINUTE)


def api_plan_overview(b):
    """Планирование магазина, выбранного сверху: сохранённый результат + идёт ли расчёт (полоса прогресса).
    Результата ещё нет — расчёт запускается."""
    cur = ST.get_profile()
    res = _plan_cached(cur["id"])
    if res is None:                  # идёт расчёт другого магазина — этот посчитается сразу после него
        start_plan_job([cur["id"]], "первый расчёт")
    return {"plan": res, "job": _plan_status(), "profile_id": cur["id"]}


def api_plan_run(b):
    """«Пересчитать» — сейчас, только выбранный магазин."""
    cur = ST.get_profile()
    started = start_plan_job([cur["id"]], "вручную")
    return {"started": started, "job": _plan_status()}


def api_plan_lines(b):
    """Настройки → Планирование → «Линейки»: шаблоны и все группы SKU магазина с линейкой."""
    import demand as DM
    import planning as PL
    try:
        return PL.line_settings(ST.get_profile())
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_plan_lines_save(b):
    """Сохранить шаблоны линеек (пусто — по умолчанию) и выбор линейки у групп ({группа: micro|usb|pb|""};
    None — снова по шаблону). Затем пересчёт планирования."""
    import demand as DM
    import planning as PL
    p = ST.get_profile()
    if "rules" in b:
        rules = {k: str(v or "").strip() for k, v in (b.get("rules") or {}).items() if k in PL.LINE_TITLE}
        try:
            PL.check_line_rules({k: v for k, v in rules.items() if v})
        except DM.DemandError as e:
            raise OzonError(str(e))
        p["plan_line_rules"] = {k: v for k, v in rules.items() if v and v != PL.DEFAULT_LINE_RULES[k]}
    if "manual" in b:
        m = dict(p.get("plan_lines") or {})
        for k, v in (b.get("manual") or {}).items():
            if v is None:
                m.pop(k, None)
            elif v in PL.LINE_TITLE or v == "":
                m[k] = v
        p["plan_lines"] = m
    ST.save_profile(p)
    start_plan_job([p["id"]], "линейки изменены")
    return api_plan_lines({})


PRICES_MAX_AGE = 90      # мин: вкладка «Цены» открывается по уже собранному за последний час, не дожидаясь сбора


def api_prices_overview(b):
    """Вкладка «Цены»: партии и расчёт выбранной (key). fresh — если данные «Статистики Ozon» старше 90 минут
    (она сама собирает их каждый час), сначала попросить свежие заказы, остатки и цены; force — кнопка «Обновить»:
    не старше 10 минут; changed — цены только что меняли, просим всё. report — отчёт с оплатой покупателя: ещё собирается — страница
    дождётся его (/api/prices/report) и пересчитает. Цены в Озоне не меняются."""
    import demand as DM
    import pricing as PC
    p = ST.get_profile()
    try:
        err, info = None, {}
        if b.get("fresh") and not p.get("demo"):
            err = PC.ask_fresh(p, max_age=0 if b.get("changed") else 10 if b.get("force") else PRICES_MAX_AGE, skus=PC.batch_skus(p, b.get("key") or None), info=info)
        return dict(PC.overview(p, b.get("key") or None), fresh_error=err, report=info.get("report"), profile_id=p["id"])
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_prices_apply(b):
    """«Применить»: {key, items: [{id, from, to}]} — отмеченные цены в Озон через «Характеристики» (после подтверждения)."""
    import demand as DM
    import pricing as PC
    try:
        return PC.apply_prices(ST.get_profile(), str(b.get("key") or ""), b.get("items"))
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_prices_report(b):
    import pricing as PC
    return {"report": PC.report_state(ST.get_profile())}


def api_prices_set(b):
    """Дата окончания, допустимый остаток, себестоимость, режимы объёмов — сохранить и сразу пересчитать."""
    import demand as DM
    import pricing as PC
    p = ST.get_profile()
    key = str(b.get("key") or "")
    if not key:
        raise OzonError("Не выбрана партия")
    try:
        PC.save_set(p["id"], key, b.get("set") or {}, PC.clock_of(p),
                    PC._dt(b["end_now"]) if b.get("end_now") else None)
        return dict(PC.overview(p, key), profile_id=p["id"])
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_plan_status(b):
    return {"job": _plan_status()}


def api_plan_manual(b):
    """Планирование: следующая поставка / партия вручную (дата, шт, заметка); пустая дата — убрать."""
    d = ST.load_profiles()
    p = next((x for x in d["profiles"] if x["id"] == b.get("profile_id")), None)
    if not p or not b.get("key"):
        raise OzonError("Не найден магазин или товар")
    m = dict(p.get("plan_manual") or {})
    day = str(b.get("date") or "").strip()
    if day:
        try:
            date.fromisoformat(day)
        except ValueError:
            raise OzonError("Дата — ГГГГ-ММ-ДД")
        try:
            qty = int(b.get("qty") or 0)
        except (TypeError, ValueError):
            raise OzonError("Количество — целое число")
        m[b["key"]] = {"date": day, "qty": max(0, qty), "note": str(b.get("note") or "")[:200],
                       "cluster": str(b.get("cluster") or "") or None}
    else:
        m.pop(b["key"], None)
    p["plan_manual"] = m
    ST.save_profile(p)
    return {"ok": True, "plan_manual": m}


def api_plan_hide(b):
    """Планирование: «Убрать из планирования» (hide=true) / «Вернуть» (hide=false) строку по ключу «s:SKU» или
    «g:группа». Хранится в магазине (plan_hidden) — переживает пересчёт и перезапуск; история товара и образцы для
    «Новой партии» не меняются. После — пересчёт."""
    d = ST.load_profiles()
    p = next((x for x in d["profiles"] if x["id"] == b.get("profile_id")), None)
    key = str(b.get("key") or "")
    if not p or not re.match(r"^[sg]:.+", key):
        raise OzonError("Не найден магазин или товар")
    h = dict(p.get("plan_hidden") or {})
    if b.get("hide", True):
        h[key] = {"at": date.today().isoformat(), "title": str(b.get("title") or "")[:120]}
    else:
        h.pop(key, None)
    p["plan_hidden"] = h
    ST.save_profile(p)
    start_plan_job([p["id"]], "скрытие")
    return {"ok": True, "plan_hidden": h}


def api_demand_top(b):
    """Самые продаваемые SKU за последние 30 дней без карт памяти и флешек — подсказка в поле SKU шага 1."""
    import newbatch as NB
    try:
        return NB.top_skus(ST.get_profile(), days=int(b.get("days") or 30))
    except NB.DM.DemandError as e:
        raise OzonError(str(e))


def api_demand_bind(b):
    """Привязать SKU к черновику: b.variants — объёмы черновика, b.group — ключ группы SKU «Статистики Ozon»."""
    import newbatch as NB
    try:
        gs = NB.groups(ST.get_profile(), with_empty=True)["groups"]
    except NB.DM.DemandError as e:
        raise OzonError(str(e))
    g = next((x for x in gs if x["key"] == b.get("group")), None)
    if not g:
        raise OzonError("Группа не найдена в «Статистике Ozon»")
    return dict(NB.bind_group(b.get("variants") or [], g["items"]), group=g["key"], name=g["name"])


def api_demand_newplan(b):
    """Режим «Новая партия»: сколько каких объёмов и куда — по прошлым партиям."""
    import newbatch as NB
    try:
        return _demand_log("newbatch", NB.plan(ST.get_profile(), b.get("products") or [], b.get("clusters") or [],
                                               b.get("refs") or [], skip=b.get("skip"), total=b.get("total"),
                                               share_refs=b.get("share_refs"), size_refs=b.get("size_refs"),
                                               days=b.get("days"), kind=b.get("kind")))
    except NB.DM.DemandError as e:
        raise OzonError(str(e))


def _draft_info(d):
    data = d.get("data") or {}
    prods = [p for p in data.get("products") or [] if p.get("sku")]
    return {"id": d["id"], "title": d.get("title"), "created": d.get("created"), "updated": d.get("updated"),
            "products": [p.get("short") or p.get("name") or p.get("sku") for p in prods],
            "units": sum(int(p.get("qty") or 0) for p in prods),
            "days": data.get("nb_days") or data.get("nb_days_used"), "kind": data.get("nb_kind"),
            "no_sku": sum(1 for p in prods if str(p.get("sku")).startswith("~")),
            "clusters": len(data.get("rows") or [])}


def api_drafts(b):
    """Черновики «Новой поставки», сохранённые на сервере (видны с любого устройства)."""
    return {"drafts": [_draft_info(d) for d in ST.list_drafts(ST.get_profile()["id"])]}


def api_draft_save(b):
    d = ST.save_draft(ST.get_profile()["id"], {"id": b.get("id"), "title": b.get("title"), "data": b.get("data")})
    return _draft_info(d)


def api_draft_load(b):
    d = ST.load_draft(ST.get_profile()["id"], b.get("id"))
    if not d:
        raise OzonError("Черновик не найден — возможно, его удалили")
    return {"draft": d}


def api_draft_delete(b):
    ST.delete_draft(ST.get_profile()["id"], b.get("id"))
    return {"ok": True}


def recent_cards(limit=400):
    """Последние созданные карточки магазина: [{sku, name, offer_id, created}] (новые — с большим product_id)."""
    c = client()
    ids, last = [], ""
    for pg in range(30):
        PR.report(min(pg, 3), 10, f"Список карточек в Озоне: {len(ids)}")
        r = (c.post("/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": last, "limit": 1000})
             .get("result") or {})
        part = [int(x["product_id"]) for x in r.get("items") or [] if x.get("product_id")]
        ids += part
        last = r.get("last_id") or ""
        if len(part) < 1000 or not last:
            break
    ids = sorted(set(ids), reverse=True)[:limit]
    out = []
    for i in range(0, len(ids), INFO_MAX):
        PR.report(4 + 6 * i / max(len(ids), 1), 10, f"Названия и даты карточек: {i} из {len(ids)}")
        r = c.post("/v3/product/info/list", {"product_id": ids[i:i + INFO_MAX]})
        for it in r.get("items") or []:
            sku = it.get("sku") or next((x.get("sku") for x in it.get("sources") or [] if x.get("sku")), None)
            if sku:
                out.append({"sku": str(sku), "name": it.get("name") or "", "offer_id": it.get("offer_id"),
                            "created": str(it.get("created_at") or "")[:10]})
    return out


OFFERS_CACHE = {}          # {id магазина: (время, [(product_id, offer_id)])} — список карточек Озона для поиска по артикулу
OFFERS_TTL = 600


def _ozon_offers(pid):
    """Все карточки магазина в Озоне: [(product_id, offer_id)] — кэш на 10 минут (поиск по артикулу при вводе)."""
    hit = OFFERS_CACHE.get(pid)
    if hit and time.time() - hit[0] < OFFERS_TTL:
        return hit[1]
    c = client()
    out, last = [], ""
    for _ in range(30):
        r = (c.post("/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": last, "limit": 1000})
             .get("result") or {})
        part = [(int(x["product_id"]), str(x.get("offer_id") or "")) for x in r.get("items") or [] if x.get("product_id")]
        out += part
        last = r.get("last_id") or ""
        if len(part) < 1000 or not last:
            break
    OFFERS_CACHE[pid] = (time.time(), out)
    return out


def _db_products(profile, q, limit=60):
    """Справочник товаров «Статистики Ozon» (dim_product): совпадение q в артикуле, названии или SKU."""
    import demand as DM
    try:
        path = DM.db_path(profile)
        shop, _ = DM.pick_shop(path, profile)
        c = DM.connect(path)
    except Exception:
        return []
    try:
        if not DM._columns(c, "dim_product") >= {"sku", "name", "offer_id"}:
            return []
        rows = c.execute("SELECT sku, name, offer_id FROM dim_product WHERE shop = ? AND sku IS NOT NULL",
                         (shop,)).fetchall()
    except Exception:
        return []
    finally:
        c.close()
    low = lambda v: str(v or "").lower().replace("ё", "е")      # LOWER в SQLite не знает кириллицы
    hit = [r for r in rows if q in low(r[2]) or q in low(r[1]) or q in str(r[0])]
    return [{"sku": str(s), "name": n or "", "offer_id": o or ""} for s, n, o in hit[:limit]]


def _search_rank(x, q):
    o, n = str(x.get("offer_id") or "").lower(), str(x.get("name") or "").lower()
    if o == q or x["sku"] == q:
        return 0
    if o.startswith(q) or x["sku"].startswith(q):
        return 1
    if q in o:
        return 2
    return 3


def search_products(profile, q, limit=15, ozon=True):
    """Товары магазина по артикулу продавца (offer_id), названию или SKU: [{sku, name, offer_id}].
    Ищет в товарах магазина программы, в справочнике «Статистики Ozon» и в Озоне (если доступен)."""
    q = str(q or "").strip().lower().replace("ё", "е")
    if len(q) < 2:
        return []
    found = {}
    def add(x):
        if x.get("sku") and str(x["sku"]) not in found:
            found[str(x["sku"])] = {"sku": str(x["sku"]), "name": x.get("name") or "", "offer_id": x.get("offer_id") or ""}
    for sku, v in ((profile or {}).get("products") or {}).items():
        o, n = str(v.get("offer_id") or "").lower(), str(v.get("name") or "").lower().replace("ё", "е")
        if q in o or q in n or q in str(sku):
            add({"sku": sku, "name": v.get("name"), "offer_id": v.get("offer_id")})
    for x in _db_products(profile, q):
        add(x)
    if ozon:
        try:
            known = {x["offer_id"].lower() for x in found.values()}
            ids = [i for i, o in _ozon_offers((profile or {}).get("id")) if q in o.lower() and o.lower() not in known]
            ids.sort(key=lambda i: -i)                         # свежие карточки — первыми
            if ids[:20]:
                r = client().post("/v3/product/info/list", {"product_id": ids[:20]})
                for it in r.get("items") or []:
                    sku = it.get("sku") or next((s.get("sku") for s in it.get("sources") or [] if s.get("sku")), None)
                    if sku:
                        add({"sku": sku, "name": it.get("name"), "offer_id": it.get("offer_id")})
        except Exception:
            pass                                               # нет связи с Озоном — что нашлось локально
    return sorted(found.values(), key=lambda x: (_search_rank(x, q), x["offer_id"].lower(), x["sku"]))[:limit]


def api_product_search(b):
    """Поле SKU шага 1: поиск товара по артикулу продавца (или названию) — подсказки и подстановка SKU."""
    return {"items": search_products(ST.get_profile(), b.get("q"), ozon=b.get("ozon", True) is not False)}


def _tokens(name):
    import newbatch as NB
    s = NB.VOL.sub(" ", str(name or "").lower().replace("ё", "е"))
    return {w for w in re.findall(r"[0-9a-zа-я]+", s) if len(w) > 1}


def api_find_new(b):
    """Найти SKU новых карточек по объёмам: b.variants — ["64 ГБ", …], b.hint — название модели из образцов,
    b.exclude — SKU, которые уже в форме. Карточки одного дня создания = одна партия; лучшая — где больше
    нужных объёмов и название ближе к образцу."""
    import newbatch as NB
    want = [v for v in b.get("variants") or [] if v]
    same = lambda a, v: a == (NB.variant(v) or v)          # «2048 ГБ» = «2 ТБ»
    exclude = {str(x) for x in b.get("exclude") or []}
    hint = _tokens(b.get("hint"))
    cards = [x for x in recent_cards() if x["sku"] not in exclude and NB.variant(x["name"])]
    for x in cards:
        x["variant"] = NB.variant(x["name"])
        t = _tokens(x["name"])
        x["sim"] = round(len(t & hint) / len(hint), 2) if hint else 0
    by_day = {}
    for x in cards:
        by_day.setdefault(x["created"], []).append(x)
    def score(day):
        xs = by_day[day]
        have = {v for v in want if any(same(x["variant"], v) for x in xs)}
        return (len(have), max((x["sim"] for x in xs), default=0), day)
    best = max(by_day, key=score) if by_day else None
    pick = {}
    if best and score(best)[0]:
        for v in want:
            xs = sorted((x for x in by_day[best] if same(x["variant"], v)), key=lambda x: -x["sim"])
            if xs:
                pick[v] = xs[0]["sku"]
    options = {v: sorted((x for x in cards if same(x["variant"], v)), key=lambda x: (x["created"], x["sim"]),
                         reverse=True)[:15] for v in want}
    return {"pick": pick, "options": options, "day": best}


def latest_kind_cards(kind, cards):
    """Последние созданные карточки вида kind (card / flash) с объёмом в названии: карточки самого свежего дня
    создания = новая партия; по объёму — одна (с большим SKU), по возрастанию объёма."""
    import newbatch as NB
    xs = [dict(x, variant=NB.variant(x["name"])) for x in cards if NB.kind_of(x["name"]) == kind]
    xs = [x for x in xs if x["variant"] and x.get("created")]
    if not xs:
        return {"day": None, "cards": []}
    day = max(x["created"] for x in xs)
    by_v = {}
    for x in sorted((x for x in xs if x["created"] == day), key=lambda x: int(x["sku"])):
        by_v[x["variant"]] = x
    return {"day": day, "cards": sorted(by_v.values(), key=lambda x: NB.vol_gb(x["variant"]) or 0)}


def api_latest_kind(b):
    """«Новая партия»: последние созданные карточки выбранного вида (карты памяти / флешки) — предложить
    поставку с ними. Ищет в Озоне; без связи — в справочнике товаров «Статистики Ozon» (dim_product)."""
    kind = b.get("kind")
    try:
        cards = recent_cards()
    except Exception:                       # Озон недоступен — справочник товаров «Статистики Ozon»
        cards = db_recent_cards()
    r = latest_kind_cards(kind, cards)
    have = {str(s) for s in b.get("exclude") or []}
    r["cards"] = [x for x in r["cards"] if x["sku"] not in have]
    return r


# ------------------------------------------------------------------ «Создать карточки и поставку» (4.2.0)
def api_newcards_start(b):
    """Форма с временными SKU → «Характеристики Ozon» создают карточки, после модерации — поставка сама (newcards.py)."""
    p = ST.get_profile()
    body = b.get("body") or {}
    if not p.get("dropoff") and not body.get("dropoff"):
        raise OzonError("Выберите точку отгрузки")
    kind = b.get("kind") or "card"
    like = []
    if not p.get("demo"):
        try:
            cards = recent_cards()
        except OzonError:
            cards = db_recent_cards()
        like = [x["sku"] for x in latest_kind_cards(kind, cards)["cards"]]
    return NC.view(NC.start(p, body, kind, like))


def api_newcards_list(_):
    return {"items": [NC.view(r) for r in NC.all_of(ST.get_profile()["id"])[:30]]}


def api_newcards_action(b):
    return NC.view(NC.action(ST.get_profile()["id"], b.get("id"), b.get("act")))


def db_recent_cards(limit=400):
    import demand as DM
    p = ST.get_profile()
    try:
        path = DM.db_path(p)
        shop, _ = DM.pick_shop(path, p)
        c = DM.connect(path)
    except DM.DemandError:
        return []
    try:
        if not DM._columns(c, "dim_product") >= {"sku", "name", "created_at"}:
            return []
        rows = c.execute("SELECT sku, name, offer_id, created_at FROM dim_product WHERE shop = ? AND sku IS NOT NULL "
                         "ORDER BY created_at DESC LIMIT ?", (shop, limit)).fetchall()
    except Exception:
        return []
    finally:
        c.close()
    return [{"sku": str(s), "name": n or "", "offer_id": o, "created": str(cr or "")[:10]} for s, n, o, cr in rows]


# Расчёты, которые страница может запустить в фоне со шкалой ({"_job": 1} в теле запроса) — progress.py
JOBABLE = {"/api/demand/plan": "Расчёт по спросу", "/api/demand/newplan": "Расчёт новой партии",
           "/api/demand/recommend": "Рекомендации по спросу", "/api/products/find_new": "Поиск SKU в Озоне",
           "/api/products/latest_kind": "Последние карточки в Озоне", "/api/batch/recommend": "Рекомендация кластера",
           "/api/demand/groups": "Группы SKU из «Статистики Ozon»", "/api/batch/add_supply": "Поставки из Озона",
           "/api/batch/check_labels": "Проверка этикеток", "/api/plan/lines": "Линейки из «Статистики Ozon»",
           "/api/legacy/find": "Поиск старых настроек", "/api/prices/overview": "Свежие данные и расчёт цен",
           "/api/prices/apply": "Меняю цены в Озоне"}


def api_job_status(b):
    return PR.status(b.get("job"))


def api_demand_recommend(b):
    """Шаг 1: рекомендованное количество по SKU на N дней (N — по категории товара, Настройки)."""
    import demand as DM
    try:
        return {"items": DM.recommend(ST.get_profile(), b.get("products") or [], b.get("clusters") or [])}
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_demand_categories(_):
    """Настройки: категории товаров магазина (тип Озона из «Статистики Ozon») для дней рекомендации."""
    import demand as DM
    try:
        return {"categories": DM.categories(ST.get_profile())}
    except DM.DemandError as e:
        raise OzonError(str(e))


def api_batch_limit(b):
    """Озон пускает в кластер не всё: создать поставку на сколько пускает. labels: "new" — штрихкоды по
    новому составу, "plan" — штрихкоды на всё запланированное (грузоместа — всегда по заявке)."""
    pid = ST.get_profile()["id"]
    labels = "plan" if b.get("labels") == "plan" else "new"
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Нет такой партии")
    if bt.get("phase") == "cancelling":
        raise OzonError("Сейчас отменяются заявки — дождитесь окончания")
    if W.is_running(b["id"]):
        W.LIMIT.setdefault(b["id"], []).append((str(b["key"]), labels))
        return {"queued": True}
    W.apply_limit(bt, str(b["key"]), labels)
    if bt.get("phase") in ("done", "cancelled"):
        bt["phase"] = "partial"
    ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": True}


def api_batch_retry(b):
    """Ещё раз попробовать создать заявку в тот же кластер."""
    return _redo_shipment(b["id"], b["key"], None, None, True)


def api_batch_retry_all(b):
    """«Повторить все»: ещё раз создать заявки во всех кластерах, которые Озон не принял."""
    pid = ST.get_profile()["id"]
    bid = b["id"]
    bt = ST.load_batch(pid, bid)
    if not bt:
        raise OzonError("Партия не найдена")
    if bt.get("phase") == "cancelling":
        raise OzonError("Сейчас отменяются заявки — дождитесь окончания")
    keys = [W.skey(s) for s in bt["shipments"] if W.replaceable(s)]
    if W.is_running(bid):
        have = {x[0] for x in W.REPLACE.get(bid, [])}
        keys = [k for k in keys if k not in have]
        if not keys:
            raise OzonError("Все несозданные кластеры уже ждут очереди")
        W.REPLACE.setdefault(bid, []).extend((k, None, None, True) for k in keys)
        return {"queued": True, "count": len(keys)}
    if not keys:
        raise OzonError("Несозданных кластеров нет")
    for k in keys:
        W.apply_replacement(bt, k, None, None, True)
    if bt.get("phase") in ("done", "cancelled"):
        bt["phase"] = "partial"
    ST.save_batch(pid, bt)
    W.start(pid, bid)
    return {"started": True, "count": len(keys)}


def _redo_shipment(bid, key, cid, name, retry):
    pid = ST.get_profile()["id"]
    if W.is_running(bid):
        bt = ST.load_batch(pid, bid)
        if bt.get("phase") == "cancelling":
            raise OzonError("Сейчас отменяются заявки — дождитесь окончания")
        if any(x[0] == key for x in W.REPLACE.get(bid, [])):
            return {"queued": True}              # уже ждёт очереди — второй раз не ставим
        W.check_redirectable(bt, key)            # можно и пока создаётся (4.6.0), но не когда заявка уже уходит
        W.REPLACE.setdefault(bid, []).append((key, cid, name, retry))
        return {"queued": True}
    bt = ST.load_batch(pid, bid)
    W.check_redirectable(bt, key)
    W.apply_replacement(bt, key, cid, name, retry)
    if bt.get("phase") in ("done", "cancelled"):
        bt["phase"] = "partial"
    ST.save_batch(pid, bt)
    W.start(pid, bid)
    return {"started": True}


def api_reprint(b):
    pid = ST.get_profile()["id"]
    bid = b["id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", bid) or W.is_running(bid):
        raise OzonError("Дождитесь окончания создания поставок")
    batch = ST.load_batch(pid, bid)
    if not batch or batch.get("phase") in ("cancelling", "cancelled"):
        raise OzonError("Партия недоступна")
    index, pages = L.reprint_index(batch, ST.batch_dir(pid, bid))
    if "ids" not in b:
        return index
    try:
        data = L.reprint_pdf(index, pages, b.get("revision"), b["ids"])
    except ValueError as e:
        raise OzonError(str(e)) from e
    if W.is_running(bid) or ST.load_batch(pid, bid) != batch:
        raise OzonError("Партия изменилась. Откройте её заново.")
    return data


def api_batch_check_labels(b):
    """Пересобрать файлы этикеток и проверить: каждая этикетка ровно один раз, в своём файле."""
    pid = ST.get_profile()["id"]
    if W.is_running(b["id"]):
        raise OzonError("Дождитесь окончания создания поставок")
    r = W.Run(pid, b["id"], threading.Event())
    try:
        PR.report(0, 1, "собираю файлы этикеток")
        r.rebuild_outputs()
        PR.report(7, 10, "проверяю каждую этикетку")
        chk = L.verify_outputs(r.batch, r.dir)
        r.batch["labels_check"] = chk
        r.log(("Проверка этикеток: " if chk["ok"] else "Проверка этикеток не пройдена: ") + chk["summary"],
              lvl="info" if chk["ok"] else "error")
    finally:
        r._apilog.close()
    return {"check": chk}


def api_batch_relabel(b):
    """Заново получить этикетки — по одной на каждое грузоместо (для поставок с проблемой или всех)."""
    pid = ST.get_profile()["id"]
    if W.is_running(b["id"]):
        raise OzonError("Дождитесь окончания создания поставок")
    bt = ST.load_batch(pid, b["id"])
    keys = set(b.get("keys") or [])
    n = 0
    for s in bt["shipments"]:
        if s.get("cancelled") or not s.get("supply_id") or not s.get("cargo_ids"):
            continue
        if keys and W.skey(s) not in keys:
            continue
        s["labels"], s["cargo_pdf"] = {}, {}
        s["labels_per_cargo"] = True
        s["status"] = "labels"
        n += 1
    if not n:
        raise OzonError("Нет поставок, для которых можно перезапросить этикетки")
    bt["labels_check"] = None
    bt["phase"] = "partial"
    bt.setdefault("log", []).append({"t": time.strftime("%H:%M:%S"), "city": "",
                                     "msg": f"Перезапрашиваю этикетки по одной на грузоместо: поставок {n}", "lvl": "info"})
    ST.save_batch(pid, bt)
    W.start(pid, b["id"])
    return {"started": n}


def api_batch_ack(b):
    """Пользователь увидел итог отмены — больше окно не показываем."""
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if bt and b.get("swap"):                     # итог замены товара прочитан
        if W.is_running(b["id"]):
            raise OzonError("Дождитесь окончания работы")
        bt.pop("swap_results", None)
        ST.save_batch(pid, bt)
    elif bt and bt.get("cancel_result"):
        bt["cancel_result"]["shown"] = True
        ST.save_batch(pid, bt)
    return {"ok": True}


def api_batch_label_done(b):
    """Отметить (или снять отметку), что этикетки этого состава напечатаны и наклеены."""
    pid = ST.get_profile()["id"]
    if not ST.load_batch(pid, b["id"]):
        raise OzonError("Нет такой партии")
    bt = ST.load_batch(pid, b["id"])
    gid = str(b["group"])
    sig = L.plan_sig(L.barcode_plan(bt, gid[4:])) if gid.startswith("sku:") else None
    return {"labels_done": ST.set_label_done(pid, b["id"], gid, bool(b.get("done")), sig)}


def _sku(v):
    sku = str(v or "").strip()
    if not re.fullmatch(r"\d{1,20}", sku):
        raise OzonError("Неверный SKU")
    return sku


def api_product_label_upload(b):
    """Загрузить этикетку товара (PDF из кабинета Озона). Хранится одна на SKU для всех партий."""
    import base64
    pid = ST.get_profile()["id"]
    sku = _sku(b.get("sku"))
    try:
        data = base64.b64decode(b.get("data") or "")
    except Exception:
        raise OzonError("Не удалось прочитать файл")
    if not data.startswith(b"%PDF"):
        raise OzonError("Это не PDF. Скачайте этикетку товара в кабинете Озона и загрузите её сюда")
    if len(data) > 10 * 1024 * 1024:
        raise OzonError("Файл больше 10 МБ")
    path = ST.product_label_path(pid, sku)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    try:
        size = L.check_label_pdf(tmp)
    except Exception as e:
        os.remove(tmp)
        raise OzonError(f"Не удалось открыть PDF: {e}")
    os.replace(tmp, path)
    return {"ok": True, "size": size}


def _barcodes_view(pid, b):
    """Для блока «Штрихкоды товаров»: по каждому SKU — сколько штук, в сколько городов, есть ли этикетка."""
    out = []
    for p in b.get("products") or []:
        plan = L.barcode_plan(b, p["sku"])
        if not plan and not L.failed_cities(b, p["sku"]):
            continue
        cargo, missing = L.cargo_plan(b, ST.batch_dir(pid, b["id"]), p["sku"]) if b.get("files") else ([], 0)
        out.append({"sku": str(p["sku"]), "name": p.get("short") or p.get("name") or str(p["sku"]),
                    "offer_id": p.get("offer_id"), "units": sum(q for _, q in plan), "cities": len(plan),
                    "has_label": os.path.isfile(ST.product_label_path(pid, p["sku"])),
                    "cargo": bool(cargo), "cargo_missing": missing, "sig": L.plan_sig(plan),
                    "sizes": L.cargo_sizes(b, p["sku"]), "plan": plan, "failed": L.failed_cities(b, p["sku"])})
    return out


def barcodes_file(bid, sku):
    """Собирает PDF штрихкодов товара для партии. Возвращает (путь, имя файла)."""
    pid = ST.get_profile()["id"]
    sku = _sku(sku)
    bt = ST.load_batch(pid, bid)
    if not bt:
        raise OzonError("Нет такой партии")
    label = ST.product_label_path(pid, sku)
    if not os.path.isfile(label):
        raise OzonError("Сначала загрузите этикетку товара из кабинета Озона")
    plan = L.barcode_plan(bt, sku)
    if not plan:
        raise OzonError("Этого товара нет в поставках партии")
    p = next((x for x in bt.get("products") or [] if str(x["sku"]) == sku), {})
    name = L.safe_name(f"Штрихкоды — {p.get('short') or p.get('name') or sku} — {sum(q for _, q in plan)} шт") + ".pdf"
    out = os.path.join(ST.batch_dir(pid, bid), "Штрихкоды", name)
    L.build_barcodes(label, L.barcode_box_plan(bt, sku), out, p.get("short") or p.get("name") or sku)
    return out, name


def api_batch_rename(b):
    pid = ST.get_profile()["id"]
    if not ST.load_batch(pid, b["id"]):
        raise OzonError("Нет такой партии")
    title = re.sub(r"\s+", " ", str(b.get("title") or "")).strip()[:120]
    ST.rename_batch(pid, b["id"], title)
    return {"title": title, "name": batch_name(ST.load_batch(pid, b["id"]))}


def cargo_file(bid, sku):
    """Этикетки грузомест одного товара (оригиналы Озона) по городам — как штрихкоды. Возвращает (путь, имя)."""
    pid = ST.get_profile()["id"]
    sku = _sku(sku)
    bt = ST.load_batch(pid, bid)
    if not bt:
        raise OzonError("Нет такой партии")
    bdir = ST.batch_dir(pid, bid)
    paths, _ = L.cargo_plan(bt, bdir, sku)
    if not paths:
        raise OzonError("Этикеток грузомест этого товара пока нет")
    p = next((x for x in bt.get("products") or [] if str(x["sku"]) == sku), {})
    name = L.safe_name(f"Грузоместа — {p.get('short') or p.get('name') or sku}") + ".pdf"
    out = os.path.join(bdir, "Грузоместа по товарам", name)
    L.build_cargo(paths, out, p.get("short") or p.get("name") or sku)
    return out, name


def matrix_template(b):
    """Шаблон Excel «кластеры × SKU» с текущими товарами и кластерами из формы. Возвращает (данные, имя)."""
    import xlsx as X
    saved = ST.get_profile().get("products") or {}
    prods = []
    for p in b.get("products") or []:
        sku = str(p.get("sku") or "").strip()
        if not sku:
            continue
        s = saved.get(sku, {})
        prods.append({"sku": sku, "name": p.get("short") or s.get("short") or p.get("name") or s.get("name") or "",
                      "box_size": p.get("box_size") or s.get("box_size")})
    data = X.build_template(prods, [str(c) for c in b.get("clusters") or [] if c],
                            [str(c) for c in b.get("all_clusters") or [] if c])
    return data, f"Поставки Ozon — шаблон распределения {time.strftime('%Y-%m-%d')}.xlsx"


def api_matrix_import(b):
    """Заполненная таблица Excel (.xlsx или .csv) → товары и количества по кластерам."""
    import base64
    import xlsx as X
    try:
        data = base64.b64decode(b.get("data") or "")
    except Exception:
        raise OzonError("Не удалось прочитать файл")
    if len(data) > 10 * 1024 * 1024:
        raise OzonError("Файл больше 10 МБ")
    try:
        return X.read_table(b.get("name") or "", data)
    except X.TableError as e:
        raise OzonError(str(e))
    except Exception as e:
        raise OzonError(f"Не удалось прочитать таблицу: {e}")


def api_batch_delete(b):
    """Удалить партию из истории — только если в Озоне у неё нет действующих заявок."""
    import shutil
    pid = ST.get_profile()["id"]
    bt = ST.load_batch(pid, b["id"])
    if not bt:
        raise OzonError("Партия не найдена")
    if W.is_running(b["id"]):
        raise OzonError("Партия ещё выполняется")
    live = [s["name"] for s in bt["shipments"] if s.get("order_id") and not s.get("cancelled")]
    if live:
        raise OzonError("У партии есть неотменённые заявки: " + ", ".join(live))
    path = os.path.realpath(ST.batch_dir(pid, b["id"]))
    root = os.path.realpath(os.path.join(ST.DATA, "shops", pid, "batches"))
    if os.path.dirname(path) != root:
        raise OzonError("Неверная папка партии")
    shutil.rmtree(path)
    return {"ok": True}


def api_batch_sync(b):
    pid = ST.get_profile()["id"]
    if W.is_running(b["id"]):
        raise OzonError("Дождитесь окончания создания поставок")
    r = W.sync_batch(pid, b["id"])
    if r["changed"]:
        r["started"] = W.start(pid, b["id"])     # этикетки изменённых грузомест — заново
    return r


def api_batch_rebuild(b):
    pid = ST.get_profile()["id"]
    r = W.Run(pid, b["id"], threading.Event())
    try:
        r.rebuild_outputs()
    finally:
        r._apilog.close()
    return {"ok": True}


def api_open_folder(b):
    _local_only()
    pid = ST.get_profile()["id"]
    path = ST.DATA if b.get("id") == "__data__" else ST.batch_dir(pid, b["id"])
    if b.get("sub"):
        path = os.path.join(path, b["sub"])
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
    return {"ok": True}


ROUTES = {
    "/api/batch/reprint": api_reprint,
    "/api/state": api_state, "/api/profile/save": api_profile_save, "/api/profile/new": api_profile_new,
    "/api/profile/select": api_profile_select, "/api/profile/delete": api_profile_delete,
    "/api/check": api_check, "/api/clusters": api_clusters, "/api/dropoff": api_dropoff,
    "/api/dropoff/resolve": api_dropoff_resolve, "/api/dropoff/fav": api_dropoff_fav,
    "/api/products": api_products, "/api/plan": api_plan, "/api/batch/create": api_batch_create, "/api/batches": api_batches,
    "/api/batch": api_batch, "/api/batch/slot": api_batch_slot, "/api/batch/resume": api_batch_resume, "/api/batch/slots_options": api_batch_slots_options, "/api/batch/slots_fill": api_batch_slots_fill, "/api/batch/add_supply": api_batch_add_supply, "/api/batch/merge": api_batch_merge, "/api/batch/relayout": api_batch_relayout,
    "/api/batch/new_supply": api_batch_new_supply,
    "/api/batch/stop": api_batch_stop, "/api/batch/cancel": api_batch_cancel,
    "/api/batch/rebuild": api_batch_rebuild,
    "/api/batch/ack": api_batch_ack, "/api/matrix/import": api_matrix_import, "/api/batch/rename": api_batch_rename, "/api/product_label/upload": api_product_label_upload, "/api/batch/label_done": api_batch_label_done, "/api/batch/check_labels": api_batch_check_labels,
    "/api/batch/relabel": api_batch_relabel, "/api/batch/swap": api_batch_swap, "/api/batch/replace": api_batch_replace, "/api/batch/recommend": api_batch_recommend, "/api/batch/retry": api_batch_retry, "/api/batch/retry_all": api_batch_retry_all, "/api/batch/limit": api_batch_limit, "/api/demand/status": api_demand_status, "/api/demand/settings": api_demand_settings, "/api/demand/plan": api_demand_plan, "/api/demand/groups": api_demand_groups, "/api/demand/bind": api_demand_bind, "/api/demand/top": api_demand_top, "/api/plan/overview": api_plan_overview, "/api/plan/run": api_plan_run, "/api/plan/lines": api_plan_lines, "/api/plan/lines/save": api_plan_lines_save, "/api/plan/status": api_plan_status, "/api/prices/overview": api_prices_overview, "/api/prices/report": api_prices_report, "/api/prices/apply": api_prices_apply, "/api/prices/set": api_prices_set, "/api/plan/hide": api_plan_hide, "/api/plan/manual": api_plan_manual, "/api/demand/newplan": api_demand_newplan, "/api/telegram/get": TG.api_get, "/api/telegram/save": TG.api_save, "/api/telegram/check": TG.api_check, "/api/telegram/link": TG.api_link, "/api/telegram/unlink": TG.api_unlink, "/api/telegram/test": TG.api_test, "/api/drafts": api_drafts, "/api/draft/save": api_draft_save, "/api/draft/load": api_draft_load, "/api/draft/delete": api_draft_delete, "/api/products/find_new": api_find_new, "/api/products/search": api_product_search, "/api/products/latest_kind": api_latest_kind, "/api/demand/recommend": api_demand_recommend, "/api/job/status": api_job_status, "/api/demand/categories": api_demand_categories, "/api/batch/delete": api_batch_delete,
    "/api/newcards/start": api_newcards_start, "/api/newcards/list": api_newcards_list, "/api/newcards/action": api_newcards_action,
    "/api/export": api_export, "/api/import": api_import,
    "/api/ext/supplies": api_ext_supplies,
    "/api/legacy/find": api_legacy_find, "/api/legacy/import": api_legacy_import, "/api/batch/sync": api_batch_sync, "/api/open": api_open_folder,
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, data, ctype="application/json; charset=utf-8", extra=None):
        if not isinstance(data, (bytes, bytearray)):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _shop_from_cookie(self):
        """Магазин запроса. Вкладка передаёт свой магазин (заголовок X-Shop, у ссылок — ?shop=): в двух вкладках
        одного браузера могут быть открыты разные магазины, и действие уходит в тот, что видно на экране.
        Нет — выбранный в этом браузере (cookie), у каждого пользователя свой."""
        pid = None
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and re.fullmatch(r"[0-9a-zA-Z_-]{1,40}", v):
                pid = v
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("shop", [""])[0]
        for v in (self.headers.get("X-Shop") or "", q):
            if re.fullmatch(r"[0-9a-zA-Z_-]{1,40}", v):
                pid = v
                break
        ST.set_current(pid)
        return pid

    def do_GET(self):
        self._shop_from_cookie()
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        if path == "/export":
            data = json.dumps(api_export({}), ensure_ascii=False, indent=1).encode("utf-8")
            name = urllib.parse.quote(f"Поставки Ozon — настройки {time.strftime('%Y-%m-%d')}.json")
            return self._send(200, data, "application/json; charset=utf-8",
                              {"Content-Disposition": f"attachment; filename=\"ozon-settings.json\"; filename*=UTF-8''{name}"})
        if path == "/api/ad_alerts":       # плашка о росте расхода на рекламу (alerts.json «Статистики Ozon»)
            import demand
            return self._send(200, adalerts.load(adalerts.path_near(demand.db_path(ST.get_profile()))))
        if path == "/matrix-template.xlsx":
            try:
                q = urllib.parse.parse_qs(u.query).get("d", ["{}"])[0]
                data, name = matrix_template(json.loads(q))
            except Exception as e:
                return self._send(400, f"Не удалось собрать шаблон: {e}".encode("utf-8"), "text/plain; charset=utf-8")
            return self._send(200, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              {"Content-Disposition": f"attachment; filename=\"template.xlsx\"; filename*=UTF-8''{urllib.parse.quote(name)}"})
        if path.startswith(("/barcodes/", "/cargo/")):
            parts = path.split("/")
            try:
                fn = barcodes_file if parts[1] == "barcodes" else cargo_file
                full, name = fn(parts[2] if len(parts) > 2 else "", parts[3] if len(parts) > 3 else "")
            except OzonError as e:
                return self._send(400, str(e).encode("utf-8"), "text/plain; charset=utf-8")
            with open(full, "rb") as f:
                return self._send(200, f.read(), "application/pdf",
                                  {"Content-Disposition": f"inline; filename*=UTF-8''{urllib.parse.quote(name)}"})
        if path.startswith("/files/"):
            _, _, bid, rel = path.split("/", 3)
            base = os.path.realpath(ST.batch_dir(ST.get_profile()["id"], bid))
            full = os.path.realpath(os.path.join(base, rel))
            if not full.startswith(base + os.sep) or not os.path.isfile(full):
                return self._send(404, {"error": "нет файла"})
            extra = None
            if full.endswith(".log"):           # журнал запросов к Озону — скачивается файлом
                ctype = "text/plain"
                b = ST.load_batch(ST.get_profile()["id"], bid) or {}
                name = re.sub(r'[\\/:*?"<>|]+', " ", f"api {batch_name(b)}.log")
                extra = {"Content-Disposition": f"attachment; filename=\"api.log\"; filename*=UTF-8''{urllib.parse.quote(name)}"}
            else:
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            with open(full, "rb") as f:
                return self._send(200, f.read(), ctype, extra)
        if path in ("/", ""):
            path = "/index.html"
        full = os.path.realpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(os.path.realpath(STATIC)) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ctype = ("application/manifest+json" if full.endswith(".webmanifest")
                 else mimetypes.guess_type(full)[0] or "application/octet-stream")
        if ctype.startswith("text/") or ctype.endswith("javascript") or ctype.endswith("json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        fn = ROUTES.get(path)
        if not fn:
            return self._send(404, {"error": "нет такого метода"})
        n = int(self.headers.get("Content-Length") or 0)
        before = self._shop_from_cookie()
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if body.pop("_job", None) and path in JOBABLE:
                # долгий расчёт — в фоне со шкалой: страница спрашивает /api/job/status
                pid = ST.current()
                res = {"job": PR.start(JOBABLE[path], lambda: fn(body), setup=lambda: ST.set_current(pid),
                                       errors=(OzonError,))}
            else:
                res = fn(body)
            if isinstance(res, bytes):
                return self._send(200, res, "application/pdf")
            extra = None
            if ST.current() and ST.current() != before:
                extra = {"Set-Cookie": f"{COOKIE}={ST.current()}; Path=/; Max-Age=31536000; SameSite=Lax"}
            self._send(200, res, extra=extra)
        except OzonError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            self._send(500, {"error": f"Внутренняя ошибка: {e}"})


def _call(port, path, timeout=3):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def already_running(port):
    """True, если на порту уже работает эта же версия программы.

    Если там работает другая (старая) версия — просим её закрыться, чтобы запустилась новая.
    Старая версия не закроется, только если у неё прямо сейчас создаются поставки."""
    try:
        info = _call(port, "/api/ping", 2)
    except Exception:
        return False
    if info.get("app") != "ozon-supplies":
        return False
    if info.get("version") == VERSION:
        return True
    print(f"Запущена версия {info.get('version')} — закрываю её, запускаю {VERSION}")
    try:
        _call(port, "/api/quit", 5)
    except Exception:
        return True            # старая версия занята созданием поставок — открываем её
    for _ in range(40):
        time.sleep(0.25)
        try:
            _call(port, "/api/ping", 1)
        except Exception:
            return False       # порт освободился
    return True


def serve_server_mode(port):
    """Сервер (Docker): один процесс, слушает все адреса, браузер не открывает."""
    host = os.environ.get("HOST") or "0.0.0.0"
    os.makedirs(ST.DATA, exist_ok=True)
    migrate_clusters()
    _mark_interrupted()
    W.start_slot_watch()
    start_plan_watch()
    NC.start_watch()
    TG.start_watch()
    global SERVER
    SERVER = ThreadingHTTPServer((host, port), H)
    SERVER.daemon_threads = True
    _stop_on_sigterm()
    print(f"Поставки Ozon {VERSION} (сервер) слушают http://{host}:{port}/, данные: {ST.DATA}", flush=True)
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SERVER.server_close()
        busy = [b for b in list(W.RUNNING) if W.is_running(b)]
        if busy:
            print(f"Жду, пока партии доделают текущий шаг: {len(busy)}…", flush=True)
            left = W.shutdown(int(os.environ.get("STOP_WAIT") or 50))
            if left:
                print(f"Не дождалась {left} — при запуске они будут отмечены «Продолжить»", flush=True)
        print("Остановлена", flush=True)


def _mark_interrupted():
    try:
        n = W.mark_interrupted()
        if n:
            print(f"Прерванных партий: {n} — у них кнопка «Продолжить»", flush=True)
    except Exception:
        traceback.print_exc()


def _stop_on_sigterm():
    """Docker останавливает контейнер сигналом SIGTERM. Python в роли главного процесса контейнера
    его не обрабатывает — Docker ждал 10 секунд и убивал программу. Теперь serve_forever прерывается,
    создаваемые партии останавливаются после текущего шага (W.shutdown), файлы пишутся атомарно."""
    import signal

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)


def main():
    port = int(os.environ.get("PORT") or 8765)
    if SERVER_MODE:
        return serve_server_mode(port)
    if getattr(sys, "frozen", False):
        # у .exe нет консоли — пишем вывод в файл рядом с данными
        os.makedirs(ST.DATA, exist_ok=True)
        log = open(os.path.join(ST.DATA, "program.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    if already_running(port):
        webbrowser.open(f"http://127.0.0.1:{port}/")
        return
    try:
        t0 = time.time()
        src = ST.migrate_legacy()
        print(f"{time.strftime('%H:%M:%S')} поиск старых настроек: {time.time() - t0:.1f} с"
              + (f", перенесены из {src}" if src else ""))
    except Exception:
        traceback.print_exc()
    migrate_clusters()
    if already_running(port):
        webbrowser.open(f"http://127.0.0.1:{port}/")
        return
    _mark_interrupted()
    W.start_slot_watch()
    start_plan_watch()
    NC.start_watch()
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), H)
            port = p
            break
        except OSError:
            continue
    if not srv:
        print("Не удалось занять порт")
        sys.exit(1)
    url = f"http://127.0.0.1:{port}/"
    print(f"Поставки Ozon {VERSION} запущены: {url}\nНе закрывайте это окно, пока работаете с программой.")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    global SERVER
    SERVER = srv
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


SERVER = None


_UPD = {"at": 0, "res": None}


def api_update(b):
    """Проверяет на GitHub, нет ли версии новее. Без интернета или к закрытому репозиторию — просто «не удалось»."""
    if _UPD["res"] and time.time() - _UPD["at"] < 600 and not b.get("force"):
        return dict(_UPD["res"], busy=any(W.is_running(x) for x in list(W.RUNNING)))
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "ozon-supplies-app"})
        with urllib.request.urlopen(req, timeout=6, context=tls.context()) as r:
            js = json.loads(r.read().decode("utf-8"))
        latest = js.get("tag_name") or js.get("name") or ""
        asset = next((a.get("browser_download_url") for a in js.get("assets") or []
                      if str(a.get("name", "")).lower().endswith((".zip", ".exe"))), None)
        res = {"ok": True, "latest": latest.lstrip("vV"), "newer": V.parse(latest) > V.parse(VERSION),
               "url": asset or js.get("html_url"), "page": js.get("html_url"), "notes": (js.get("body") or "")[:2000]}
    except urllib.error.HTTPError as e:
        res = {"ok": False, "error": "выпусков пока нет" if e.code == 404 else f"GitHub ответил {e.code}"}
    except Exception as e:
        res = {"ok": False, "error": "нет связи с GitHub"}
    _UPD.update(at=time.time(), res=res)
    return dict(res, busy=any(W.is_running(x) for x in list(W.RUNNING)))


def api_ping(_):
    return {"app": "ozon-supplies", "version": VERSION, "tls": type(tls.context()).__module__.split(".")[0]}


def api_quit(_):
    _local_only()
    if any(W.is_running(b) for b in list(W.RUNNING)):
        raise OzonError("Сейчас создаются поставки — дождитесь окончания или остановите их")
    threading.Timer(0.3, lambda: SERVER and SERVER.shutdown()).start()
    return {"ok": True}


# Telegram-бот берёт сохранённый расчёт «Планирования»; «старый» — не пересчитанный дольше часа сверх расписания
TG.PLAN, TG.PLAN_SLOT = _plan_cached, lambda t: _plan_last_slot(t - timedelta(hours=1))
NC.CREATE = api_batch_create          # «Создать карточки и поставку»: поставка — как кнопкой «Создать»
ROUTES["/api/ping"] = api_ping
ROUTES["/api/update"] = api_update
ROUTES["/api/quit"] = api_quit


if __name__ == "__main__":
    main()
