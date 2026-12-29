"""Демо-Озон: имитирует нужные методы API, чтобы попробовать программу без магазина.

Ничего не отправляет в настоящий Озон. Включается в настройках магазина («Демо-режим»).
"""
import os
import random
import threading
import time
from datetime import date, timedelta

SPEED = 0.02        # в демо паузы между запросами в 50 раз короче
_instances = {}
_lock = threading.Lock()

CLUSTERS = [
    (4039, "Москва, МО и Дальние регионы"), (4002, "Санкт-Петербург и СЗО"), (4007, "Ростов"),
    (4071, "Тверь"), (4038, "Ярославль"), (4040, "Екатеринбург"), (4074, "Пермь"), (4045, "Оренбург"),
    (4042, "Казань"), (4044, "Воронеж"), (4026, "Краснодар"), (4073, "Уфа"), (4072, "Саратов"),
    (4075, "Невинномысск"), (4050, "Новосибирск"), (4053, "Самара"), (4032, "Красноярск"),
    (4060, "Калининград"), (4049, "Омск"), (4065, "Дальний Восток"),
]
DROPOFFS = [
    (1020000081101000, "Москва_Хоругвино_Кросс-докинг", "WAREHOUSE_TYPE_CROSS_DOCK", "МО, Солнечногорск, Хоругвино"),
    (1020001426271000, "Москва_Ногинск_ППЗ", "WAREHOUSE_TYPE_ORDERS_RECEIVING_POINT", "МО, Ногинск"),
    (1020000037452000, "Санкт-Петербург_Шушары_Кросс-докинг", "WAREHOUSE_TYPE_CROSS_DOCK", "СПб, Шушары"),
    (1020000110022000, "Москва_Пушкино_ПВЗ", "WAREHOUSE_TYPE_DELIVERY_POINT", "МО, Пушкино, ул. Тихая 5"),
    (1020001505318000, "СЦ Кавказский", "WAREHOUSE_TYPE_SORTING_CENTER", "Москва, Кавказский бульвар, 57"),
    (1020001623486000, "СЦ Строгино", "WAREHOUSE_TYPE_SORTING_CENTER", "Москва, Строгинский бульвар, 14"),
]


class MockError(Exception):
    """Ответ демо-Озона с ошибкой: MockError(код, тело)."""


def get(pid):
    with _lock:
        if pid not in _instances:
            _instances[pid] = MockOzon()
        return _instances[pid]


def _pdf(lines_per_page):
    """Минимальный PDF: по странице на этикетку (ASCII-текст)."""
    objs = []
    n = len(lines_per_page)
    kids = " ".join(f"{3 + i * 2} 0 R" for i in range(n))
    objs.append("<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>")
    font_id = 3 + n * 2
    for i, lines in enumerate(lines_per_page):
        content_id = 4 + i * 2
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 340 227] /Contents {content_id} 0 R "
                    f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>")
        text = "BT /F1 14 Tf 20 190 Td 18 TL " + " ".join(
            "(" + l.replace("\\", "").replace("(", "").replace(")", "") + ") '" for l in lines) + " ET"
        objs.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1", "replace")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


