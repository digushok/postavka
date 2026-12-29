"""Раздел «Планирование»: когда кончится товар и когда отправлять следующую поставку.

Данные — «Статистика Ozon» (ozon_data), расчёты — из «По спросу» (demand.py) и «Новой партии» (newbatch.py):
- товар на одной карточке (геймпады, камеры, …) — спрос по кластерам `DM.plan_sku` × дни, по каждому кластеру
  отдельно (лишнее в одном кластере не закрывает нехватку в другом);
- партия (карты памяти, флешки; группа sku_groups) — средняя кривая образцов `NB.plan`, подогнанная к фактическим
  продажам текущей партии (во сколько раз она идёт быстрее / медленнее образцов), по объёмам — доли.
«Отправить до» = кончится − lead_time_days − plan_buffer_days. Все правила — `docs/Правила_расчёта_Поставки.md`.
"""
import bisect
import calendar
import json
import math
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import demand as DM
import progress as PR
import newbatch as NB

BIG_CLUSTER = 0.10          # «крупный» кластер — от 10% спроса товара
RECENT_DAYS = 14            # товар в планировании: остаток > 0 или продажи за столько дней


def _iso(d):
    return d.isoformat()


def _add(day, n):
    return _iso(date.fromisoformat(day) + timedelta(days=n))


def _dmy(d):
    return ".".join(reversed(str(d)[:10].split("-"))) if d else ""


def _dm(d):
    return _dmy(d)[:5]