class MockOzon:
    def __init__(self):
        self.seq = 1000
        self.drafts = {}
        self.orders = {}
        self.supplies = {}
        self.ops = {}
        self.files = {}
        self.calls = []
        self.created = {}         # «Создать карточки и поставку» (4.2.0): артикул → {sku, name, checks, decline}
        self.lock = threading.Lock()
        self.limits = {}          # кластер -> {sku: сколько Озон пускает} — «пускает не всё»
        self.matrix_off = set()   # кластеры, куда Озон не пускает товары совсем (NOT_AVAILABLE_MATRIX)
        self.matrix_cap = {}      # кластер -> {sku: N}: больше N — «нет в матрице» на всё (как Калининград: 16 из 20),
                                  # до N — FULL_AVAILABLE; сколько именно, Озон не сообщает
        # Фиксированный набор слотов на ближайшие 14 дней (у всех кластеров одинаковый — как у кросс-докинга)
        self.base_slots = []
        d0 = date.today()
        for d in range(1, 15):
            day = d0 + timedelta(days=d)
            if day.weekday() == 6:
                continue
            for h in (9, 12, 15):
                self.base_slots.append((f"{day}T{h:02d}:00:00Z", f"{day}T{h + 3:02d}:00:00Z"))

    def _id(self):
        self.seq += 1
        return self.seq

    def handle(self, path, body):
        with self.lock:
            self.calls.append(path)
            # как у настоящего Озона: не больше ~5 запросов в секунду (в демо секунда сжата в SPEED раз)
            now = time.time()
            self.recent = [t for t in getattr(self, "recent", []) if now - t < 1.0 * SPEED] + [now]
            if len(self.recent) > 5:
                self.rate_limited = getattr(self, "rate_limited", 0) + 1
                return 429, {"code": 8, "message": "You have reached request rate limit per second"}
            fn = getattr(self, "m_" + path.strip("/").replace("/", "_").replace("-", "_"), None)
            if not fn:
                return 404, {"code": 5, "message": f"демо: метод {path} не реализован"}
            try:
                return 200, fn(body or {})
            except MockError as e:
                return e.args[0], e.args[1]
            except KeyError as e:
                return 400, {"code": 3, "message": f"демо: не найдено {e}"}

    def get_file(self, url):
        guid = url.rsplit("/", 1)[-1]
        return self.files[guid]

    # ---- справочники
    def m_v1_roles(self, b):
        return {"roles": [{"name": "Supply", "methods": ["/v1/draft/crossdock/create"]}]}

    def m_v2_cluster_list(self, b):
        return {"result": [{"macrolocal_cluster_id": cid, "data": {"macrolocal_cluster": {"name": n}}}
                           for cid, n in CLUSTERS]}

    def m_v1_cluster_list(self, b):
        # как у настоящего Озона: id — свой справочник, macrolocal_cluster_id — внутри logistic_clusters
        return {"clusters": [{"id": 100 + i, "name": n, "type": "CLUSTER_TYPE_OZON",
                              "logistic_clusters": [{"macrolocal_cluster_id": cid, "warehouses": []}]}
                             for i, (cid, n) in enumerate(CLUSTERS)]}

    def m_v1_warehouse_fbo_list(self, b):
        q = (b.get("search") or "").lower()
        return {"search": [{"warehouse_id": i, "name": n, "warehouse_type": t, "address": a}
                           for i, n, t, a in DROPOFFS if q in n.lower() or q in a.lower()]}

    def demo_create(self, variants, decline=()):
        """Демо «Характеристик»: карточки новой партии. SKU появляется со второй проверки (модерация),
        объёмы из decline Озон отклоняет."""
        with self.lock:
            out = []
            for v in variants:
                n = len(self.created) + 1
                off = "DEMO-NB-%s0" % v.replace(" ", "")
                sku = str(1200000000 + n)
                self.created[off] = {"sku": sku, "name": f"Карта памяти microSD {v}", "checks": 0,
                                     "decline": v in decline}
                out.append({"offer_id": off, "product_id": int(sku) + 5, "sku": "", "status": "ok", "error": "",
                            "actual": v, "vol": v})
            return out

    def m_v3_product_info_list(self, b):
        items = []
        for off in [str(x) for x in b.get("offer_id") or []]:
            c = self.created.get(off)
            if not c:
                continue
            c["checks"] += 1
            ready = c["checks"] >= 2
            st = {"moderate_status": ("declined" if c["decline"] else "approved") if ready else "moderating",
                  "status": "declined" if ready and c["decline"] else "price_sent" if ready else "moderating"}
            items.append({"id": int(c["sku"]) + 5, "offer_id": off, "name": c["name"], "statuses": st,
                          "sku": int(c["sku"]) if ready and not c["decline"] else 0,
                          "errors": [{"code": "BAD_PHOTO", "texts": {"description": "Фото не подходит"}}]
                          if ready and c["decline"] else [], "barcodes": ["OZN" + c["sku"]],
                          "created_at": time.strftime("%Y-%m-%d") + "T09:00:00Z"})
            if ready and not c["decline"]:
                NEW_CARDS.setdefault(c["sku"], c["name"])
        skus = [str(x) for x in b.get("sku") or []] + [str(int(x) - 5) for x in b.get("product_id") or []]
        for s in skus:
            new = s in NEW_CARDS
            items.append({"id": int(s) + 5, "sku": int(s), "offer_id": "ART-" + s[-4:],
                          "name": NEW_CARDS.get(s) or DEMO_NAMES.get(s, f"Демо-товар {s}"), "barcodes": ["46" + s[-11:]],
                          "created_at": (time.strftime("%Y-%m-%d") if new else "2026-01-15") + "T09:00:00Z"})
        return {"items": items}

    def m_v3_product_list(self, b):
        ids = sorted(int(s) + 5 for s in list(DEMO_NAMES) + list(NEW_CARDS))
        return {"result": {"items": [{"product_id": i, "offer_id": "ART-" + str(i - 5)[-4:]} for i in ids],
                           "last_id": "", "total": len(ids)}}

    # ---- черновики
    def _new_draft(self, clusters_info):
        known = dict(CLUSTERS)
        refuse = {x.strip() for x in os.environ.get("MOCK_REFUSE", "").split(",") if x.strip()}
        bad = [str(c["macrolocal_cluster_id"]) for c in clusters_info
               if int(c["macrolocal_cluster_id"]) not in known or str(c["macrolocal_cluster_id"]) in refuse]
        if bad:
            return {"draft_id": 0, "errors": [{"error_message": "CAN_NOT_CREATE_DRAFT",
                                               "error_reasons": ["NOT_AVAILABLE_CLUSTERS"],
                                               "macrolocal_cluster_ids": bad}]}
        did = self._id()
        self.drafts[did] = {"t": time.time(), "polls": 0, "clusters": [
            {"cluster": int(c["macrolocal_cluster_id"]), "items": c["items"],
             "rejected": [i["sku"] for i in c["items"] if str(i["sku"]).endswith("999")]} for c in clusters_info]}
        return {"draft_id": did, "errors": []}

    def m_v1_draft_crossdock_create(self, b):
        return self._new_draft([b["cluster_info"]])

    def m_v1_draft_multi_cluster_create(self, b):
        return self._new_draft(b["clusters_info"])

    def m_v2_draft_create_info(self, b):
        d = self.drafts[b["draft_id"]]
        d["polls"] += 1
        if d["polls"] < 2:
            return {"status": "IN_PROGRESS"}
        errors = []
        for c in d["clusters"]:
            if c["rejected"]:
                errors.append({"error_message": "", "error_reasons": [], "items_validation": [{
                    "macrolocal_cluster_id": c["cluster"],
                    "rejected_items": [{"sku": s, "reasons": ["SKU_IS_NOT_ACCEPTED_IN_CLUSTER"]} for s in c["rejected"]]}]})
        return {"status": "SUCCESS", "errors": errors, "clusters": [{
            "cluster_name": dict(CLUSTERS).get(c["cluster"], "?"), "macrolocal_cluster_id": c["cluster"],
            "supply_type": "CROSSDOCK", "warehouses": [self._warehouse(b["draft_id"], c)]} for c in d["clusters"]]}

    def _allowed(self, c):
        lim = self.limits.get(c["cluster"]) or {}
        cap = self.matrix_cap.get(c["cluster"])
        if cap is not None and any(int(i["quantity"]) > int(cap.get(str(i["sku"]), 10 ** 9)) for i in c["items"]):
            return {i["sku"]: 0 for i in c["items"]}
        if c["cluster"] in self.matrix_off:
            return {i["sku"]: 0 for i in c["items"]}
        return {i["sku"]: min(int(i["quantity"]), int(lim.get(str(i["sku"]), i["quantity"]))) for i in c["items"]}

    def _warehouse(self, did, c):
        """Как у настоящего Озона: всё пускает — FULL_AVAILABLE и bundle_id; ничего — NOT_AVAILABLE и
        restricted_bundle_id; часть — PARTIAL_AVAILABLE, bundle_id (что пускает) и restricted_bundle_id (что нет)."""
        allowed = self._allowed(c)
        full = all(allowed[i["sku"]] == int(i["quantity"]) for i in c["items"])
        none = not any(allowed.values())
        w = {"storage_warehouse": {"warehouse_id": c["cluster"] * 10, "name": f"Склад {c['cluster']}"},
             "total_rank": 1, "total_score": 9.5, "supply_tags": []}
        if full:
            w.update(bundle_id=f"ab-{did}-{c['cluster']}",
                     availability_status={"state": "FULL_AVAILABLE", "invalid_reason": "UNSPECIFIED"})
        elif none:
            w.update(restricted_bundle_id=f"rb-{did}-{c['cluster']}", storage_warehouse=None, total_rank=None, total_score=0,
                     availability_status={"state": "NOT_AVAILABLE", "invalid_reason": "NOT_AVAILABLE_MATRIX"})
        else:
            w.update(bundle_id=f"ab-{did}-{c['cluster']}", restricted_bundle_id=f"rb-{did}-{c['cluster']}",
                     availability_status={"state": "PARTIAL_AVAILABLE", "invalid_reason": "NOT_AVAILABLE_QUANTITY"})
        return w

    def m_v2_draft_timeslot_info(self, b):
        d = self.drafts[b["draft_id"]]
        sel = sorted(int(x["macrolocal_cluster_id"]) for x in b["selected_cluster_warehouses"])
        if sel != sorted(c["cluster"] for c in d["clusters"]):
            return {"error_reason": "INVALID_CLUSTERS_COUNT"}
        if len(d["clusters"]) > 1:
            # общая точка: слотов меньше и они позже
            slots = [s for s in self.base_slots[9:] if s[0][11:13] == "12"]
        else:
            rnd = random.Random(d["clusters"][0]["cluster"])
            slots = [s for s in self.base_slots if rnd.random() > 0.15]   # у кластеров часть слотов пропадает
        days = {}
        for f, t in slots:
            days.setdefault(f[:10], []).append({"from_in_timezone": f, "to_in_timezone": t})
        return {"error_reason": "UNSPECIFIED", "result": {"drop_off_warehouse_timeslots": {
            "current_time_in_timezone": time.strftime("%Y-%m-%dT%H:%M:%SZ"), "warehouse_timezone": "Europe/Moscow",
            "days": [{"date_in_timezone": k, "timeslots": v} for k, v in sorted(days.items())]},
            "requested_date_from": b["date_from"], "requested_date_to": b["date_to"]}}

    def m_v2_draft_supply_create(self, b):
        d = self.drafts[b["draft_id"]]
        for c in d["clusters"]:
            if any(self._allowed(c)[i["sku"]] != int(i["quantity"]) for i in c["items"]):
                raise MockError(404, {"code": 5, "message": f'Status(StatusCode="NotFound", Detail="Draft {b["draft_id"]} '
                                                           f'can\'t find available warehouse scoring result  in cluster variant x")'})
        if time.time() - d["t"] > 30 * 60:
            return {"error_reasons": ["DRAFT_DOES_NOT_EXIST"]}
        if len(b["selected_cluster_warehouses"]) != len(d["clusters"]):
            return {"error_reasons": ["INVALID_CLUSTERS_COUNT"]}
        # каждый третий черновик: выбранный слот «успели занять» с первой попытки
        if b.get("timeslot") and b["draft_id"] % 3 == 0 and not d.get("slot_taken_once"):
            d["slot_taken_once"] = True
            return {"draft_id": b["draft_id"], "error_reasons": ["TIMESLOT_NOT_AVAILABLE"]}
        oid = self._id()
        sids = []
        for c in d["clusters"]:
            sid = 2000000000 + self._id()
            drop = {int(x) for x in os.environ.get("MOCK_DROP_SKU", "").split(",") if x.strip()}
            self.supplies[sid] = {"items": [i for i in c["items"] if i["sku"] not in c["rejected"] and i["sku"] not in drop],
                                  "cargoes": {}, "cluster": c["cluster"]}
            sids.append(sid)
        self.orders[oid] = {"order_id": oid, "order_number": f"{oid}-DEMO", "state": "DATA_FILLING",
                            "timeslot": b.get("timeslot"), "supplies": sids, "polls": 0}
        d["order"] = oid
        return {"draft_id": b["draft_id"], "error_reasons": []}

    def m_v2_draft_supply_create_status(self, b):
        d = self.drafts[b["draft_id"]]
        return {"status": "SUCCESS", "order_id": d["order"], "error_reasons": []}

    def m_v3_supply_order_get(self, b):
        out = []
        for oid in b["order_ids"]:
            o = self.orders[int(oid)]
            o["polls"] += 1
            sup = [{"supply_id": s, "state": "DATA_FILLING", "macrolocal_cluster_id": self.supplies[s]["cluster"],
                    "bundle_id": f"sb-{s}", "storage_warehouse": {"name": "Демо-склад"}}
                   for s in o["supplies"]] if o["polls"] > 1 else []
            ts = o.get("timeslot") or {}
            slot = {"timeslot": {"from": ts["from_in_timezone"], "to": ts["to_in_timezone"]}} if ts.get("from_in_timezone") else None
            out.append({"order_id": oid, "order_number": o["order_number"], "state": o["state"], "supplies": sup,
                        "timeslot": slot})
        return {"orders": out}

    # ---- таймслот созданной заявки («Заполнить таймслоты»)
    def _order_slots(self, o):
        cl = self.supplies[o["supplies"][0]]["cluster"] if o["supplies"] else 0
        if cl in getattr(self, "no_slots", set()):
            return []
        rnd = random.Random(cl * 7 + 1)
        taken = getattr(self, "slots_taken", set())
        return [s for s in self.base_slots if rnd.random() > 0.15 and (o["order_id"], s[0]) not in taken]

    def m_v2_supply_order_timeslot_list(self, b):
        o = self.orders[int(b["order_id"])]
        if o["state"] in ("CANCELLED", "COMPLETED"):
            return {"timeslot_change_forbidden": {"error_reasons": ["INVALID_ORDER_STATE"]}}
        return {"timeslots_info": {"timeslots": [{"from": f, "to": t} for f, t in self._order_slots(o)],
                                   "timezone": {"iana_name": "Europe/Moscow", "offset": 10800},
                                   "limitations": {"changes_count": 0, "changes_limit": 3}}}

    def m_v1_supply_order_timeslot_update(self, b):
        o = self.orders[int(b["supply_order_id"])]
        ts = b["timeslot"]
        op = f"ts-{self._id()}"
        k = (o["order_id"], ts["from"])
        if k in getattr(self, "slots_steal", set()):     # слот «успели занять», пока выбирали
            self.slots_steal.discard(k)
            self.slots_taken = getattr(self, "slots_taken", set()) | {k}
            self.ops[op] = {"status": "STATUS_ERROR", "errors": ["OUT_OF_ALLOWED_RANGE"], "polls": 0}
            return {"operation_id": op, "errors": []}
        if [ts["from"], ts["to"]] not in [list(x) for x in self._order_slots(o)]:
            return {"errors": ["OUT_OF_ALLOWED_RANGE"]}
        o["timeslot"] = {"from_in_timezone": ts["from"], "to_in_timezone": ts["to"]}
        self.ops[op] = {"status": "STATUS_SUCCESS", "errors": [], "polls": 0}
        return {"operation_id": op, "errors": []}

    def m_v1_supply_order_timeslot_status(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        if op["polls"] < 2:
            return {"status": "STATUS_IN_PROGRESS"}
        return {"status": op["status"], "errors": op["errors"]}

    # ---- грузоместа
    def m_v1_cargoes_create(self, b):
        sup = self.supplies[int(b["supply_id"])]
        if len(b["cargoes"]) > 30:
            return {"errors": {"error_reasons": ["CARGOES_LIMIT_EXCEEDED"]}}
        offers = {self.offer_of(i["sku"]) for i in sup["items"]}
        bad = [{"cargo_key": c["key"], "item": it["offer_id"], "type": "SUPPLY_ITEM_NOT_FOUND"}
               for c in b["cargoes"] for it in c["value"]["items"] if it["offer_id"] not in offers]
        if bad:
            return {"errors": {"error_reasons": ["VALIDATION_FAILED"], "items_validation": bad}}
        if b.get("delete_current_version"):
            sup["cargoes"] = {}
        res = []
        for c in b["cargoes"]:
            cid = self._id() + 50000000
            sup["cargoes"][cid] = c
            res.append({"key": c["key"], "value": {"cargo_id": cid}})
        op = f"op-{self._id()}"
        self.ops[op] = {"status": "SUCCESS", "result": {"cargoes": res}, "polls": 0}
        return {"operation_id": op, "errors": {}}

    def m_v2_cargoes_create_info(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        if op["polls"] < 2:
            return {"status": "IN_PROGRESS"}
        return {"status": op["status"], "result": op["result"]}

    def m_v2_cargoes_get(self, b):
        out = []
        for req in b.get("supplies") or []:
            sup = self.supplies[int(req["supply_id"])]
            ids = {int(x) for x in req.get("cargo_ids") or []} or set(sup["cargoes"])
            out.append({"supply_id": int(req["supply_id"]), "cargoes": [
                {"cargo_id": cid, "bundle_id": f"bnd-{cid}", "type": "BOX", "content_type": "MONO"}
                for cid in sup["cargoes"] if cid in ids]})
        return {"supplies": out}

    def m_v1_cargoes_delete(self, b):
        sup, ids = self.supplies[int(b["supply_id"])], {int(x) for x in b["cargo_ids"]}
        if ids - set(sup["cargoes"]):
            return {"errors": {"cargo_error_reasons": [{"cargo_id": x, "error_reasons": ["CARGO_NOT_FOUND"]}
                                                       for x in ids - set(sup["cargoes"])]}}
        if ids == set(sup["cargoes"]):
            return {"errors": {"supply_error_reasons": ["CANT_DELETE_ALL_CARGOES"]}}
        op = f"cd-{self._id()}"
        self.ops[op] = {"sup": sup, "ids": ids, "polls": 0}
        return {"operation_id": op}

    def m_v1_cargoes_delete_status(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        if op["polls"] < 2:
            return {"status": "IN_PROGRESS"}
        op["sup"]["cargoes"] = {k: v for k, v in op["sup"]["cargoes"].items() if k not in op["ids"]}
        return {"status": "SUCCESS"}

    def m_v1_supply_order_content_update(self, b):
        if os.environ.get("MOCK_NO_CONTENT_UPDATE"):
            raise KeyError("content update")             # «метод недоступен» → 400
        sup = self.supplies[int(b["supply_id"])]
        sup["items"] = [{"sku": int(i["sku"]), "quantity": int(i["quantity"])} for i in b["items"]]
        op = f"cu-{self._id()}"
        self.ops[op] = {"status": "SUCCESS", "result": {}, "polls": 0}
        return {"operation_id": op}

    def m_v1_supply_order_content_update_status(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        return {"status": "IN_PROGRESS"} if op["polls"] < 2 else {"status": "SUCCESS", "errors": []}

    def offer_of(self, sku):
        return (getattr(self, "offers", {}) or {}).get(str(sku)) or "ART-" + str(sku)[-4:]

    def m_v3_supply_order_list(self, b):
        st = set((b.get("filter") or {}).get("states") or [])
        ids = sorted((o for o in self.orders if not st or self.orders[o]["state"] in st), reverse=True)
        return {"order_ids": ids, "last_id": ""}

    def make_manual_order(self, cluster, items, box=None):
        """Заявка, созданная «вручную в кабинете»: items {sku: qty}; box — по сколько штук в коробке
        (грузоместа уже созданы), None — без грузомест. Возвращает номер заявки."""
        with self.lock:
            oid, sid = self._id(), 2000000000 + self._id()
            its = [{"sku": int(s), "quantity": q} for s, q in items.items()]
            self.supplies[sid] = {"items": its, "cargoes": {}, "cluster": cluster}
            if box:
                for s, q in items.items():
                    while q > 0:
                        n = min(box, q)
                        q -= n
                        self.supplies[sid]["cargoes"][self._id() + 50000000] = {"key": "m", "value": {
                            "type": "BOX", "items": [{"offer_id": "ART-" + str(s)[-4:], "quantity": n}]}}
            num = f"20000{oid}"
            self.orders[oid] = {"order_id": oid, "order_number": num, "state": "DATA_FILLING",
                                "timeslot": None, "supplies": [sid], "polls": 5}
            return num

    def m_v1_supply_order_bundle(self, b):
        items = []
        for bid in b.get("bundle_ids") or []:
            if str(bid)[:3] in ("ab-", "rb-"):     # состав черновика: что Озон пускает / что нет
                _, did, cl = str(bid).split("-")
                c = next(x for x in self.drafts[int(did)]["clusters"] if x["cluster"] == int(cl))
                allowed = self._allowed(c)
                for i in c["items"]:
                    q = allowed[i["sku"]] if str(bid).startswith("ab-") else int(i["quantity"]) - allowed[i["sku"]]
                    if q > 0:
                        items.append({"sku": i["sku"], "offer_id": self.offer_of(i["sku"]), "quantity": q, "name": "демо"})
                continue
            if str(bid).startswith("sb-"):          # состав всей поставки
                for i in self.supplies[int(str(bid)[3:])]["items"]:
                    items.append({"sku": i["sku"], "offer_id": self.offer_of(i["sku"]), "quantity": i["quantity"],
                                  "name": "демо"})
                continue
            cid = int(str(bid).split("-")[1])
            for sid, sup in self.supplies.items():
                if cid in sup["cargoes"]:
                    it = sup["cargoes"][cid]["value"]["items"][0]
                    sku = next((i["sku"] for i in sup["items"] if self.offer_of(i["sku"]) == it["offer_id"]), 0)
                    qty = it["quantity"]
                    if os.environ.get("MOCK_BAD_CARGO") and cid % 7 == 0:
                        qty += 1                     # «Озон записал не то количество» — для проверки защиты
                    items.append({"sku": sku, "offer_id": it["offer_id"], "quantity": qty, "name": "демо"})
        return {"items": items, "total_count": len(items), "has_next": False}

    def m_v1_cargoes_label_create(self, b):
        sid = int(b["supply_id"])
        sup = self.supplies[sid]
        pages = []
        for c in b.get("cargoes") or []:
            cg = sup["cargoes"][c["cargo_id"]]
            it = cg["value"]["items"][0]
            first = f"OZON  CARGO {c['cargo_id']}" if not os.environ.get("MOCK_LABEL_NO_ID") else "OZON  CARGO (barcode)"
            offer = it.get("offer_id")
            if os.environ.get("MOCK_ALIEN_LABEL") and c["cargo_id"] % 5 == 0:
                offer = "ART-0064" if offer != "ART-0064" else "ART-0032"     # «Озон напечатал чужой товар»
            pages.append([first, f"Supply {sid}", f"{offer} x {it['quantity']}", "DEMO LABEL"])
        if os.environ.get("MOCK_DUP_LABEL") and len(pages) > 2:
            pages[2] = list(pages[1])          # «Озон продублировал этикетку»: одна дважды, другой нет
        guid = f"g{self._id()}"
        self.files[guid] = _pdf(pages)
        op = f"lop-{self._id()}"
        self.ops[op] = {"status": "SUCCESS", "result": {"file_guid": guid, "file_url": f"demo://file/{guid}"}, "polls": 0}
        return {"operation_id": op}

    def m_v1_cargoes_label_get(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        if op["polls"] < 4:            # этикетки Озон готовит дольше остального
            return {"status": "IN_PROGRESS"}
        return {"status": "SUCCESS", "result": op["result"]}

    # ---- пропуск и отмена
    def m_v1_supply_order_pass_create(self, b):
        op = f"pop-{self._id()}"
        return {"operation_id": op, "error_reasons": []}

    def m_v1_supply_order_pass_status(self, b):
        return {"result": "SUCCESS", "errors": []}

    def m_v1_supply_order_cancel(self, b):
        oid = int(b["order_id"])
        o = self.orders[oid]
        o["cancel_tries"] = o.get("cancel_tries", 0) + 1
        op = f"cop-{oid}-{o['cancel_tries']}"
        # как у настоящего Озона: часть заявок с первого раза «занята другой операцией»
        busy = oid % 2 == 1 and o["cancel_tries"] == 1
        self.ops[op] = {"oid": oid, "busy": busy, "polls": 0}
        return {"operation_id": op}

    def m_v1_supply_order_cancel_status(self, b):
        op = self.ops[b["operation_id"]]
        op["polls"] += 1
        if op["polls"] < 2:
            return {"status": "IN_PROGRESS"}
        if op["busy"]:
            return {"status": "ERROR", "error_reasons": ["OTHER_ASYNCHRONOUS_OPERATION_IN_PROGRESS"]}
        self.orders[op["oid"]]["state"] = "CANCELLED"
        return {"status": "SUCCESS", "result": {"is_order_cancelled": True}}


# «новые карточки» демо-магазина — для кнопки «Найти SKU» (созданы сегодня)
NEW_CARDS = {"1100000032": "Карта памяти microSD 32 ГБ", "1100000064": "Карта памяти microSD 64 ГБ",
             "1100000128": "Карта памяти microSD 128 ГБ", "1100000256": "Карта памяти microSD 256 ГБ"}
DEMO_NAMES = {
    "1000000032": "Карта памяти microSD 32 ГБ", "1000000064": "Карта памяти microSD 64 ГБ",
    "1000000128": "Карта памяти microSD 128 ГБ", "1000000256": "Карта памяти microSD 256 ГБ",
    "1000000512": "Карта памяти microSD 512 ГБ", "1000001024": "Карта памяти microSD 1 ТБ",
    "1000002048": "Карта памяти microSD 2 ТБ", "2000000024": "Камера видеонаблюдения Wi‑Fi",
}