def _days_between(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _date_after(today, days):
    """Дата через дробное число дней: 14,6 дня от 10.12 → 24.12 (кончится в течение этого дня)."""
    return _iso(today + timedelta(days=int(math.floor(max(0.0, days)))))


def stock_dates(c, shop):
    row = c.execute("SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ?", (shop,)).fetchone()
    return row[0] if row else None


def active_skus(c, shop, today, last):
    """SKU для планирования: остаток (с «в пути» и возвратами) > 0 в последнем снимке или продажи за RECENT_DAYS дн.
    Возвращает {sku: название}."""
    since = _iso(today - timedelta(days=RECENT_DAYS))
    out = {}
    ret = "+ COALESCE(returns_in, 0)" if "returns_in" in DM._columns(c, "snap_stock_cluster") else ""
    if last:
        for (sku,) in c.execute(
                "SELECT sku FROM snap_stock_cluster WHERE shop = ? AND date_msk = ? GROUP BY sku HAVING "
                "SUM(COALESCE(available, 0) + COALESCE(valid, 0) + COALESCE(transit, 0) + COALESCE(requested, 0) "
                f"+ COALESCE(replenishment, 0) {ret}) > 0", (shop, last)):
            out[str(sku)] = ""
    for (sku,) in c.execute("SELECT DISTINCT sku FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' "
                            "AND date_msk >= ?", (shop, since)):
        out[str(sku)] = ""
    if "name" in DM._columns(c, "hist_posting_item") and out:
        names = NB.order_names(c, shop)
        for sku in out:
            out[sku] = names.get(sku) or ""
    return out


def sku_groups(c, shop):
    if not NB._has_table(c, "sku_groups"):
        return {}
    return {str(s): k for s, k in c.execute("SELECT sku, group_key FROM sku_groups WHERE shop = ? AND "
                                             "group_key IS NOT NULL", (shop,))}


def batch_starts(c, shop):
    """Старт партии из ozon_data (batch_start — общий источник «Статистики Ozon»), если таблица есть."""
    if not NB._has_table(c, "batch_start"):
        return {}
    return {k: d for k, d in c.execute("SELECT group_key, start_date FROM batch_start WHERE shop = ?", (shop,)) if d}


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{2,4}")


def batch_no(key):
    """Номер партии из ключа: «13микро» → 13, «pb 16» → 16; нет номера — None (дата в ключе — не номер)."""
    m = re.search(r"\d+", _DATE_RE.sub(" ", str(key or "")))
    return int(m.group(0)) if m else None


# ------------------------------------------------------------------ линейки: Микро, Юсб, ПБ
LINES = (("micro", "Микро", "карты памяти"), ("usb", "Юсб", "флешки"), ("pb", "ПБ", "повербанки"))
LINE_TITLE = {k: t for k, t, _ in LINES}
_NL = r"(?![а-яёa-z])"                 # после слова не буква: «1микро128», «6сд», но не «2поверлайт»
DEFAULT_LINE_RULES = {
    "micro": r"^\s*\d+\s*(микро|сд)" + _NL,
    "usb": r"^\s*\d+\s*(юсб|usb)" + _NL,
    "pb": r"^\s*(\d+\s*(пб|pb|повер(?!\s*\d))|(пб|pb)\s*\d+)" + _NL,   # «2повер5000» — ёмкость, не партия
}


def line_rules(profile):
    """Шаблоны линеек магазина (Настройки → Планирование → «Линейки»): {линейка: регулярное выражение}."""
    own = (profile or {}).get("plan_line_rules") or {}
    return {k: (own.get(k) if own.get(k) not in (None, "") else DEFAULT_LINE_RULES[k]) for k, _t, _d in LINES}


def check_line_rules(rules):
    bad = []
    for k, rx in rules.items():
        try:
            re.compile(rx, re.I)
        except re.error as e:
            bad.append(f"{LINE_TITLE.get(k, k)}: {e}")
    if bad:
        raise DM.DemandError("Шаблон линейки с ошибкой — " + "; ".join(bad))


def line_by_rule(key, rules):
    """Линейка группы по шаблонам (первый подошедший) или None."""
    s = str(key or "").lower().replace("ё", "е")
    for k, _t, _d in LINES:
        try:
            if re.search(rules[k], s, re.I):
                return k
        except re.error:
            continue
    return None


def guess_line(names):
    """«Угадано по товарам»: все названия группы — карты / флешки / повербанки → линейка, иначе None."""
    kinds = set()
    for n in names:
        if not n or str(n).isdigit():
            continue
        k = NB.kind_of(n)
        # «аккумуляторный шуруповёрт», «зарядное для АКБ» — не повербанк (4.4.0); только «внешний аккумулятор»
        if k is None and re.search(r"повербанк|power\s?bank|пауэрб|внешн\w* аккумулятор", str(n).lower()):
            k = "pb"
        kinds.add({"card": "micro", "flash": "usb"}.get(k, k))
    return kinds.pop() if len(kinds) == 1 and None not in kinds else None


def group_line(key, rules, manual):
    """Линейка группы в планировании: выбрана вручную («» — нет) или по шаблону. Угаданное — только подсказка."""
    if key in (manual or {}):
        return manual[key] or None
    return line_by_rule(key, rules)


_COLORS = (("черный", r"черн|black|графит"), ("белый", r"бел(ый|ая|ое|\b)|white"), ("синий", r"син(ий|яя)|blue"),
           ("розовый", r"розов|pink"), ("зеленый", r"зелен|green"), ("серый", r"сер(ый|ая|ебр)|gr[ae]y|silver"),
           ("красный", r"красн|red\b"), ("голубой", r"голуб"), ("фиолетовый", r"фиолет|purple"), ("бежевый", r"беж"))


def color_of(name, offer=None):
    """Цвет повербанка: по названию («черный», «белый», …), иначе по артикулу («pb 14 b» → черный, «… w» → белый)."""
    n = str(name or "").lower().replace("ё", "е")
    for c_, rx in _COLORS:
        if re.search(rx, n):
            return c_
    o = str(offer or "").lower()
    m = re.search(r"(?<![a-zа-я])([bwчб])(?![a-zа-я/])\s*$", o) or re.search(r"\d\s*([bwчб])(?![a-zа-я])", o)
    if m:
        return {"b": "черный", "ч": "черный", "w": "белый", "б": "белый"}[m.group(1)]
    for c_, rx in _COLORS:
        if re.search(rx, o):
            return c_
    return None


def sold_after_snapshot(c, shop, skus, last):
    """Штук FBO-заказов (без отмен), сделанных позже момента последнего снимка остатков магазина: при 0 шт по снимку
    это значит, что снимок неполный — со склада, где по снимку пусто, заказать нельзя."""
    ok = [int(x) for x in skus if str(x).isdigit()]
    if not ok or not last:
        return 0
    try:
        at = c.execute("SELECT MAX(snapshot_at) FROM snap_stock_cluster WHERE shop = ? AND date_msk = ?",
                       (shop, last)).fetchone()[0]
        if not at or "created_at" not in DM._columns(c, "hist_posting_item"):
            return 0
        st = "AND COALESCE(status, '') != 'cancelled' " if "status" in DM._columns(c, "hist_posting_item") else ""
        q = ",".join("?" * len(ok))
        n = c.execute(f"SELECT SUM(quantity) FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' {st}"
                      f"AND REPLACE(created_at, ' ', 'T') > ? AND sku IN ({q})",
                      (shop, str(at).replace(" ", "T")[:19], *ok)).fetchone()[0]
        return float(n or 0)
    except sqlite3.Error:
        return 0


SELLING_DAYS = 7      # FBO-заказы за столько дней без подтверждённой приёмки — приёмка идёт, товар уже продаётся


def top_sales(c, shop, skus, since):
    """Продано штук (FBO, без отмен) с since по каждому SKU: {sku: шт}."""
    if not skus:
        return {}
    q = ",".join("?" * len(skus))
    st = "AND COALESCE(status, '') != 'cancelled' " if "status" in DM._columns(c, "hist_posting_item") else ""
    return {str(s): float(n or 0) for s, n in c.execute(
        f"SELECT sku, SUM(quantity) FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' AND date_msk >= ? {st}"
        f"AND sku IN ({q}) GROUP BY sku", (shop, since, *[int(x) for x in skus]))}


BATCH_KINDS = ("card", "flash")   # карты (Микро) и флешки (Юсб) ездят партиями — вне линеек это не обычные товары
PROFIT_DAYS = 30


def add_profit(path, shop, items, today):
    """it["profit"] — чистая прибыль за PROFIT_DAYS дней из «Статистики Ozon» (mart_daily_sku.profit, по датам
    начислений) по SKU строки; None — не посчитать (profit_why: no_data — начислений нет, no_cost — нет
    себестоимости части проданного: прибыль вышла бы завышенной)."""
    c = DM.connect(path)
    try:
        cols = DM._columns(c, "mart_daily_sku")
        need = {"shop", "sku", "date_msk", "profit"}
        miss = "COALESCE(cogs_missing_qty, 0)" if "cogs_missing_qty" in cols else "0"
        since = _iso(today - timedelta(days=PROFIT_DAYS))
        for it in items:
            it["profit"], it["profit_why"] = None, "no_data"
            ss = [int(x) for x in it["skus"] if str(x).isdigit()]
            if not need <= cols or not ss:
                continue
            n, total, lost = c.execute(
                f"SELECT COUNT(profit), SUM(profit), SUM({miss}) FROM mart_daily_sku WHERE shop = ? AND date_msk >= ? "
                f"AND date_msk <= ? AND sku IN ({','.join('?' * len(ss))})", (shop, since, _iso(today), *ss)).fetchone()
            if not n:
                continue
            if lost:
                it["profit_why"] = "no_cost"
            else:
                it["profit"], it["profit_why"] = round(total), None
    finally:
        c.close()


def top_kind(text):
    """Вид, который не берётся в топ товаров вне линеек: «card» (карты памяти — Микро), «flash» (флешки — Юсб),
    «powerbank» (повербанки — ПБ), иначе None. Регистраторы, камеры, геймпады и прочее — None, даже если в названии
    есть «карта памяти» или «USB» (комплект, разъём)."""
    n = str(text or "").lower().replace("ё", "е")
    if re.search(r"повер|павер|пауэр|power\s?bank|\bpb\b|\bпб\b|внешн\w* аккумулятор", n):
        return "powerbank"
    if re.search(r"регистратор|камер|видеонян|геймпад|джойстик|gamepad|joystick|\bcam\b|camera|icsee", n):
        return None
    if re.search(r"флеш|flash|usb[-\s]?накопител|накопител\w* usb", n):
        return "flash"
    if re.search(r"карт\w* памяти|micro\s?sd|\bsd\s?карт|sdxc|sdhc", n):
        return "card"
    return None


def top_names(c, shop, ss, skus, offers):
    """Текст для вида товара: название (из продаж, иначе справочник товаров) + артикул («10юсб», «12микро», «pb 3»)."""
    out = {s_: skus.get(s_) or "" for s_ in ss}
    no = [s_ for s_ in ss if not out[s_] and str(s_).isdigit()]
    if no and NB._has_table(c, "dim_product") and {"sku", "name"} <= DM._columns(c, "dim_product"):
        for s_, n in c.execute(f"SELECT sku, MAX(name) FROM dim_product WHERE shop = ? AND sku IN "
                               f"({','.join('?' * len(no))}) GROUP BY sku", (shop, *[int(x) for x in no])):
            out[str(s_)] = n or ""
    for s_ in ss:
        off = str(offers.get(s_) or "").lower()
        if re.search(r"\d\s*(микро|сд)|micro", off):
            off += " карта памяти"
        elif re.search(r"\d\s*юсб|usb", off):
            off += " флешка"
        elif re.search(r"^pb\b|\bpb\s*\d", off):
            off += " повербанк"
        out[s_] = (out[s_] + " " + off).strip()
    return out


def group_stock(c, shop, skus, last):
    """Остаток группы в последнем снимке: (на складах, в пути / в заявках)."""
    if not skus or not last:
        return 0, 0
    q = ",".join("?" * len(skus))
    row = c.execute(f"SELECT SUM(COALESCE(available, 0) + COALESCE(valid, 0)), SUM(COALESCE(transit, 0) + "
                    f"COALESCE(requested, 0) + COALESCE(replenishment, 0)) FROM snap_stock_cluster WHERE shop = ? AND "
                    f"date_msk = ? AND sku IN ({q})", (shop, last, *[int(x) for x in skus])).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def seller_price(c, shop, skus, since):
    """Средняя цена продавца за шт по заказам с since — для оценки упущенной выручки."""
    if "price" not in DM._columns(c, "hist_posting_item") or not skus:
        return None
    if len(skus) == 1:                              # по одному товару — одним чтением на все товары магазина
        got = NB._memo_get(("seller_price", shop, since), lambda: {str(s): (a, b) for s, a, b in c.execute(
            "SELECT sku, SUM(price * quantity), SUM(quantity) FROM hist_posting_item WHERE shop = ? AND "
            "scheme = 'FBO' AND date_msk >= ? AND price > 0 GROUP BY sku", (shop, since))}, NB._same)
        a, b = got.get(str(skus[0])) or (None, None)
        return a / b if b else None
    q = ",".join("?" * len(skus))
    row = c.execute(f"SELECT SUM(price * quantity), SUM(quantity) FROM hist_posting_item WHERE shop = ? AND "
                    f"scheme = 'FBO' AND date_msk >= ? AND price > 0 AND sku IN ({q})",
                    (shop, since, *[int(s) for s in skus])).fetchone()
    return row[0] / row[1] if row and row[1] else None


def fact_rate(orders, today, n, rules):
    """Продажи за последние n дней (до вчера), шт/день."""
    since = _iso(today - timedelta(days=n))
    tot = sum(float(q or 0) for d, _t, _f, cancelled, q in orders
              if since <= d < _iso(today) and not (cancelled and not rules["count_cancelled"]))
    return tot / n


def _sub_after(rows, orders, last, clusters):
    """Остатки устарели: из снимка вычитаются заказы после него (по кластеру отгрузки) — сначала «доступно»,
    потом «в пути». rows — строки остатков как у DM.load_sku. Возвращает (новые строки, вычтено шт)."""
    by = {}
    for d, _to, frm, _c, q in orders:
        if d > last:
            cl = DM.match_cluster(frm, clusters) if frm else None
            key = cl["id"] if cl else None
            by[key] = by.get(key, 0.0) + float(q or 0)
    total = sum(by.values())
    if not total:
        return rows, 0
    out = []
    unk = by.pop(None, 0.0)
    for r in rows:
        r = list(r)
        cl = DM.match_cluster(r[0], clusters)
        need = by.pop(cl["id"], 0.0) if cl else 0.0
        if unk and (r[1] or 0) > 0:                  # кластер отгрузки не известен — из любого, где есть
            t = min(unk, r[1] or 0)
            need += t
            unk -= t
        for i in (1, 4, 3):                          # доступно, в пути, в заявках
            t = min(need, r[i] or 0)
            r[i] = (r[i] or 0) - t
            need -= t
        out.append(tuple(r))
    return out, round(total)


# ------------------------------------------------------------------ заявки на поставку (ozon_data ≥ 1.9)
# Схема — ozondata/db.py (TABLES) «Статистики Ozon» 1.9.0: hist_supply_order — строка = поставка (order_id, supply_id),
# у заявки через вРЦ их несколько, по одной на кластер; hist_supply_order_item — состав поставки;
# витрины mart_supply_eta (что едет) и supply_lead_time (срок по кластерам за 60 дней).
SUPPLY_NEED = ("order_id", "supply_id", "cluster_id")
ITEM_NEED = ("order_id", "supply_id", "sku", "qty_declared")


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if n else None


def _col(cols, name, alias, fallback="NULL"):
    return f"{alias}.{name}" if name in cols else fallback


def supply_data(c, shop, today, clusters, skip=None, pct=None):
    """_supply_data; в memo() — один раз на магазин (свои заявки нужны и плану, и общему сроку). Результат не менять."""
    return NB._memo_get(("supply", shop, today, json.dumps([[x["id"], x["name"]] for x in clusters]),
                         json.dumps(skip), pct), lambda: _supply_data(c, shop, today, clusters, skip, pct), NB._same)


def _supply_data(c, shop, today, clusters, skip=None, pct=None):
    """Заявки FBO из «Статистики Ozon» 1.9: что едет (mart_supply_eta, иначе незакрытые поставки), срок поставки по
    кластеру (supply_lead_time, orders ≥ 3; иначе медиана created_date_msk → accepted_date за 60 дн. по поставкам)
    и все поставки (номера заявок, «ручная поставка появилась в Озоне»). Таблиц нет — None."""
    if not NB._has_table(c, "hist_supply_order") or not NB._has_table(c, "hist_supply_order_item"):
        return None
    oc, ic = DM._columns(c, "hist_supply_order"), DM._columns(c, "hist_supply_order_item")
    if any(x not in oc for x in SUPPLY_NEED) or any(x not in ic for x in ITEM_NEED):
        return None
    names = {x["id"]: x["name"] for x in clusters}
    by_name = {}

    def cid_of(cl_id, cl_name):
        if cl_id and str(cl_id) in names:
            return str(cl_id)
        if cl_name not in by_name:
            by_name[cl_name] = (DM.match_cluster(cl_name, clusters) if cl_name else None) or {}
        return by_name[cl_name].get("id") or (str(cl_id) if cl_id else None)

    eta = _col(oc, "eta_date", "o", _col(oc, "arrival_date", "o"))
    rows = c.execute(
        f"SELECT o.order_id, o.supply_id, {_col(oc, 'order_number', 'o')}, {_col(oc, 'created_date_msk', 'o')}, "
        f"{_col(oc, 'state', 'o')}, {_col(oc, 'supply_state', 'o')}, o.cluster_id, {_col(oc, 'cluster_name', 'o')}, "
        f"{_col(oc, 'storage_warehouse_name', 'o')}, {eta}, {_col(oc, 'accepted_date', 'o')}, "
        f"{_col(oc, 'is_closed', 'o', '0')}, i.sku, i.qty_declared, {_col(ic, 'qty_accepted', 'i')} "
        "FROM hist_supply_order o LEFT JOIN hist_supply_order_item i "
        "ON i.shop = o.shop AND i.order_id = o.order_id AND i.supply_id = o.supply_id WHERE o.shop = ?",
        (shop,)).fetchall()
    sups = {}
    for (oid, sid, num, created, state, sstate, cl_id, cl, wh, eta_d, acc, closed, sku, qty, _qa) in rows:
        cid = cid_of(cl_id, cl)
        x = sups.setdefault((oid, sid), {
            "id": oid, "supply_id": sid, "number": str(num or oid), "created": str(created or "")[:10],
            "status": sstate or state or "", "cluster_id": cid, "cluster": names.get(cid) or cl or wh or "",
            "date": str(eta_d or "")[:10] or None, "accepted": str(acc or "")[:10] or None,
            "closed": bool(closed), "items": {}})
        if sku is not None:
            x["items"][str(sku)] = x["items"].get(str(sku), 0) + int(qty or 0)
    nums = {}
    for x in sups.values():
        nums[str(x["id"])] = x["number"]
    # что едет
    open_ = []
    if NB._has_table(c, "mart_supply_eta"):
        mc = DM._columns(c, "mart_supply_eta")
        for sku, cl_id, cl, eta_d, stage, qty, oids in c.execute(
                f"SELECT sku, cluster_id, {_col(mc, 'cluster_name', 'm')}, eta_date, {_col(mc, 'stage', 'm')}, qty, "
                f"{_col(mc, 'order_ids', 'm')} FROM mart_supply_eta m WHERE shop = ? AND qty > 0", (shop,)):
            cid = cid_of(cl_id, cl)
            ids = [y.strip() for y in str(oids or "").split(",") if y.strip()]
            open_.append({"id": ids[0] if len(ids) == 1 else None, "order_ids": ids,
                          "number": ", ".join(nums.get(y, y) for y in ids), "cluster_id": cid,
                          "cluster": names.get(cid) or cl or "", "date": str(eta_d or "")[:10] or None,
                          "stage": stage or "", "items": {str(sku): int(qty or 0)}})
    if not open_:                                   # витрины нет или ещё не пересчитана — по поставкам
        open_ = [dict(x, order_ids=[str(x["id"])]) for x in sups.values() if not x["closed"] and not x["accepted"]]
    # срок поставки по кластерам
    since = _iso(today - timedelta(days=60))
    raw = {}
    for x in sups.values():
        if x["accepted"] and x["created"] and x["accepted"] >= since:
            raw.setdefault(x["cluster_id"], []).append(_days_between(x["created"], x["accepted"]))
    med = {cid: (_median(xs), len(xs)) for cid, xs in raw.items() if cid and len(xs) >= 3}
    if NB._has_table(c, "supply_lead_time"):
        for cl_id, n, md in c.execute("SELECT cluster_id, orders, median_days FROM supply_lead_time WHERE shop = ?",
                                      (shop,)):
            cid = cid_of(cl_id, None)
            if cid and md is not None and (n or 0) >= 3:
                med[cid] = (float(md), int(n))
    allx = [d for xs in raw.values() for d in xs]
    overall = (_median(allx), len(allx)) if len(allx) >= 3 else None
    # срок «отгрузка → продажа» (4.1.0): от «принято на точке отгрузки» до дня, когда товар начал появляться в продаже
    trips = transit_trips(c, shop, today, sups, skip)
    cl_trips = {}
    for t in trips:
        cl_trips.setdefault(t["cluster_id"], []).append(t)
    for cid, ts in cl_trips.items():
        if cid and len(ts) >= 3:
            med[cid] = (_median([t["days"] for t in ts]), len(ts))
    if len(trips) >= 3:
        pct = DM.DEFAULT_RULES["plan_lead_arrive_pct"] if pct is None else pct
        overall = (_wquant([(t["days"], t["qty"]) for t in trips], pct), len(trips))
    return {"open": open_, "lead": med, "lead_all": overall, "all": list(sups.values()), "trips": trips,
            "lead_how": "transit" if len(trips) >= 3 else "created"}


COMMON_LEAD_LINES = ("micro", "usb")     # у этих линеек срок поставки — общий по всем магазинам


def common_lead(c, today, clusters, skip=None, pct=None):
    """Срок «отгрузка → продажа» по всем магазинам базы: у каждого магазина — день, к которому в продаже
    `plan_lead_arrive_pct` % штук его поставок за 60 дней (≥ 3 поставок), итог — среднее по магазинам. Нет — None."""
    if not NB._has_table(c, "hist_supply_order"):
        return None
    per = {}
    for (s,) in c.execute("SELECT DISTINCT shop FROM hist_supply_order").fetchall():
        sd = supply_data(c, s, today, clusters, skip, pct)
        if sd and sd.get("lead_how") == "transit" and sd["lead_all"]:
            per[s] = sd["lead_all"][0]
    if not per:
        return None
    return {"days": round(sum(per.values()) / len(per), 1), "shops": {k: round(v, 1) for k, v in sorted(per.items())}}


def _wquant(pairs, pct):
    """День, к которому в продаже pct % штук (поставки с весом = штуки)."""
    pairs = sorted((d, w) for d, w in pairs if w > 0)
    tot = sum(w for _, w in pairs)
    acc = 0
    for d, w in pairs:
        acc += w
        if acc * 100 >= tot * float(pct):
            return d
    return None


def _msk_day(ts):
    """Время UTC «2026-12-10T21:30:00Z» → день по Москве; просто дата — как есть."""
    s = str(ts or "")
    if len(s) < 10:
        return None
    if len(s) < 16 or "T" not in s and " " not in s:
        return s[:10]
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return s[:10]
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return _iso((dt + timedelta(hours=3)).date())


def _msk_dt(ts):
    """Время UTC «2026-12-19T13:38:00Z» (как в «Статистике Ozon») → время по Москве без пояса; просто дата → None."""
    s = str(ts or "").strip()
    if len(s) < 16:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt + timedelta(hours=3)


def _hm(dt):
    """→ «19.12 16:38»."""
    return dt.strftime("%d.%m %H:%M") if dt else ""


def _last_order(c, shop):
    """(время последнего заказа FBO,). День заказа — тот же created_at по Москве, поэтому хватает двух последних дней."""
    day = c.execute("SELECT MAX(date_msk) FROM hist_posting_item WHERE shop = ?", (shop,)).fetchone()[0]
    try:
        since = _add(day, -1)
        row = c.execute("SELECT MAX(created_at) FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' AND "
                        "date_msk >= ?", (shop, since)).fetchone()
        if row[0]:
            return row
    except (TypeError, ValueError):
        pass
    return c.execute("SELECT MAX(created_at) FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO'",
                     (shop,)).fetchone()


def data_times(c, shop, skus=None):
    """По какое время загружены заказы и остатки (время МСК): заказы — последний успешный сбор «postings»
    (runs/run_methods «Статистики Ozon»), а если его нет или он раньше — последний заказ; остатки — snapshot_at
    последнего снимка: берётся самый старый из товаров skus (после обновления части товаров остальные не свежее).
    → (заказы, остатки), None — неизвестно."""
    orders = stock = None
    if "created_at" in DM._columns(c, "hist_posting_item"):
        row = NB._memo_get(("last_order", shop), lambda: _last_order(c, shop), tuple)
        orders = _msk_dt(row[0]) if row else None
    if NB._has_table(c, "run_methods") and {"collector", "started_at", "status"} <= DM._columns(c, "run_methods"):
        row = c.execute("SELECT MAX(started_at) FROM run_methods WHERE shop = ? AND collector = 'postings' "
                        "AND status = 'ok'", (shop,)).fetchone()
        run = _msk_dt(row[0]) if row and row[0] else None
        if run and (orders is None or run > orders):
            orders = run
    if "snapshot_at" in DM._columns(c, "snap_stock_cluster"):
        ids = [int(x) for x in skus or []]
        cond = f"AND sku IN ({','.join('?' * len(ids))})" if ids else ""
        row = c.execute(f"SELECT MIN(t) FROM (SELECT MAX(snapshot_at) t FROM snap_stock_cluster WHERE shop = ? AND "
                        f"date_msk = (SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ?) {cond} GROUP BY sku)",
                        (shop, shop, *ids)).fetchone()
        stock = _msk_dt(row[0]) if row else None
    return orders, stock


def _med(xs):
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if n else None


def recent_rates(c, shop, skus, var, s0, until, rules, stock_at=None):
    """Темп партии в продаже — по последним plan_recent_hours (48) полным часам до until (время МСК).
    Час суток сравнивается с тем же часом: сутки = сумма средних по 24 часам (ночь не тянет вниз, неполный день
    не занижает). Часы, когда цена для покупателя объёма отличалась от текущей больше чем на price_band_pct %, —
    с весом price_off_weight (как «По спросу»). Опт (≥ plan_bulk_units шт одного SKU в заказе) — отдельно: в расход
    остатка, не в доли спроса. Отменённое не расходует остаток. → None, если часов или штук мало (тогда — старый
    расчёт), иначе {cons: шт/сутки без опта и отмен, dem: спрос для долей, bulk: опт шт/сутки, prof: доли часов
    суток, changed: [что менялось], after: заказы после снимка остатков, from/to/hours/units}."""
    H = int(rules["plan_recent_hours"]) or 48
    end = until.replace(minute=0, second=0, microsecond=0)
    beg = max(end - timedelta(hours=H), datetime(s0.year, s0.month, s0.day))
    nh = int((end - beg).total_seconds() // 3600)
    cols = DM._columns(c, "hist_posting_item")
    if nh < 12 or "created_at" not in cols:
        return None
    cp = "i.customer_price" if "customer_price" in cols else "NULL"
    q = ",".join("?" * len(skus))
    rows = c.execute(
        f"SELECT i.sku, i.created_at, i.quantity, i.price, {cp}, "
        f"       (i.status = 'cancelled' OR COALESCE(p.status, '') = 'cancelled') "
        f"FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        f"WHERE i.shop = ? AND i.scheme = 'FBO' AND i.sku IN ({q})", (shop, *[int(x) for x in skus])).fetchall()
    bulk_n, cnt_c = float(rules["plan_bulk_units"]) or 3, bool(rules["count_cancelled"])
    band, off = float(rules["price_band_pct"]) / 100, float(rules["price_off_weight"])
    thr = float(rules["plan_price_change_pct"]) / 100
    vs = sorted(set(var.values()))
    prof, units = [0.0] * 24, 0.0
    hrs = {v: {} for v in vs}
    whole = {v: 0.0 for v in vs}
    seen = {v: [] for v in vs}
    after = {v: 0.0 for v in vs}
    pf = end - timedelta(days=7)
    # «платит» есть не у всех заказов (отчёт ЛК догружается позже) — у остальных: цена продавца × доля «платит»
    # ближайшего заказа того же объёма, где она есть (иначе цена продавца у всех — одна шкала)
    parsed = sorted(((dt, var.get(str(sku)), qty, price, cprice, canc) for sku, ts, qty, price, cprice, canc in rows
                     for dt in [_msk_dt(ts)] if dt is not None and var.get(str(sku)) is not None),
                    key=lambda r: [(x is not None, x) for x in r])     # «платит» известно не у всех: None — не число
    ratios = {}
    for dt, v, _q, price, cprice, _c in parsed:
        if price and cprice:
            ratios.setdefault(v, []).append((dt, float(cprice) / float(price)))

    def paid(v, dt, price, cprice):
        if cprice or not price:
            return float(cprice or 0)
        rs = ratios.get(v)
        if not rs:
            return float(price)
        i = bisect.bisect_right(rs, (dt, float("inf"))) - 1
        return float(price) * rs[max(0, i)][1]
    for dt, v, qty, price, cprice, canc in parsed:
        qty = float(qty or 0)
        big = qty >= bulk_n
        if stock_at and stock_at <= dt < until and not canc:
            after[v] += qty
        if dt >= end:
            continue
        if dt >= pf and not canc and not big:
            prof[dt.hour] += qty
        if dt < beg:
            continue
        h = int((dt - beg).total_seconds() // 3600)
        b = hrs[v].setdefault(h, [0.0, 0.0, [], []])
        if big:
            whole[v] += 0 if canc else qty
        else:
            b[0] += 0 if canc else qty
            b[1] += qty if (cnt_c or not canc) else 0
            units += 0 if canc else qty
        bp = paid(v, dt, price, cprice)
        if bp:
            b[2].append(bp)
            seen[v].append((dt, bp))
        if price:
            b[3].append(float(price))
    if units < float(rules["plan_recent_min_units"]):
        return None
    tp = sum(prof)
    prof = [x / tp for x in prof] if tp >= 50 else [1 / 24] * 24
    cons, dem, bulk, offh, changed = {}, {}, {}, {}, []
    for v in vs:
        last = [p for _, p in sorted(seen[v])[-10:]]
        cur = _med(last)
        nc, nd, den = [0.0] * 24, [0.0] * 24, [0.0] * 24
        offh[v] = 0
        for h in range(nh):
            sl = (beg + timedelta(hours=h)).hour
            b = hrs[v].get(h)
            w = 1.0
            if b and b[2] and cur and abs(_med(b[2]) / cur - 1) > band + 1e-9:
                w = off
                offh[v] += 1
            den[sl] += w
            if b:
                nc[sl] += w * b[0]
                nd[sl] += w * b[1]
        cov = [x for x in range(24) if den[x] > 0]
        pc = sum(prof[x] for x in cov) or 1.0
        cons[v] = sum(nc[x] / den[x] for x in cov) / pc
        dem[v] = sum(nd[x] / den[x] for x in cov) / pc
        bulk[v] = whole[v] * 24 / nh
        # цены менялись: цена продавца по часам (медиана часа) или цена покупателя первой и второй половины окна
        sel = [_med(b[3]) for _, b in sorted(hrs[v].items()) if b[3]]
        if sel and max(sel) / min(sel) - 1 > thr:
            a_, b_ = sel[0], sel[-1]
            changed.append(f"{v}: цена {fmt_int(a_)} → {fmt_int(b_)}" if abs(b_ / a_ - 1) > thr else
                           f"{v}: цена {fmt_int(min(sel))}–{fmt_int(max(sel))}")
            continue
        half = beg + timedelta(hours=nh / 2)
        a_ = _med([p for d, p in seen[v] if beg <= d < half])
        b_ = _med([p for d, p in seen[v] if half <= d < end])
        if a_ and b_ and abs(b_ / a_ - 1) > thr:
            changed.append(f"{v}: платит {fmt_int(a_)} → {fmt_int(b_)}")
    return {"cons": cons, "dem": dem, "bulk": bulk, "prof": prof, "changed": changed, "after": after,
            "off_hours": offh, "from": beg, "to": end, "hours": nh, "units": units}


def _in_skip(day, skip):
    md = day[5:10]
    for e in skip or []:
        a, b = str(e.get("from", "")), str(e.get("to", ""))
        if a and b and (a <= md <= b if a <= b else md >= a or md <= b):
            return True
    return False


def transit_trips(c, shop, today, sups, skip=None):
    """Поставки, дошедшие до склада за 60 дней: [{order_id, supply_id, cluster_id, start, end, days, qty, end_how}].
    Начало — «принято на точке отгрузки» (смена статуса ACCEPTED_AT_SUPPLY_WAREHOUSE в hist_supply_order_state,
    день по Москве; не застали — день таймслота, иначе первый поздний статус). Конец — первый снимок, где остаток
    вырос (supply_arrival.first_rise_date, самый ранний по SKU поставки); его нет — начало приёмки на складе
    (`accepted_date`), но только точное: `accepted_source` state_completed (программа застала заявку уже
    завершённой — это на неделю позже приёмки) не берётся. Поставки, отгруженные в `skip` (11.11–30.11), — тоже."""
    skip = DM.DEFAULT_RULES["plan_lead_skip"] if skip is None else skip
    rise = {}
    ac = DM._columns(c, "supply_arrival") if NB._has_table(c, "supply_arrival") else set()
    if "first_rise_date" in ac:
        # рост остатка — только у поставок с точным началом приёмки (смена статуса от Озона): у «later_state»
        # «Статистика» ищет рост от завершения заявки, и день «в продаже» выходит на неделю позже (4.4.1: у Discon
        # поставки 03–06.12 «появились» 15.12, срок 11 дней вместо 4)
        exact = " AND acceptance_started_source = 'ozon_state_time'" if "acceptance_started_source" in ac else ""
        for oid, sid, d in c.execute("SELECT order_id, supply_id, MIN(first_rise_date) FROM supply_arrival WHERE "
                                     "shop = ? AND first_rise_date IS NOT NULL AND first_rise_date != ''" + exact +
                                     " GROUP BY order_id, supply_id", (shop,)):
            rise[(str(oid), str(sid))] = str(d)[:10]
    late = ("IN_TRANSIT", "ACCEPTANCE_AT_STORAGE_WAREHOUSE", "REPORTS_CONFIRMATION_AWAITING", "REPORT_REJECTED",
            "COMPLETED")
    states = {}
    if NB._has_table(c, "hist_supply_order_state"):
        sc = DM._columns(c, "hist_supply_order_state")
        at = "COALESCE(NULLIF(state_updated_at, ''), seen_at)" if "seen_at" in sc else "state_updated_at"
        for oid, st, t in c.execute(f"SELECT order_id, state, {at} FROM hist_supply_order_state WHERE shop = ?", (shop,)):
            if t:
                states.setdefault(str(oid), {})[st] = _msk_day(t)
    oc = DM._columns(c, "hist_supply_order")
    slot, src = {}, {}
    for oid, sid, ts, asrc in c.execute(
            f"SELECT order_id, supply_id, {_col(oc, 'timeslot_from', 'o')}, {_col(oc, 'accepted_source', 'o')} "
            "FROM hist_supply_order o WHERE shop = ?", (shop,)):
        k = (str(oid), str(sid))
        if ts:
            slot[k] = str(ts)[:10]
        src[k] = asrc or ""
    since = _iso(today - timedelta(days=60))
    out = []
    for x in sups.values():
        k = (str(x["id"]), str(x["supply_id"]))
        end, how = rise.get(k), "sale"
        if not end and x["accepted"] and src.get(k) != "state_completed":
            end, how = x["accepted"], "acceptance"
        if not end or end < since or end > _iso(today):
            continue
        st = states.get(k[0], {})
        start = st.get("ACCEPTED_AT_SUPPLY_WAREHOUSE") or slot.get(k) or next(
            (st[s] for s in late if st.get(s)), None)
        if not start or start > end or _in_skip(start, skip):
            continue
        qty = sum(x["items"].values())
        out.append({"order_id": k[0], "supply_id": k[1], "number": x["number"], "cluster_id": x["cluster_id"],
                    "cluster": x["cluster"], "start": start, "end": end, "days": _days_between(start, end),
                    "qty": qty, "end_how": how})
    return out


NOT_ARRIVED = ("CANCELLED", "REJECTED_AT_SUPPLY_WAREHOUSE", "OVERDUE")   # заявка не доехала — не поставка


def months_back(today, n):
    """Тот же день n календарных месяцев назад (11.12 − 2 → 11.10; 30.04 − 2 → 28.02)."""
    y, m = today.year, today.month - int(n)
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, min(today.day, calendar.monthrange(y, m)[1]))


STATE_RU = {"DATA_FILLING": "заполнение данных", "READY_TO_SUPPLY": "готова к отгрузке",
            "ACCEPTED_AT_SUPPLY_WAREHOUSE": "принята в точке отгрузки", "IN_TRANSIT": "в пути",
            "ACCEPTANCE_AT_STORAGE_WAREHOUSE": "приёмка на складе", "REPORTS_CONFIRMATION_AWAITING": "ждёт согласования актов",
            "REPORT_REJECTED": "акт отклонён", "COMPLETED": "завершена", "REJECTED_AT_SUPPLY_WAREHOUSE": "отказано в приёмке",
            "CANCELLED": "отменена", "OVERDUE": "просрочена"}


def no_acceptance_detail(c, shop, skus):
    """Почему у SKU нет подтверждённой приёмки — по последней заявке с ними в «Статистике»: строка для причины."""
    ss = [int(x) for x in skus if str(x).isdigit()]
    if not ss or not NB._has_table(c, "hist_supply_order") or not NB._has_table(c, "hist_supply_order_item"):
        return ""
    oc = DM._columns(c, "hist_supply_order")
    col = lambda n: f"o.{n}" if n in oc else "NULL"
    ph = ",".join("?" * len(ss))
    r = c.execute(
        f"SELECT {col('order_number')}, {col('created_at')}, {col('state')}, {col('accepted_date')}, "
        f"(SELECT SUM(j.qty_accepted) FROM hist_supply_order_item j WHERE j.shop = o.shop AND j.order_id = o.order_id "
        f"AND j.supply_id = o.supply_id) FROM hist_supply_order o WHERE o.shop = ? AND EXISTS (SELECT 1 FROM "
        f"hist_supply_order_item i WHERE i.shop = o.shop AND i.order_id = o.order_id AND i.supply_id = o.supply_id "
        f"AND i.sku IN ({ph})) ORDER BY {col('created_at')} DESC, o.order_id DESC LIMIT 1", [shop] + ss).fetchone()
    if not r:
        return "в «Статистике» нет ни одной заявки с этими товарами"
    num, made, st, accd, qacc = r
    head = f"последняя заявка {num or ''}".rstrip() + (f" от {_dmy(str(made)[:10])}" if made else "")
    st_ru = STATE_RU.get(st or "", st or "статус неизвестен")
    if st in NOT_ARRIVED:
        return f"{head}: {st_ru}"
    if not accd:
        return f"{head}: «{st_ru}», дата приёмки не записана"
    return f"{head}: «{st_ru}», принято {qacc if qacc is not None else '?'} шт"


def last_acceptance(c, shop, today):
    """Последняя подтверждённая приёмка на складе Озона по SKU: {sku: "ГГГГ-ММ-ДД"} — день приёмки поставки
    (hist_supply_order.accepted_date, иначе supply_arrival.acceptance_started_date), в которой этот SKU был.
    Не считаются: отменённые, отклонённые и просроченные заявки, SKU, которого по акту принято 0 шт, приёмка позже
    дня расчёта. Продажи и возвраты срок не продлевают — их здесь нет. Таблиц заявок нет — None."""
    if not NB._has_table(c, "hist_supply_order") or not NB._has_table(c, "hist_supply_order_item"):
        return None
    oc, ic = DM._columns(c, "hist_supply_order"), DM._columns(c, "hist_supply_order_item")
    if any(x not in oc for x in ("order_id", "supply_id")) or "sku" not in ic:
        return None
    t = _iso(today)
    out = {}
    bad = ",".join("?" * len(NOT_ARRIVED))
    cond, args = ["o.shop = ?"], [shop]
    for col in ("state", "supply_state"):
        if col in oc:
            cond.append(f"COALESCE(o.{col}, '') NOT IN ({bad})")
            args += list(NOT_ARRIVED)
    if "qty_accepted" in ic:
        cond.append("(i.qty_accepted IS NULL OR i.qty_accepted > 0)")
    if "accepted_date" in oc:
        for sku, d in c.execute(
                "SELECT i.sku, MAX(substr(o.accepted_date, 1, 10)) FROM hist_supply_order o JOIN hist_supply_order_item i "
                "ON i.shop = o.shop AND i.order_id = o.order_id AND i.supply_id = o.supply_id "
                f"WHERE {' AND '.join(cond)} AND o.accepted_date IS NOT NULL AND substr(o.accepted_date, 1, 10) <= ? "
                "GROUP BY i.sku", args + [t]):
            if d:
                out[str(sku)] = d
    if NB._has_table(c, "supply_arrival") and "acceptance_started_date" in DM._columns(c, "supply_arrival"):
        ac = DM._columns(c, "supply_arrival")
        st = f"AND COALESCE(a.state, '') NOT IN ({bad}) " if "state" in ac else ""
        for sku, d in c.execute(
                "SELECT a.sku, MAX(substr(a.acceptance_started_date, 1, 10)) FROM supply_arrival a WHERE a.shop = ? "
                f"{st}AND a.acceptance_started_date IS NOT NULL AND substr(a.acceptance_started_date, 1, 10) <= ? "
                "GROUP BY a.sku", [shop] + (list(NOT_ARRIVED) if st else []) + [t]):
            if d and d > out.get(str(sku), ""):
                # приёмка началась, но акт сказал «0 шт» — такую поставку не считаем
                if "qty_accepted" in ic and c.execute(
                        "SELECT 1 FROM hist_supply_order_item i JOIN supply_arrival a ON a.shop = i.shop AND "
                        "a.order_id = i.order_id AND a.supply_id = i.supply_id AND a.sku = i.sku WHERE a.shop = ? "
                        "AND a.sku = ? AND substr(a.acceptance_started_date, 1, 10) = ? AND i.qty_accepted = 0",
                        (shop, sku, d)).fetchone():
                    continue
                out[str(sku)] = d
    return out


def accepted_qty(c, shop, skus):
    """Сколько штук партии принято на склады Озона по заявкам (hist_supply_order_item.qty_accepted), без отменённых,
    отклонённых и просроченных заявок. → (штук, сколько заявок ещё без акта) или (None, 0), если данных нет."""
    if not skus or not NB._has_table(c, "hist_supply_order") or not NB._has_table(c, "hist_supply_order_item"):
        return None, 0
    oc, ic = DM._columns(c, "hist_supply_order"), DM._columns(c, "hist_supply_order_item")
    if "qty_accepted" not in ic or any(x not in oc for x in ("order_id", "supply_id")):
        return None, 0
    bad = ",".join("?" * len(NOT_ARRIVED))
    cond, args = ["o.shop = ?", f"i.sku IN ({','.join('?' * len(skus))})"], [shop, *[int(x) for x in skus]]
    for col in ("state", "supply_state"):
        if col in oc:
            cond.append(f"COALESCE(o.{col}, '') NOT IN ({bad})")
            args += list(NOT_ARRIVED)
    row = c.execute("SELECT SUM(i.qty_accepted), SUM(i.qty_accepted IS NULL) FROM hist_supply_order o "
                    "JOIN hist_supply_order_item i ON i.shop = o.shop AND i.order_id = o.order_id "
                    f"AND i.supply_id = o.supply_id WHERE {' AND '.join(cond)}", args).fetchone()
    if not row or not row[0]:
        return None, int(row[1] or 0) if row else 0
    return int(row[0]), int(row[1] or 0)


def offer_ids(c, shop, prods=None):
    """Артикул продавца по SKU: из заявок, групп «Статистики Ozon», товаров магазина."""
    out = {}
    for s_, p in (prods or {}).items():
        if p.get("offer_id"):
            out[str(s_)] = str(p["offer_id"])
    for tbl in ("sku_groups", "hist_supply_order_item"):
        if NB._has_table(c, tbl) and "offer_id" in DM._columns(c, tbl):
            for sku, off in c.execute(f"SELECT sku, MAX(offer_id) FROM {tbl} WHERE shop = ? AND offer_id IS NOT NULL "
                                      "AND offer_id <> '' GROUP BY sku", (shop,)):
                out[str(sku)] = str(off)
    return out


def _offers_text(offs, n=3):
    return ", ".join(offs[:n]) + (f" и ещё {len(offs) - n}" if len(offs) > n else "")


def lead_for(sup, rules, cid=None):
    """Срок поставки кластера: по его заявкам (медиана, ≥ 3), иначе общий срок магазина по заявкам (≥ 3 поставок,
    4.4.0: у SRD поставки разбросаны по кластерам по 1–2, и брались 7 дней настройки вместо 5 по заявкам),
    иначе lead_time_days. → (дней, откуда)."""
    if sup and cid in sup["lead"]:
        return sup["lead"][cid][0], "по заявкам"
    if sup and sup.get("lead_all"):
        return float(sup["lead_all"][0]), "по заявкам магазина"
    return float(rules["lead_time_days"]), "настройка"


def inbound_of(sup, skus, way_by_cluster, clusters):
    """«Что едет» по товару: незакрытые заявки Озона (с датой таймслота) + «в пути / в заявках» по снимку, которых
    нет в заявках, — «дата неизвестна». way_by_cluster: {cluster_id: шт} из снимка."""
    out, by_cl = [], {}
    for x in (sup or {}).get("open", []):
        q = sum(v for s, v in x["items"].items() if s in skus)
        if q > 0:
            out.append({"date": x["date"], "qty": q, "what": x["cluster"], "number": x["number"], "src": "ozon",
                        "cluster_id": x["cluster_id"], "order_ids": x.get("order_ids") or [],
                        "stage": x.get("stage") or ""})
            by_cl[x["cluster_id"]] = by_cl.get(x["cluster_id"], 0) + q
    names = {c["id"]: c["name"] for c in clusters}
    for cid, w in way_by_cluster.items():
        rest = w - by_cl.get(cid, 0)
        if rest > 0:
            out.append({"date": None, "qty": int(rest), "what": names.get(cid, ""), "src": "snapshot",
                        "cluster_id": cid})
    out.sort(key=lambda x: (x["date"] is None, x["date"] or "", x["what"]))
    return out


# ------------------------------------------------------------------ товар на карточке
def plan_card(c, shop, sku, name, prod, clusters, rules, today, last, stale, warnings, sup=None):
    W = int(rules["demand_window_days"])
    since, until = _iso(today - timedelta(days=W)), _iso(today - timedelta(days=1))
    orders, daily, _last, stock, by_cl = DM.load_sku(c, shop, sku, since, until)
    sub = 0
    if stale and last:
        stock, sub = _sub_after(stock, orders, last, clusters)
    prices = DM.load_prices(c, shop, sku, since, until)
    w = []
    est = None
    p = dict(prod or {}, sku=sku, qty=0, name=(prod or {}).get("short") or name or sku, full_name=name)
    res = DM.plan_sku(p, clusters, rules, orders, daily, stock, today, w, set(), by_cl, prices, est,
                      seller=DM.load_seller_prices(c, shop, sku, since, until))
    rf = res["returns_factor"]
    rows = res["rows"]
    dem = sum(r["demand"] for r in rows.values())
    have = {k: r["now"] + r["way"] + r["ret"] * rf for k, r in rows.items()}
    total = sum(have.values())
    cst = DM.cluster_stock(by_cl, clusters)
    cl_out = []
    for k, r in rows.items():
        d = r["demand"]
        own_off = 0                                  # дней подряд (до последнего снимка) без своего товара
        for i in range(1, 60):
            day = _iso(today - timedelta(days=i))
            if day not in cst:
                if i > 2:
                    break
                continue
            if cst[day].get(k, 0) > 0:
                break
            own_off += 1
        days = have[k] / d if d > 0 else None
        st = ("none" if d > 0 and r["now"] + r["way"] <= 0 else
              "frozen" if have[k] > 0 and (days is None or days > float(rules["plan_frozen_days"])) else
              "low" if days is not None and days < float(rules["lead_time_days"]) else "ok")
        ld, lsrc = lead_for(sup, rules, k)
        ro = _date_after(today, days) if days is not None else None
        cl_out.append({"id": k, "name": r["name"], "demand": round(d, 2), "share": round(d / dem * 100, 1) if dem else 0,
                       "now": r["now"], "way": r["way"], "ret": r["ret"], "have": round(have[k]),
                       "days": round(days, 1) if days is not None else None, "runout": ro,
                       "lead": ld, "lead_src": lsrc,
                       "order_by": _add(ro, -int(math.ceil(ld)) - int(rules["plan_buffer_days"])) if ro else None,
                       "status": st, "own_off": own_off})
    cl_out.sort(key=lambda x: -x["demand"])
    days_all = total / dem if dem > 0 else None
    # «кончится»: кластеры без своего товара вместе дают ≥ soldout_out_share % спроса (как у партий);
    # лишнее в одном кластере другие не закрывает
    need = float(rules["soldout_out_share"]) / 100
    days_left, gone = None, 0.0
    for t_, d in sorted((have[k] / r["demand"], r["demand"]) for k, r in rows.items() if r["demand"] > 0):
        gone += d / dem
        if gone >= need - 1e-9:
            days_left = max(0.0, t_)
            break
    caps = [(r["demand"], have[k]) for k, r in rows.items() if r["demand"] > 0]

    def sell(j):                                    # продажи в день j: каждый кластер — пока есть свой товар
        return sum(min(d, max(0.0, h - d * j)) for d, h in caps)
    # цена менялась за последние дни, а продаётся заметно иначе, чем по расчёту
    fact = None
    d3 = fact_rate(orders, today, 3, rules)
    p3 = _median([v for k_, v in prices.items() if k_ >= _iso(today - timedelta(days=3))])
    pb = _median([v for k_, v in prices.items() if _iso(today - timedelta(days=10)) <= k_ < _iso(today - timedelta(days=3))])
    if p3 and pb and abs(p3 - pb) / pb > float(rules["price_band_pct"]) / 100 and dem > 0 and d3 > 0 \
            and abs(d3 - dem) / min(d3, dem) > 0.2 and days_left is not None:
        fd = days_left * dem / d3
        fact = {"rate": round(d3, 1), "days": round(fd, 1), "runout": _date_after(today, fd),
                "price_was": round(pb), "price_now": round(p3)}
        warnings.append(f"После смены цены ({round(pb)} → {round(p3)} ₽) продаётся {round(d3)} шт/д, расчёт "
                        f"{round(dem)} — дата может быть {'позже' if d3 < dem else 'раньше'}: по факту 3 дн. "
                        f"кончится {_dm(fact['runout'])}")
    big = [x for x in cl_out if x["share"] >= BIG_CLUSTER * 100 and x["days"] is not None]
    first = min(big, key=lambda x: x["days"]) if big else None
    for x in cl_out:
        if x["status"] == "none" and x["share"] >= 3:
            warnings.append(f"{x['name']}: своего товара нет"
                            + (f" уже {x['own_off']} дн." if x["own_off"] >= 2 else "")
                            + " — заказы везут издалека, продажи там падают")
        elif x["status"] == "low" and x["share"] >= 3:
            warnings.append(f"{x['name']}: кончится через {_num(x['days'])} дн. ({_dm(x['runout'])}), "
                            f"спрос {_num(x['demand'])} шт/д")
    frozen = [x for x in cl_out if x["status"] == "frozen" and x["have"] >= 20]
    if frozen:
        warnings.append("Заморожено (запас больше " + f"{rules['plan_frozen_days']} дн.): "
                        + ", ".join(f"{x['name']} {x['have']} шт" + (f" на {round(x['days'])} дн." if x["days"] else "")
                                    for x in frozen) + " — можно не возить туда / перераспределить")
    if sub:
        warnings.append(f"Остатки — по снимку {_dmy(last)} минус {sub} шт заказов после него")
    # срок поставки товара — средний по спросу из сроков кластеров (свой срок у кластера — по заявкам)
    lw = [(x["lead"], x["demand"], x["lead_src"]) for x in cl_out if x["demand"] > 0]
    lead = sum(a * b for a, b, _ in lw) / sum(b for _, b, _ in lw) if lw else float(rules["lead_time_days"])
    srcs = {z for _, _, z in lw}
    lead_src = (srcs.pop() if len(srcs) == 1 else "по заявкам" if all(z.startswith("по заявкам") for z in srcs)
                else "по заявкам и настройке") if srcs else "настройка"
    inbound = inbound_of(sup, {sku}, {x["id"]: x["way"] for x in cl_out if x["way"]}, clusters)
    for x in cl_out:                               # заявка приедет позже, чем кончится в кластере
        got = [i for i in inbound if i["cluster_id"] == x["id"] and i["date"]]
        avail = (x["now"] + x["ret"] * rf) / x["demand"] if x["demand"] > 0 else None
        if got and avail is not None and x["share"] >= 3:
            arr = min(i["date"] for i in got)
            end = _date_after(today, avail)
            if end < arr:
                warnings.append(f"{x['name']}: кончится {_dm(end)}, заявка {got[0].get('number') or ''} приедет "
                                f"{_dm(arr)} — разрыв {_days_between(end, arr)} дн.".replace("  ", " "))
    skip = DM.blocked_clusters(rules, clusters, today)   # куда не возим — туда и не закупаем (как «По спросу»)
    need30 = sum(max(0.0, r["demand"] * 30 - r["arrival"]) for k, r in rows.items() if r["demand"] > 0 and k not in skip)
    step = DM.buy_step(p, rules)
    hist = sorted((d, v) for d, v in daily.items())[-30:]
    return {
        "kind": "card", "rf": rf,
        "stock": {"now": sum(r["now"] for r in rows.values()), "way": sum(r["way"] for r in rows.values()),
                  "ret": sum(r["ret"] for r in rows.values()), "total": round(total)},
        "sales": {"d3": round(fact_rate(orders, today, 3, rules), 1), "d7": round(fact_rate(orders, today, 7, rules), 1),
                  "calc": round(dem, 1)},
        "rate": dem, "days_left": days_left, "days_all": days_all, "fact": fact, "clusters": cl_out,
        "first": {"what": first["name"], "days": first["days"], "date": first["runout"]} if first else None,
        "suggest": {"qty": int(math.ceil(need30 / step)) * step if need30 > 0 else 0, "days": 30},
        "history": hist, "demand_warnings": w, "price": res.get("price"),
        "lead": {"days": round(lead, 1), "src": lead_src}, "inbound_ozon": inbound,
        "forecast_fn": sell,                          # шт/день на день j от сегодня
        "lost_fn": lambda j: max(0.0, dem - sell(j)),
    }


def _num(v):
    return f"{v:.1f}".rstrip("0").rstrip(".").replace(".", ",") if isinstance(v, float) else str(v)


# ------------------------------------------------------------------ партия
def group_start(G, key, starts, rules, pb=False):
    """Старт партии: batch_start «Статистики Ozon», иначе как в «Новой партии»; у ПБ — иначе первая продажа."""
    if starts.get(key):
        return starts[key], "«Статистика Ozon» (batch_start)"
    start, how = NB.start_of(G, rules, key, []) if G["orders"] else (None, None)
    if not start and pb and G["orders"]:
        return min(str(o[1]) for o in G["orders"]), "первая продажа"
    return start, how


def pb_curve(c, shop, keys, starts, rules, today):
    """Кривая прошлых партий ПБ: средние продажи по дням от старта (без отмен, если count_cancelled выкл.) — по
    партиям с 6+ днями продаж, до 3 самых свежих; доли цветов — по их продажам. → (кривая, {цвет: доля}, ключи)."""
    D = int(rules["max_days"])
    refs = []
    for k in keys:
        G = NB._load_group(c, shop, k)
        if not G:
            continue
        start, _how = group_start(G, k, starts, rules, pb=True)
        if not start:
            continue
        s0 = date.fromisoformat(start)
        n = min(D, (today - s0).days)
        if n <= 0:
            continue
        day, col = [0.0] * n, {}
        offers = G.get("offers") or {}
        for sku, d, _ts, _p, qty, name, cancelled, *_ in G["orders"]:
            j = (date.fromisoformat(d) - s0).days
            if cancelled and not rules["count_cancelled"]:
                continue
            if 0 <= j < n:
                day[j] += float(qty or 0)
                v = color_of(name, offers.get(str(sku))) or "—"
                col[v] = col.get(v, 0.0) + float(qty or 0)
        if sum(1 for x in day if x > 0) >= 6:
            refs.append((start, k, day, col))
    refs = sorted(refs)[-3:]
    if not refs:
        return None, {}, []
    L = max(len(r[2]) for r in refs)
    curve = []
    for j in range(L):
        xs = [r[2][j] for r in refs if j < len(r[2])]
        curve.append(sum(xs) / len(xs))
    tot = {}
    for r in refs:
        for v, q in r[3].items():
            tot[v] = tot.get(v, 0.0) + q
    s_ = sum(tot.values()) or 1
    return curve, {v: q / s_ for v, q in tot.items()}, [r[1] for r in refs]


def plan_batch(c, shop, key, skus, names, profile, path, clusters, rules, today, last, stale, warnings, starts,
               sup=None, light=False, pb=None, data=None):
    """light — старая партия линейки (хвост): без кривой образцов (самое долгое), прогноз от последних 3 дней.
    pb — партия повербанков: {"refs": ключи прошлых партий ПБ}; варианты — цвета, кривая — pb_curve.
    data — (заказы до, остатки на) из data_times: тогда темп — по последним 48 ч (recent_rates), см. там."""
    W = int(rules["demand_window_days"])
    since, until = _iso(today - timedelta(days=W)), _iso(today - timedelta(days=1))
    G = NB._load_group(c, shop, key)
    if not G:
        return None
    start, how = group_start(G, key, starts, rules, pb=pb is not None)
    if not start:
        return None
    s0 = date.fromisoformat(start)
    age = (today - s0).days
    offers = G.get("offers") or {}
    if pb is not None:
        var = {s: color_of(names.get(s), offers.get(s)) or "—" for s in G["skus"]}
    else:
        var = {s: NB.variant(names.get(s)) or NB.variant(offers.get(s)) or s for s in G["skus"]}
    # фактические продажи по дням от старта и по объёмам
    act, by_v, by_v7, sold = [0.0] * max(0, age), {}, {}, 0.0      # sold — без отмен: отменённое вернулось в остаток
    for sku, d, _ts, _price, qty, _name, cancelled, *_ in G["orders"]:
        k = (date.fromisoformat(d) - s0).days
        if 0 <= k < age and not cancelled:
            sold += float(qty or 0)
        if cancelled and not rules["count_cancelled"]:
            continue
        if 0 <= k < age:
            act[k] += float(qty or 0)
            if k >= age - 3:
                by_v[var[str(sku)]] = by_v.get(var[str(sku)], 0.0) + float(qty or 0)
            if k >= age - 7:
                by_v7[var[str(sku)]] = by_v7.get(var[str(sku)], 0.0) + float(qty or 0)
    # остатки по SKU (последний снимок; устарел — минус заказы после него)
    vols, hist = {}, {}
    rf_own = [float(profile.get("products", {}).get(s, {}).get("returns_factor"))
              for s in G["skus"] if profile.get("products", {}).get(s, {}).get("returns_factor") not in (None, "")]
    rf = rf_own[0] if rf_own else float(rules["returns_factor"])
    sub_tot = 0
    way_cl = {}
    for s in G["skus"]:
        orders, daily, _l, stock, by_cl = DM.load_sku(c, shop, s, since, until)
        if stale and last:
            stock, sub = _sub_after(stock, orders, last, clusters)
            sub_tot += sub
        v = var[s]
        x = vols.setdefault(v, {"variant": v, "skus": [], "now": 0, "way": 0, "ret": 0})
        x["skus"].append(s)
        for _n, avail, valid, req, tr, repl, _ads, ret in stock:
            x["now"] += (avail or 0) + ((valid or 0) if rules["stock_include_valid"] else 0)
            x["way"] += (req or 0) + (tr or 0) + (repl or 0)
            x["ret"] += ret or 0
            m = DM.match_cluster(_n, clusters)
            if m and (req or 0) + (tr or 0) + (repl or 0):
                way_cl[m["id"]] = way_cl.get(m["id"], 0) + (req or 0) + (tr or 0) + (repl or 0)
        for d, n in daily.items():
            hist[d] = hist.get(d, 0) + n
    # кривая образцов (как в «Новой партии»): образцы подбираются сами, кроме самой партии
    prods = [{"sku": s, "name": names.get(s) or var[s], "full_name": names.get(s) or ""} for s in G["skus"]]
    curve, shares_ref, ref_keys, size_next, nb_err = None, {}, [], None, None
    try:
        if light:
            raise DM.DemandError("старая партия линейки")
        if pb is not None:
            curve, shares_ref, ref_keys = pb_curve(c, shop, pb["refs"], starts, rules, today)
            if not curve:
                raise DM.DemandError("нет прошлой партии ПБ с 6+ днями продаж")
            size_next = int(round(sum(curve[:int(rules["target_days"])]) / float(rules["sell_through"])))
        else:
            r = NB.plan(dict(profile, calc_rules=rules), prods, clusters, [], rules=rules, today=today, path=path)
            curve, ref_keys, size_next = r["curve"], r["size_refs"], r["size"]
            shares_ref = {v: x / 100 for v, x in r["shares_avg"].items()}
    except DM.DemandError as e:
        nb_err = str(e)
    k = None
    if curve and age > 0:
        ref_sum = sum(curve[j] for j in range(min(age, len(curve))))
        k = sum(act) / ref_sum if ref_sum else None
    tail_lvl = (sum(curve[-2:]) / len(curve[-2:])) if curve else None
    decay = float(rules["soldout_decay"])
    nr = 7 if pb is not None else 3                  # ПБ без прошлых партий — от продаж за 7 дней
    recent = (sum(act[-nr:]) / len(act[-nr:])) if act[-nr:] else 0.0

    def rate(j):
        """Прогноз продаж партии, шт/день, на день j от сегодня."""
        n = age + j
        if curve and k:
            base = curve[n] if n < len(curve) else tail_lvl * decay ** (n - len(curve) + 1)
            return k * base
        return recent * decay ** (j + 1)              # образцов нет — от последних 3 дней, со спадом
    if nb_err and not light and not (data and data[0]):
        warnings.append(f"Кривая образцов не посчитана ({nb_err}) — прогноз от продаж последних {nr} дней со спадом "
                        f"× {_num(decay)} в день")
    # доли объёмов: свои за последние 3 дня (≥ 100 шт), иначе образцов
    n3 = sum(by_v.values())
    n7 = sum(by_v7.values())
    if pb is not None:                               # ПБ: доли цветов прошлых партий, иначе свои за 7 дней
        ref_ok = sum(shares_ref.get(v, 0.0) for v in vols) > 0
        if ref_ok:
            shares = {v: shares_ref.get(v, 0.0) for v in vols}
            s_ = sum(shares.values())
            shares, share_src = {v: x / s_ for v, x in shares.items()}, "прошлых партий ПБ"
        elif n7 > 0:
            shares, share_src = {v: by_v7.get(v, 0.0) / n7 for v in vols}, "свои за 7 дней"
        else:
            shares, share_src = {v: 1 / len(vols) for v in vols}, "поровну"
    elif n3 >= 100:
        shares, share_src = {v: by_v.get(v, 0.0) / n3 for v in vols}, "свои за 3 дня"
    elif shares_ref:
        shares, share_src = {v: shares_ref.get(v, 0.0) for v in vols}, "образцов"
        s = sum(shares.values()) or 1
        shares = {v: x / s for v, x in shares.items()}
    else:
        shares, share_src = {v: 1 / len(vols) for v in vols}, "поровну"
    low = float(rules["plan_low_units"])
    # партия в продаже: темп по последним часам (если заказов с временем достаточно)
    until, stock_at = data or (None, None)
    if stock_at:
        stock_at = data_times(c, shop, G["skus"])[1] or stock_at
    fresh = recent_rates(c, shop, G["skus"], var, s0, until, rules, None if stale else stock_at) \
        if until and not light and age > 0 else None
    if nb_err and not light and data and data[0]:
        warnings.append(f"Кривая образцов не посчитана ({nb_err}) — прогноз по темпу последних часов" if fresh else
                        f"Кривая образцов не посчитана ({nb_err}) — прогноз от продаж последних {nr} дней со спадом "
                        f"× {_num(decay)} в день")
    if fresh:
        for v, n_ in fresh["after"].items():          # снимок остатков раньше последних заказов — минус они
            if n_ and v in vols:
                vols[v]["now"] = max(0, vols[v]["now"] - n_)
        if not stale and stock_at and sum(fresh["after"].values()):
            warnings.append(f"Остатки — снимок {_hm(stock_at)} минус {fmt_int(sum(fresh['after'].values()))} шт "
                            f"заказов после него")
    total = sum(x["now"] + x["way"] + x["ret"] * rf for x in vols.values())
    # прогноз по дням и объёмам: объём продаёт свою долю, пока у него есть товар; кончившийся объём не продаёт
    order = sorted(vols) if pb is not None else sorted(vols, key=NB.vol_key)
    left = {v: vols[v]["now"] + vols[v]["way"] + vols[v]["ret"] * rf for v in order}
    now_left = {v: float(vols[v]["now"]) for v in order}
    out_d = {v: None for v in order}
    low_d = {v: (_iso(today) if vols[v]["now"] < low else None) for v in order}
    capped, cum, want_day = [0.0] * 120, [], [0.0] * 120
    pre, mode, fhow, vrate = 0.0, None, None, None
    if fresh:
        # по часам от момента данных: объём — свой темп (без опта) × доля часа суток + опт ровно по суткам
        t00 = datetime(today.year, today.month, today.day)
        origin = max(until, stock_at) if stock_at and not stale else until
        dem = fresh["dem"]
        sd = sum(dem.get(v, 0.0) for v in order) or 1.0
        shares = {v: dem.get(v, 0.0) / sd for v in order}
        share_src = f"свои за {fresh['hours']} ч (без опта)"
        decay = float(rules["soldout_decay"])
        mid = fresh["to"] - timedelta(hours=fresh["hours"] / 2)

        def cv(n):
            return curve[n] if n < len(curve) else tail_lvl * decay ** (n - len(curve) + 1)
        if fresh["changed"]:
            mode = "flat"
            fhow = (f"по последним {fresh['hours']} ч (цены менялись: " + "; ".join(fresh["changed"][:3]) +
                   ("…" if len(fresh["changed"]) > 3 else "") + ")")
        elif curve and k:
            mode = "curve"
            base = cv((mid.date() - s0).days) or 1.0
            fhow = f"темп последних {fresh['hours']} ч × кривая образцов (цены 2 суток не менялись)"
        else:
            mode = "decay"
            fhow = f"темп последних {fresh['hours']} ч со спадом × {_num(decay)} в день (цены не менялись, образцов нет)"

        def factor(t):
            if mode == "curve":
                return min(1.5, cv((t.date() - s0).days) / base)
            if mode == "decay":
                return decay ** max(0.0, (t - fresh["to"]).total_seconds() / 86400)
            return 1.0
        vrate = {v: fresh["cons"].get(v, 0.0) + fresh["bulk"].get(v, 0.0) for v in order}
        prof = fresh["prof"]
        t = origin
        for _ in range(120 * 24 + 24):
            nxt = (t + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
            frac = (nxt - t).total_seconds() / 3600
            j = (t.date() - today).days
            if j >= 120:
                break
            f = factor(t)
            for v in order:
                want = (fresh["cons"].get(v, 0.0) * prof[t.hour] + fresh["bulk"].get(v, 0.0) / 24) * f * frac
                got = min(want, max(0.0, left[v]))
                if out_d[v] is None and want > 0 and got < want - 1e-9:
                    out_d[v] = (t - t00).total_seconds() / 86400 + frac * (got / want) / 24
                left[v] -= got
                now_left[v] -= got
                if low_d[v] is None and now_left[v] < low:
                    low_d[v] = _iso(max(today, t.date()))
                if j < 0:
                    pre += got
                else:
                    capped[j] += got
                    want_day[j] += want
            t = nxt
        acc = pre
        for x in capped:
            acc += x
            cum.append(acc)

        def rate(j):
            return want_day[j] if 0 <= j < len(want_day) else 0.0
    else:
        capped, acc = [], 0.0
        for j in range(120):
            day_tot = 0.0
            for v in order:
                want = rate(j) * shares.get(v, 0.0)
                got = min(want, left[v])
                if out_d[v] is None and want > 0 and got < want - 1e-9:
                    out_d[v] = j + (got / want)
                left[v] -= got
                now_left[v] -= got
                if low_d[v] is None and now_left[v] < low:
                    low_d[v] = _iso(today + timedelta(days=j))
                day_tot += got
            capped.append(day_tot)
            acc += day_tot
            cum.append(acc)
    out_d = {v: (max(0.0, d) if d is not None else None) for v, d in out_d.items()}
    # партия кончилась: кончившиеся объёмы вместе — не меньше soldout_out_share % долей (как в «Новой партии»)
    # или товара не осталось
    need = float(rules["soldout_out_share"]) / 100
    days_left, gone = None, 0.0
    for t_, v in sorted((d, v) for v, d in out_d.items() if d is not None):
        gone += shares.get(v, 0.0)
        if gone >= need - 1e-9:
            days_left = t_
            break
    vol_out = []
    for v in order:
        x = vols[v]
        vol_out.append({"variant": v, "skus": x["skus"], "now": x["now"], "way": x["way"], "ret": x["ret"],
                        "have": round(x["now"] + x["way"] + x["ret"] * rf), "share": round(shares.get(v, 0.0) * 100, 1),
                        "rate": round(vrate[v] if vrate else rate(0) * shares.get(v, 0.0), 1),
                        "bulk": round(fresh["bulk"].get(v, 0.0), 1) if fresh else None,
                        "days": round(out_d[v], 1) if out_d[v] is not None else None,
                        "runout": _date_after(today, out_d[v]) if out_d[v] is not None else None,
                        "low": low_d[v], "sinks": x["now"] < low})
    tail = [x for x in vol_out if x["days"] is not None and days_left is not None and x["days"] > days_left + 1]
    if tail:
        warnings.append("После конца партии ещё продаются: " + ", ".join(
            f"{x['variant']} до {_dm(x['runout'])}" for x in tail) + " — хвост без ходовых объёмов")
    # размер партии: принято по заявкам (все акты есть) → продано = принято − остаток (возвраты в остатке — честно);
    # иначе — заказы без отмен + остаток
    batch_size, size_src = sold + total, "orders"
    acc_q, acc_open = accepted_qty(c, shop, G["skus"])
    if acc_q and not acc_open and acc_q >= total:
        by_acc = acc_q - total
        if abs(by_acc - sold) <= max(50.0, 0.15 * acc_q):
            sold, batch_size, size_src = float(by_acc), float(acc_q), "accepted"
        else:
            warnings.append(f"Принято по заявкам {fmt_int(acc_q)} шт, но заказы без отмен + остаток = "
                            f"{fmt_int(sold + total)} — «продано» по заказам (проверьте заявки партии)")
    elif acc_q and acc_open:
        warnings.append(f"Не по всем заявкам партии есть акт приёмки — «продано» по заказам, не по принятому")
    pct_dates, pct_passed = {}, []
    for pc in (70, 75, 80, 90, int(rules["plan_next_batch_pct"])):
        tgt = batch_size * pc / 100
        if sold >= tgt:
            pct_dates[pc] = None                     # уже пройдено
            pct_passed.append(pc)
            continue
        jj = next((i for i, a in enumerate(cum) if sold + a >= tgt), None)
        pct_dates[pc] = _iso(today + timedelta(days=jj)) if jj is not None else None
    # «кончится» по проценту проданного (plan_end_pct), если задан и ещё не пройден: день и час, когда продано столько %
    end_pc, end_how = float(rules["plan_next_batch_pct"]), None
    if end_pc > 0 and batch_size:
        tgt = batch_size * end_pc / 100
        if sold < tgt:
            jj = next((i for i, a in enumerate(cum) if sold + a >= tgt - 1e-9), None)
            if jj is not None:
                prev = cum[jj - 1] if jj else (pre if fresh else 0.0)
                step = cum[jj] - prev
                days_left = jj + (max(0.0, min(1.0, (tgt - sold - prev) / step)) if step > 0 else 0.0)
            else:
                days_left = None
            end_how = f"продано {_num(end_pc)}%"
        else:
            end_how = f"{_num(end_pc)}% уже продано — по объёмам"
    with_days = [x for x in vol_out if x["days"] is not None]
    first = min(with_days, key=lambda x: x["days"]) if with_days else None
    sinks = [x["variant"] for x in vol_out if x["sinks"]]
    if sinks:
        warnings.append(f"Меньше {int(low)} шт на всех складах — карточка проседает в поиске: {', '.join(sinks)}")
    if first and days_left is not None and days_left - first["days"] >= 2:
        warnings.append(f"{first['variant']} кончится на {round(days_left - first['days'])} дн. раньше партии "
                        f"({_dm(first['runout'])})")
    if sub_tot:
        warnings.append(f"Остатки — по снимку {_dmy(last)} минус {sub_tot} шт заказов после него")
    ref_curve = [round(x * (k or 1), 1) for x in curve] if curve else []
    lag = []
    if fresh and days_left is not None:
        # объём кончается заметно позже / раньше остальных — подсказка по цене (сравнение с серединой объёмов)
        ds = sorted(x["days"] for x in vol_out if x["days"] is not None)
        mid_d = ds[len(ds) // 2] if ds else None
        lg = float(rules["plan_lag_days"])
        for x in vol_out:
            if mid_d is None or not x["have"]:
                continue
            if x["days"] is None or x["days"] - mid_d > lg:
                lag.append(f"{x['variant']} отстаёт ({'дольше 4 мес.' if x['days'] is None else 'до ' + _dm(x['runout'])}"
                           f", остальные ≈ {_dm(_date_after(today, mid_d))}) — снизить цену")
            elif mid_d - x["days"] > lg:
                lag.append(f"{x['variant']} опережает (кончится {_dm(x['runout'])}, остальные ≈ "
                           f"{_dm(_date_after(today, mid_d))}) — поднять цену")
    if fresh:
        # график: до вчера — кривая образцов × k (если есть), дальше — прогноз по дням до конца партии
        a0 = (until.date() - s0).days
        end_n = age + int(math.floor(days_left)) if days_left is not None else age + 30
        ref_curve = [ref_curve[n] if n < len(ref_curve) else None for n in range(a0)]
        while len(ref_curve) < a0:
            ref_curve.append(None)
        if a0 == age - 1 and a0 >= 0:                 # день данных неполный: факт + досчёт до конца дня
            ref_curve.append(round(act[a0] + pre, 1))
        for j in range(0, max(0, end_n - age + 1)):
            ref_curve.append(round(capped[j], 1) if j < len(capped) else 0.0)
    if sup and sup["lead_all"]:
        lead = {"days": sup["lead_all"][0], "src": "по заявкам"}
        if sup.get("lead_how") == "transit":
            lead.update(src="отгрузка → продажа", pct=rules["plan_lead_arrive_pct"])
    else:
        lead = {"days": float(rules["lead_time_days"]), "src": "настройка"}
    return {
        "kind": "batch", "rf": rf, "group": key, "start": start, "start_how": how, "day": age + 1, "age": age,
        "data_at": {"orders": until.strftime("%Y-%m-%d %H:%M") if until else None,
                    "stock": stock_at.strftime("%Y-%m-%d %H:%M") if stock_at else None},
        "forecast_how": fhow, "mode": mode, "lag": lag, "end_how": end_how,
        "runout_at": (datetime(today.year, today.month, today.day) + timedelta(days=max(0.0, days_left))).strftime(
            "%Y-%m-%d %H:%M") if fresh and days_left is not None else None,
        "bulk": round(sum(fresh["bulk"].values()), 1) if fresh else None,
        "stock": {"now": sum(x["now"] for x in vols.values()), "way": sum(x["way"] for x in vols.values()),
                  "ret": sum(x["ret"] for x in vols.values()), "total": round(total)},
        "sales": {"d3": round(sum(act[-3:]) / 3, 1) if age >= 3 else round(sum(act) / max(1, age), 1),
                  "d7": round(sum(act[-7:]) / min(7, max(1, age)), 1),
                  "calc": round(sum(vrate.values()) if vrate else rate(0), 1)},
        "rate": sum(vrate.values()) if vrate else rate(0), "days_left": days_left, "volumes": vol_out,
        "first": {"what": first["variant"], "days": first["days"], "date": first["runout"]} if first else None,
        "size": round(batch_size), "size_src": size_src, "sold": round(sold), "sold_pct": round(sold / batch_size * 100, 1) if batch_size else None,
        "pct_dates": pct_dates, "pct_passed": sorted(set(pct_passed)), "k": round(k, 2) if k else None, "refs": ref_keys, "share_src": share_src,
        "actual": [round(x) for x in act], "curve": ref_curve, "suggest": {"qty": size_next, "days": rules["target_days"]}
        if size_next else None,
        "history": sorted(hist.items())[-30:], "lead": lead,
        "inbound_ozon": inbound_of(sup, set(G["skus"]), way_cl, clusters),
        "forecast_fn": lambda j: (capped[j] if j < len(capped) else 0.0) + (pre if j == 0 else 0.0),
        "lost_fn": lambda j: max(0.0, rate(j) - (capped[j] if j < len(capped) else 0.0)),
    }


# ------------------------------------------------------------------ сводка
def _match_order(manual, it, sup):
    """Ручная запись появилась в Озоне: заявка с тем же SKU (и кластером, если он указан), ±20% штук, ±3 дня."""
    if not sup or it["kind"] != "card":
        return None
    q = int(manual.get("qty") or 0)
    for x in sup["all"]:
        got = sum(v for s, v in x["items"].items() if s in it["skus"])
        if not got or not x["date"] or (x.get("closed") and not x.get("accepted")):
            continue
        if manual.get("cluster") and str(manual["cluster"]) != str(x["cluster_id"]):
            continue
        if q and abs(got - q) > 0.2 * q:
            continue
        if abs(_days_between(manual["date"], x["date"])) > 3:
            continue
        return {"number": x["number"], "date": x["date"], "qty": got, "cluster": x["cluster"]}
    return None


SLOW_DAYS = 180


def fmt_int(n):
    return f"{int(round(n)):,}".replace(",", " ")


def _finish(it, rules, today, manual, inbound, sup=None):
    """Дата «кончится», «отправить до», следующая поставка, разрыв, статус, упущенные продажи."""
    t = _iso(today)
    lead, buf = int(math.ceil(it["lead"]["days"])), int(rules["plan_buffer_days"])
    dl = it["days_left"]
    it["runout"] = _date_after(today, dl) if dl is not None else None
    # что едет: заявки Озона (с датой) + «в пути» без даты; заявки этой программы, которых ещё нет в базе Озона
    oz = it.pop("inbound_ozon", [])
    known = {str(y) for x in oz for y in (x.get("order_ids") or [])} | \
        {y.strip() for x in oz for y in str(x.get("number") or "").split(",") if y.strip()}
    app = [dict(x, src="app") for x in inbound if not x.get("order_id") or str(x["order_id"]) not in known]
    if app and not sup:                            # без заявок в базе «в пути» снимка — это они же
        for x in app:
            for y in oz:
                if y["src"] == "snapshot" and str(y["cluster_id"]) == str(x.get("cluster_id")) and y["qty"] > 0:
                    t_ = min(y["qty"], x["qty"])
                    y["qty"] -= t_
        oz = [y for y in oz if y["qty"] > 0]
    it["inbound"] = sorted(oz + app, key=lambda x: (x["date"] is None, x["date"] or ""))
    nxt = None
    if manual and manual.get("date"):
        nxt = {"date": manual["date"], "qty": int(manual.get("qty") or 0), "note": manual.get("note") or "",
               "cluster": manual.get("cluster"), "src": manual.get("src") or "manual"}
        m = _match_order(manual, it, sup)
        if m:                                       # заявка уже в Озоне — её штуки в «в пути», второй раз не считаем
            nxt["in_ozon"] = m
    it["next"] = nxt
    if nxt and nxt.get("in_ozon"):
        nxt = None
    rate = it.pop("forecast_fn")
    gap = None
    runout_all = it["runout"]
    if nxt and it["runout"]:
        gap = _days_between(it["runout"], nxt["date"])
        if gap <= 0:                                  # приедет вовремя: запас продлится на её количество
            gap = None
            if it["kind"] == "batch":
                runout_all = None                     # новая партия — своя кривая, её «кончится» видно после старта
            elif nxt["qty"] and it["rate"]:
                runout_all = _add(it["runout"], int(nxt["qty"] / it["rate"]))
    it["gap"] = gap
    slow = dl is not None and dl > SLOW_DAYS and it["stock"]["total"] > 0
    if slow:                                          # почти не продаётся: без даты и без «отправить до»
        it["runout"] = runout_all = None
        it["first"] = None
    it["slow"] = slow
    it["runout_all"] = runout_all
    base, it["pct_note"] = runout_all, None
    if it["kind"] == "batch" and runout_all:          # следующую партию — при plan_next_batch_pct % проданного
        pc = int(rules["plan_next_batch_pct"])
        nx = it["pct_dates"].get(pc)
        if nx and t <= nx < runout_all:
            base = nx
            it["pct_note"] = f"от {pc}% проданного ({_dm(nx)})"
        elif pc in it.get("pct_passed", []):
            it["pct_note"] = f"{pc}% уже пройдено — от конца партии"
    it["order_by"] = _add(base, -(lead + buf)) if base else None
    it["order_now"] = False
    if it["stock"]["total"] <= 0 and it["rate"] > 0:  # товара нет — отправлять сейчас
        it["order_by"], it["order_now"] = t, True
    # отправить сегодня-«до» → приедет через срок поставки (поздно — от сегодня)
    it["arrive"] = _add(max(it["order_by"], t), lead) if it["order_by"] else None
    # статус
    why = []
    if it["stock"]["total"] <= 0 and it["rate"] > 0:
        st = "red"
        why.append("товара нет")
    elif gap:
        st = "red"
        why.append(f"разрыв {gap} дн. до следующей поставки")
    elif it["order_by"] and it["order_by"] < t and not it["order_now"]:
        st = "red"
        if it["arrive"] and runout_all and it["arrive"] <= runout_all and it["pct_note"]:
            pc = int(rules["plan_next_batch_pct"])
            why.append(f"отправить сейчас — приедет ≈ {_dm(it['arrive'])}: позже {pc}% проданного "
                       f"({_dm(it['pct_dates'].get(pc))}), но до конца партии ({_dm(runout_all)})")
        else:
            why.append("отправить уже поздно — приедет после того, как кончится")
    elif it["order_by"] and it["order_by"] == t and not it["order_now"]:
        st = "red"                                  # последний день — уже срочно (раньше было жёлтым «через 0 дн.»)
        why.append(f"отправить сегодня ({_dm(it['order_by'])}) — последний день")
    elif it["order_by"] and _days_between(t, it["order_by"]) <= int(rules["plan_warn_days"]):
        st = "yellow"
        n = _days_between(t, it["order_by"])
        why.append(f"отправить до {_dm(it['order_by'])} ({'завтра' if n == 1 else f'через {n} дн.'})")
    else:
        st = "green"
        if slow:
            why.append(f"почти не продаётся — заморожено {fmt_int(it['stock']['total'])} шт")
        elif nxt and not gap:
            why.append("следующая приедет вовремя")
    it["status"], it["why"] = st, "; ".join(why)
    # упущенные продажи за разрыв
    it["lost"] = None
    if gap and it["runout"]:
        j0 = _days_between(t, it["runout"])
        lost = it.pop("lost_fn", rate)
        units = sum(lost(j) for j in range(max(0, j0), max(0, j0) + gap))
        it["lost"] = {"units": round(units), "rub": round(units * it["price_rub"]) if it.get("price_rub") else None}
    # прогноз остатка по дням (для графика и календаря)
    fc, left, j = [], float(it["stock"]["total"]), 0
    stop = it["runout"] if it["kind"] == "batch" and it.get("mode") else None   # партия: график — до её конца
    while left > 0 and j < 90 and (not stop or _iso(today + timedelta(days=j)) <= stop):
        fc.append([_iso(today + timedelta(days=j)), round(left)])
        left -= rate(j)
        j += 1
    if not stop or left <= 0:
        fc.append([_iso(today + timedelta(days=j)), 0])
    it["forecast"] = fc
    # подсказки
    hints = []
    if it["kind"] == "batch":
        nx = it["pct_dates"].get(int(rules["plan_next_batch_pct"]))
        if nx:
            hints.append(f"Следующую партию — при {rules['plan_next_batch_pct']}% проданного: ≈ {_dm(nx)}")
        if gap and it.get("first"):
            hints.append(f"Растянуть мягко: поднять цену одного объёма ~5% (начать с {it['first']['what']} — кончится "
                         f"первым), снизить ставки кликов (рекламу не выключать) — или ускорить следующую партию")
        hints += it.get("lag") or []
        hints += ["Правило: следующую партию запускать при 70–80% проданного текущей (обычно д9–11)",
                  "Правило: партию не растягивать дальше ~14-го дня от старта",
                  f"Правило: меньше {rules['plan_low_units']} шт объёма на всех складах — карточка проседает в поиске"]
        if it["day"] + (dl or 0) > 14 and dl:
            hints.insert(0, f"Партия продлится до д{round(it['day'] + dl)} — дольше ~14 дней")
    it["hints"] = hints
    it.pop("lost_fn", None)
    return it


def shop_plan(profile, clusters=None, manual=None, inbound=None, today=None, path=None, progress=None):
    """Планирование одного магазина. manual — {ключ: {date, qty, note}}, ключ — «s:SKU» или «g:группа»;
    inbound — [{date, sku, qty, what, batch}] — поставки этой программы с датой сдачи (уже в «в заявках / в пути»
    снимков Озона — показываются, в запас второй раз не добавляются). progress(сделано, всего) — для полосы
    прогресса (по партиям и товарам)."""
    rules = DM.check_rules((profile or {}).get("calc_rules") or {})
    today = today or date.today()
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    manual, inbound = manual or {}, inbound or []
    c = DM.connect(path)
    items, warnings = [], []
    top = {}
    mm = NB.memo()
    mm.__enter__()
    try:
        last = stock_dates(c, shop)
        if not clusters:
            clusters = [{"id": str(i), "name": n} for i, n in c.execute(
                "SELECT DISTINCT cluster_id, cluster_name FROM snap_stock_cluster WHERE shop = ? AND cluster_id",
                (shop,))]
        clusters = [{"id": str(x["id"]), "name": x["name"]} for x in clusters if x.get("id")]
        stale = bool(last) and (today - date.fromisoformat(last)).days >= 2
        dts = data_times(c, shop)
        if stale:
            warnings.append(f"Остатки устарели: последний снимок {_dmy(last)} — прогноз от него минус продажи после")
        if not last:
            warnings.append("В «Статистике Ozon» нет снимков остатков")
        skus = active_skus(c, shop, today, last)
        grp = sku_groups(c, shop)
        starts = batch_starts(c, shop)
        sup = supply_data(c, shop, today, clusters, rules.get("plan_lead_skip"), rules.get("plan_lead_arrive_pct"))
        common = common_lead(c, today, clusters, rules.get("plan_lead_skip"), rules.get("plan_lead_arrive_pct"))
        # линейки: группа входит в Микро / Юсб / ПБ по шаблону или выбору в настройках; остальные группы — нигде
        lrules, lman = line_rules(profile), (profile.get("plan_lines") or {})
        allg = {}
        for s_, k in grp.items():
            allg.setdefault(k, []).append(s_)
        gline = {k: group_line(k, lrules, lman) for k in allg}
        line_skus = {s_ for s_, k in grp.items() if gline.get(k)}
        batches = {}
        for s_ in skus:
            k = grp.get(s_)
            if k and gline.get(k):
                batches.setdefault(k, []).append(s_)
        since7 = _iso(today - timedelta(days=7))
        gl = NB.groups({"client_id": None}, None, _conn=c, _shop=shop, with_empty=True)["groups"] if allg else []
        gnames = {g["key"]: g["name"] for g in gl}
        gfirst = {g["key"]: g["first"] or "" for g in gl}
        ginfo = {g["key"]: g for g in gl}
        # кого вообще планировать: только принятое на склад Озона за plan_supply_months календарных месяцев (по
        # последней подтверждённой приёмке SKU) и не убранное вручную — до всех расчётов, графиков и «Что сделать»
        months = int(rules.get("plan_supply_months") or 2)
        cut = _iso(months_back(today, months))
        acc = last_acceptance(c, shop, today)
        prods = profile.get("products") or {}
        offers = offer_ids(c, shop, prods)
        man_h = profile.get("plan_hidden") or {}
        hidden, hid_keys = [], set()
        if acc is None:
            warnings.append("В «Статистике Ozon» нет заявок на поставку — не видно, когда товар принимали на склад; "
                            "нужна «Статистика Ozon» 1.9 или новее")

        def last_of(ss):
            ds = [acc[x] for x in ss if acc and acc.get(x)]
            return max(ds) if ds else None

        def out_why(key, ss):
            if key in man_h:
                return "убрано вручную"
            if acc is None:
                return "нет данных о поставках в «Статистике Ozon»"
            d = last_of(ss)
            if not d:
                # приёмка ещё идёт (акт не подписан, в заявке 0 принято), а Озон уже продаёт со склада — партия
                # на складе: по сроку не убирается. Старую приёмку продажи по-прежнему не продлевают.
                if sum(top_sales(c, shop, [x for x in ss if str(x).isdigit()],
                                 _iso(today - timedelta(days=SELLING_DAYS))).values()) > 0:
                    return None
                more = no_acceptance_detail(c, shop, ss)
                return "нет подтверждённой приёмки на складе Озона" + (f" ({more})" if more else "")
            if d < cut:
                return f"последняя поставка {_dmy(d)} — больше {months} мес. назад (раньше {_dmy(cut)})"
            return None

        def hide(key, ss, why, src, title="", name=""):
            if key in hid_keys:
                return
            hid_keys.add(key)
            offs = sorted({offers[x] for x in ss if offers.get(x)})
            hidden.append({"key": key, "kind": "batch" if key.startswith("g:") else "card", "title": title or key[2:],
                           "name": name, "skus": list(ss), "offer_id": _offers_text(offs), "last_supply": last_of(ss),
                           "reason": why, "manual": key in man_h, "src": src})
        for k in sorted(batches):
            why = out_why("g:" + k, allg.get(k) or batches[k])
            if why:
                hide("g:" + k, allg.get(k) or batches[k], why, "партия линейки " + LINE_TITLE[gline[k]], k,
                     gnames.get(k, k))
                batches.pop(k)
        # в линейке подробно (по кривой образцов) считается только самая свежая партия, старые — хвосты
        newest = {}
        for k in batches:
            ln = gline[k]
            if ln not in newest or (gfirst.get(k, ""), batch_no(k) or 0) > (gfirst.get(newest[ln], ""),
                                                                            batch_no(newest[ln]) or 0):
                newest[ln] = k
        # обычные товары (6.8.0) — все вне линеек с остатком или продажами; отмеченные «В планировании» — всегда.
        # Карты памяти и флешки вне линеек не берутся: это партии, их место — в линейке
        cards = set()
        for s_ in sorted(s_ for s_, p in prods.items() if p.get("in_plan") and s_ not in line_skus):
            why = out_why("s:" + s_, [s_])
            if why:
                hide("s:" + s_, [s_], why, "отмечен «В планировании»")
            else:
                cards.add(s_)
        cand = [s_ for s_ in skus if s_ not in line_skus and s_ not in cards and "s:" + s_ not in hid_keys]
        nm = top_names(c, shop, cand, skus, offers)
        top = {"kinds": 0, "hidden": 0}
        for s_ in sorted(cand):
            if top_kind(nm.get(s_)) in BATCH_KINDS:
                top["kinds"] += 1
                continue
            why = out_why("s:" + s_, [s_])
            if why:
                hide("s:" + s_, [s_], why, "товар с остатком или продажами")
                top["hidden"] += 1
            else:
                cards.add(s_)
        for key, v in man_h.items():                # убранные вручную, которых сейчас нет среди кандидатов
            if key not in hid_keys and key[:2] in ("s:", "g:"):
                ss = allg.get(key[2:], []) if key.startswith("g:") else [key[2:]]
                hide(key, ss, "убрано вручную", "", (v or {}).get("title") or key[2:])
        missing = [s_ for s_ in set(cards) | {x["skus"][0] for x in hidden if x["kind"] == "card"}
                   if not skus.get(s_)]
        if missing:
            names = NB.order_names(c, shop)
            for s_ in missing:
                if s_ in names:
                    skus[s_] = names[s_] or ""
        gone = {x["key"][2:]: x["reason"] for x in hidden if x["key"].startswith("g:")}
        steps = len(batches) + len(cards)
        step = 0

        def tick():
            nonlocal step
            step += 1
            if progress:
                progress(step, steps)
        for key, ss in batches.items():
            tick()
            ln = gline[key]
            G_names = {}
            names = NB.order_names(c, shop)
            for s_ in ss:
                if str(s_) in names:
                    G_names[str(s_)] = names[str(s_)] or ""
            no_name = [x for x in ss if not G_names.get(str(x)) and str(x).isdigit()]
            if no_name and {"sku", "name"} <= DM._columns(c, "dim_product"):
                # SKU без продаж (новая или запасная карточка) — объём по названию из справочника товаров
                for s_, nm in c.execute(f"SELECT sku, MAX(name) FROM dim_product WHERE shop = ? AND sku IN "
                                        f"({','.join('?' * len(no_name))}) GROUP BY sku",
                                        (shop, *[int(x) for x in no_name])):
                    if nm:
                        G_names[str(s_)] = nm
            pb = None
            if ln == "pb":
                pb = {"refs": [k for k, l_ in gline.items() if l_ == "pb" and k != key
                               and gfirst.get(k, "") < gfirst.get(key, "")]}
            w = []
            it = plan_batch(c, shop, key, ss, G_names, profile, path, clusters, rules, today, last, stale, w, starts,
                            sup, light=newest.get(ln) != key, pb=pb, data=dts)
            if it and it["stock"]["total"] <= 0 and sold_after_snapshot(c, shop, ss, last) > 0:
                # по снимку 0, а после снимка товар заказывают со склада — снимок неполный (обрыв сбора остатков)
                w.append("По снимку остатков " + (_dmy(last) if last else "—") + " — 0 шт, но после снимка товар "
                         "заказывают: снимок, похоже, неполный — запустите сбор «Остатки» в «Статистике Ozon»")
            elif not it or it["stock"]["total"] <= 0:       # распроданная партия — не планируется
                gone[key] = ("не найден старт партии (нет продаж в «Статистике Ozon»)" if not it else
                             "по снимку остатков «Статистики Ozon» " + (_dmy(last) if last else "—")
                             + " — 0 шт на складах и в пути")
                continue
            it.update(key="g:" + key, title=key, skus=[x for v in it["volumes"] for x in v["skus"]],
                      name=gnames.get(key, key), warnings=w, line=ln, line_title=LINE_TITLE[ln], pb=pb is not None,
                      price_rub=seller_price(c, shop, ss, since7),
                      offer_id=_offers_text(sorted({offers[x] for x in ss if offers.get(x)})),
                      last_supply=last_of(allg.get(key) or ss))
            if ln in COMMON_LEAD_LINES and common:          # карты и флешки: срок общий по всем магазинам (4.1.0)
                it["lead"] = {"days": common["days"], "src": "общий по магазинам", "shops": common["shops"],
                              "pct": rules["plan_lead_arrive_pct"]}
            for v in it["volumes"]:
                v["offer_id"] = _offers_text(sorted({offers[x] for x in v["skus"] if offers.get(x)}))
            items.append(it)
        for s_ in sorted(cards):
            tick()
            name = skus.get(s_) or ""
            w = []
            prod = prods.get(s_) or {}
            it = plan_card(c, shop, s_, name, prod, clusters, rules, today, last, stale, w, sup)
            if not it["rate"] and not it["stock"]["total"]:
                continue
            it.update(key="s:" + s_, title=prod.get("short") or (name or s_)[:40], name=name or s_, skus=[s_],
                      warnings=w, in_plan=bool(prod.get("in_plan")),
                      price_rub=seller_price(c, shop, [s_], since7), offer_id=offers.get(s_) or "",
                      last_supply=last_of([s_]))
            items.append(it)
        lines = _lines(c, shop, items, last, sup, manual, today, gline, allg, gfirst, ginfo, gone)
        for x in hidden:
            if x["kind"] == "card":
                x["name"] = skus.get(x["skus"][0]) or x["name"] or ""
                pr = prods.get(x["skus"][0]) or {}
                if x["title"] == x["skus"][0] and (pr.get("short") or x["name"]):
                    x["title"] = pr.get("short") or x["name"][:40]
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        mm.__exit__()
        c.close()
    for it in items:
        inb = {}
        for x in inbound:
            if str(x["sku"]) in it["skus"]:
                k = (x["date"], x.get("what") or "", x.get("batch") or "", str(x.get("order_id") or ""),
                     str(x.get("cluster_id") or ""))
                inb[k] = inb.get(k, 0) + int(x["qty"])
        inb = [{"date": d, "what": w, "batch": bt, "order_id": o or None, "cluster_id": cl or None, "qty": q}
               for (d, w, bt, o, cl), q in sorted(inb.items())]
        _finish(it, rules, today, manual.get(it["key"]) or it.pop("auto_next", None), inb, sup)
        it.pop("auto_next", None)
        if it.get("tail_of"):                         # старая партия — только остатки: без «отправить до» и «≈ N шт»
            it.update(order_by=None, order_now=False, arrive=None, suggest=None, status="green", gap=None,
                      lost=None, why="старая партия — остатки", hints=[])
    add_profit(path, shop, items, today)
    items.sort(key=lambda x: (x["order_by"] or "9999", x["title"]))
    return {"shop": shop, "profile_id": profile.get("id"), "profile": profile.get("name") or shop,
            "stock_date": last, "stale": stale if last else True, "rules": {k: rules[k] for k in rules
                                                                              if k.startswith("plan_") or k in (
                                                                                  "lead_time_days", "returns_factor")},
            "items": items, "lines": lines, "hidden": sorted(hidden, key=lambda x: (not x["manual"], x["title"])),
            "supply_cut": cut, "supply_months": months, "warnings": warnings,
            "data_at": {"orders": dts[0].strftime("%Y-%m-%d %H:%M") if dts[0] else None,
                        "stock": dts[1].strftime("%Y-%m-%d %H:%M") if dts[1] else None, "stock_day": last}, "top": top, "supply_orders": sup is not None,
            "lead_all": sup["lead_all"] if sup else None}


def _lines(c, shop, items, last, sup, manual, today, gline, allg, gfirst, ginfo=None, gone=None):
    """Линейки Микро / Юсб / ПБ: в линейке видна только текущая партия (самая поздняя по старту, при равном — с
    бо́льшим номером); старые с остатком — хвосты (`tail_of`: одной строкой в карточке линейки, не в списке и не в
    «Что сделать»); уже созданные следующие группы линейки без продаж — «следующая создана» (`created_next`):
    остаток, что едет, дата приезда; дата есть, ручной записи нет — следующая партия в прогнозе (`auto_next`).
    Текущей нет — `last_gone`: самая свежая партия линейки с продажами и почему её нет в планировании (`gone`:
    0 шт по снимку остатков или причина из «Убранные»), чтобы было видно, а не просто «партии нет».
    → [{key, title, current, tails, created_next, last_gone, groups}] — линейки, у которых есть хоть одна группа."""
    by = {}
    for it in items:
        if it["kind"] == "batch":
            by.setdefault(it["line"], []).append(it)
    have = {it["group"] for it in items if it["kind"] == "batch"}
    out = []
    for ln, title, what in LINES:
        keys = [k for k, l_ in gline.items() if l_ == ln]
        if not keys:
            continue
        its = sorted(by.get(ln, []), key=lambda x: (x["start"] or "", batch_no(x["group"]) or 0))
        cur = its[-1] if its else None
        tails = []
        for x in its[:-1]:
            x["tail_of"] = "l:" + ln
            tails.append({"group": x["group"], "key": x["key"], "now": x["stock"]["now"], "way": x["stock"]["way"],
                          "total": x["stock"]["total"]})
        n0 = batch_no(cur["group"]) if cur else max([batch_no(k) or 0 for k in keys if gfirst.get(k)] or [0])
        d0 = cur["start"] if cur else ""
        nxt = []
        for k in keys:
            if k in have:
                continue
            n = batch_no(k)
            newer = (n is not None and n0 is not None and n > n0) if (n is not None and n0) else \
                (gfirst.get(k, "") > d0 if d0 else False)
            if not newer:
                continue
            ss = allg.get(k, [])
            now, way = group_stock(c, shop, ss, last)
            arr = [x["date"] for x in (sup or {}).get("open", []) if x["date"] and any(s_ in x["items"] for s_ in ss)]
            nxt.append({"group": k, "now": now, "way": way, "date": min(arr) if arr else None})
        nxt.sort(key=lambda x: (batch_no(x["group"]) or 0, x["group"]))
        cn = nxt[0] if nxt else None
        if cur:
            cur["tails"], cur["created_next"] = tails, cn
            if cn and not manual.get(cur["key"]) and (cn["date"] or cn["now"] > 0):
                cur["auto_next"] = {"date": cn["date"] or _iso(today), "qty": cn["now"] + cn["way"],
                                    "note": cn["group"], "src": "created"}
        lg = None
        if not cur:
            sold = [k for k in keys if gfirst.get(k) and k in (gone or {})]
            if sold:
                k = max(sold, key=lambda x: (gfirst.get(x, ""), batch_no(x) or 0))
                g = (ginfo or {}).get(k) or {}
                lg = {"group": k, "why": gone[k], "first": g.get("first"), "last": g.get("last"),
                      "units": g.get("units")}
        out.append({"key": ln, "title": title, "what": what, "current": cur["key"] if cur else None,
                    "tails": tails, "created_next": cn, "last_gone": lg, "groups": len(keys)})
    return out


def _date_key(s):
    if "-" in s:
        return s
    d, m, y = s.split(".")
    return f"{('20' + y) if len(y) == 2 else y}-{int(m):02d}-{int(d):02d}"


def visible(it):
    """В списке и «Что сделать»: текущие партии линеек и выбранные товары (хвосты — нет)."""
    return not it.get("tail_of")


def todo(shops, today=None):
    """«Что сделать сегодня»: красные и жёлтые строки всех магазинов, самые срочные сверху."""
    out = []
    for sp in shops:
        for it in sp.get("items", []):
            if it["status"] == "green" or not visible(it):
                continue
            if it["gap"]:
                act = f"разрыв {it['gap']} дн. ({_dm(it['runout'])} → {_dm(it['next']['date'])})"
                act += " — растянуть или ускорить следующую" if it["kind"] == "batch" else " — ускорить поставку"
            elif it["stock"]["total"] <= 0:
                act = "товара нет — срочно поставка"
            elif it["order_by"] and it["order_by"] == _iso(today or date.today()) and it["status"] == "red":
                act = f"отправить сегодня — последний день (кончится {_dm(it['runout'])})"
                if it.get("arrive"):
                    act += f", приедет ≈ {_dm(it['arrive'])}"
            elif it["order_by"] and it["order_by"] < _iso(today or date.today()):
                act = f"кончится {_dm(it['runout'])}, " + (it["why"] if it["why"].startswith("отправить сейчас") else
                                                           "отправить уже поздно — отправить как можно скорее")
            else:
                act = f"отправить до {_dm(it['order_by'])} (кончится {_dm(it['runout'])})"
                if it.get("arrive"):
                    act += f", приедет ≈ {_dm(it['arrive'])}"
            if it.get("suggest") and it["suggest"].get("qty") and not it["gap"]:
                act += f", ≈ {it['suggest']['qty']} шт на {it['suggest']['days']} дн."
            out.append({"key": it["key"], "shop": sp["profile"], "profile_id": sp["profile_id"], "title": (f"{it['line_title']} · {it['title']}" if it.get("line_title") else it["title"]),
                        "status": it["status"], "text": act, "order_by": it["order_by"] or ""})
    out.sort(key=lambda x: (x["status"] != "red", x["order_by"]))
    return out


def line_settings(profile, path=None):
    """Настройки → Планирование → «Линейки»: все группы SKU магазина с линейкой — выбранной вручную, по шаблону
    или никакой, и подсказкой «угадано по товарам» (сама не включается). → {rules, defaults, lines, groups}."""
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    rules, man = line_rules(profile), (profile.get("plan_lines") or {})
    c = DM.connect(path)
    try:
        gl = NB.groups({"client_id": None}, None, _conn=c, _shop=shop, with_empty=True)["groups"] \
            if NB._has_table(c, "sku_groups") else []
        last = stock_dates(c, shop)
        rows = []
        for n, g in enumerate(gl):
            PR.report(n, len(gl), "группа " + g["key"])
            auto = line_by_rule(g["key"], rules)
            line = group_line(g["key"], rules, man)
            guess = guess_line(g.get("all_names") or [])
            now, way = group_stock(c, shop, g["skus"], last)
            rows.append({"key": g["key"], "name": g["name"], "first": g["first"], "last": g["last"],
                         "units": g["units"], "skus": len(g["skus"]), "stock": now + way, "line": line,
                         "src": "manual" if g["key"] in man else ("rule" if auto else None),
                         "guess": guess if (not line and guess and g["key"] not in man) else None})
    finally:
        c.close()
    rows.sort(key=lambda r: (r["line"] is None, [k for k, *_ in LINES].index(r["line"]) if r["line"] else 9,
                             -(batch_no(r["key"]) or 0), r["key"]))
    return {"shop": shop, "rules": rules, "defaults": DEFAULT_LINE_RULES,
            "lines": [{"key": k, "title": t, "what": d} for k, t, d in LINES], "groups": rows}
