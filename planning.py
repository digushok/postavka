"""Раздел «Планирование»: когда кончится товар и когда отправлять следующую поставку.

Данные — «Статистика Ozon» (ozon_data), расчёты — из «По спросу» (demand.py) и «Новой партии» (newbatch.py):
- товар на одной карточке (геймпады, камеры, …) — спрос по кластерам `DM.plan_sku` × дни, по каждому кластеру
  отдельно (лишнее в одном кластере не закрывает нехватку в другом);
- партия (карты памяти, флешки; группа sku_groups) — средняя кривая образцов `NB.plan`, подогнанная к фактическим
  продажам текущей партии (во сколько раз она идёт быстрее / медленнее образцов), по объёмам — доли.
«Отправить до» = кончится − lead_time_days − plan_buffer_days. Все правила — `docs/Правила_расчёта_Поставки.md`.
"""
import math
import re
import sqlite3
from datetime import date, timedelta

import demand as DM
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
        q = ",".join("?" * len(out))
        for sku, name in c.execute(f"SELECT sku, MAX(name) FROM hist_posting_item WHERE shop = ? AND sku IN ({q}) "
                                   "GROUP BY sku", (shop, *[int(s) for s in out])):
            out[str(sku)] = name or ""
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


def line_of(key):
    """Линейка партии по ключу группы: «13микро» → «микро», «6сд» → «сд», «1микро128» → «микро»,
    «Карта памяти 20.11.2026» → «карта памяти». Пусто — сам ключ."""
    s = _DATE_RE.sub(" ", str(key or "").lower().replace("ё", "е"))
    s = re.sub(r"^[\s\d#№._-]+|[\s\d#№._-]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or str(key or "")


def line_title(ln):
    """«сд» → «СД», «микро» → «Микро»."""
    return ln.upper() if len(ln) <= 3 else ln[:1].upper() + ln[1:]


def batch_no(key):
    """Номер партии из ключа: «13микро» → 13; нет номера — None."""
    m = re.match(r"\s*(\d+)", str(key or ""))
    return int(m.group(1)) if m else None


def top_sales(c, shop, skus, since):
    """Продано штук (FBO, без отмен) с since по каждому SKU: {sku: шт}."""
    if not skus:
        return {}
    q = ",".join("?" * len(skus))
    st = "AND COALESCE(status, '') != 'cancelled' " if "status" in DM._columns(c, "hist_posting_item") else ""
    return {str(s): float(n or 0) for s, n in c.execute(
        f"SELECT sku, SUM(quantity) FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' AND date_msk >= ? {st}"
        f"AND sku IN ({q}) GROUP BY sku", (shop, since, *[int(x) for x in skus]))}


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


def supply_data(c, shop, today, clusters):
    """Заявки FBO из «Статистики Ozon» 1.9: что едет (mart_supply_eta, иначе незакрытые поставки), срок поставки по
    кластеру (supply_lead_time, orders ≥ 3; иначе медиана created_date_msk → accepted_date за 60 дн. по поставкам)
    и все поставки (номера заявок, «ручная поставка появилась в Озоне»). Таблиц нет — None."""
    if not NB._has_table(c, "hist_supply_order") or not NB._has_table(c, "hist_supply_order_item"):
        return None
    oc, ic = DM._columns(c, "hist_supply_order"), DM._columns(c, "hist_supply_order_item")
    if any(x not in oc for x in SUPPLY_NEED) or any(x not in ic for x in ITEM_NEED):
        return None
    names = {x["id"]: x["name"] for x in clusters}

    def cid_of(cl_id, cl_name):
        if cl_id and str(cl_id) in names:
            return str(cl_id)
        m = DM.match_cluster(cl_name, clusters) if cl_name else None
        return m["id"] if m else (str(cl_id) if cl_id else None)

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
    return {"open": open_, "lead": med, "lead_all": overall, "all": list(sups.values())}


def lead_for(sup, rules, cid=None):
    """Срок поставки кластера: по заявкам (медиана, ≥ 3) или lead_time_days. → (дней, откуда)."""
    if sup and cid in sup["lead"]:
        return sup["lead"][cid][0], "по заявкам"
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
    res = DM.plan_sku(p, clusters, rules, orders, daily, stock, today, w, set(), by_cl, prices, est)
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
    lead_src = (srcs.pop() if len(srcs) == 1 else "по заявкам и настройке") if srcs else "настройка"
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
    need30 = sum(max(0.0, r["demand"] * 30 - r["arrival"]) for r in rows.values() if r["demand"] > 0)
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
def plan_batch(c, shop, key, skus, names, profile, path, clusters, rules, today, last, stale, warnings, starts,
               sup=None, light=False):
    """light — старая партия линейки (хвост): без кривой образцов (самое долгое), прогноз от последних 3 дней."""
    W = int(rules["demand_window_days"])
    since, until = _iso(today - timedelta(days=W)), _iso(today - timedelta(days=1))
    G = NB._load_group(c, shop, key)
    if not G:
        return None
    start = starts.get(key)
    how = "«Статистика Ozon» (batch_start)" if start else None
    if not start:
        start, how = NB.start_of(G, rules, key, [])
    if not start:
        return None
    s0 = date.fromisoformat(start)
    age = (today - s0).days
    var = {s: NB.variant(names.get(s)) or NB.variant((G.get("offers") or {}).get(s)) or s for s in G["skus"]}
    # фактические продажи по дням от старта и по объёмам
    act, by_v, sold = [0.0] * max(0, age), {}, 0.0      # sold — без отмен: отменённое вернулось в остаток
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
    recent = (sum(act[-3:]) / len(act[-3:])) if act[-3:] else 0.0

    def rate(j):
        """Прогноз продаж партии, шт/день, на день j от сегодня."""
        n = age + j
        if curve and k:
            base = curve[n] if n < len(curve) else tail_lvl * decay ** (n - len(curve) + 1)
            return k * base
        return recent * decay ** (j + 1)              # образцов нет — от последних 3 дней, со спадом
    if nb_err and not light:
        warnings.append(f"Кривая образцов не посчитана ({nb_err}) — прогноз от продаж последних 3 дней со спадом "
                        f"× {_num(decay)} в день")
    # доли объёмов: свои за последние 3 дня (≥ 100 шт), иначе образцов
    n3 = sum(by_v.values())
    if n3 >= 100:
        shares, share_src = {v: by_v.get(v, 0.0) / n3 for v in vols}, "свои за 3 дня"
    elif shares_ref:
        shares, share_src = {v: shares_ref.get(v, 0.0) for v in vols}, "образцов"
        s = sum(shares.values()) or 1
        shares = {v: x / s for v, x in shares.items()}
    else:
        shares, share_src = {v: 1 / len(vols) for v in vols}, "поровну"
    low = float(rules["plan_low_units"])
    total = sum(x["now"] + x["way"] + x["ret"] * rf for x in vols.values())
    # прогноз по дням и объёмам: объём продаёт свою долю, пока у него есть товар; кончившийся объём не продаёт
    order = sorted(vols, key=NB.vol_key)
    left = {v: vols[v]["now"] + vols[v]["way"] + vols[v]["ret"] * rf for v in order}
    now_left = {v: float(vols[v]["now"]) for v in order}
    out_d = {v: None for v in order}
    low_d = {v: (_iso(today) if vols[v]["now"] < low else None) for v in order}
    capped, cum = [], []
    acc = 0.0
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
                        "rate": round(rate(0) * shares.get(v, 0.0), 1),
                        "days": round(out_d[v], 1) if out_d[v] is not None else None,
                        "runout": _date_after(today, out_d[v]) if out_d[v] is not None else None,
                        "low": low_d[v], "sinks": x["now"] < low})
    tail = [x for x in vol_out if x["days"] is not None and days_left is not None and x["days"] > days_left + 1]
    if tail:
        warnings.append("После конца партии ещё продаются: " + ", ".join(
            f"{x['variant']} до {_dm(x['runout'])}" for x in tail) + " — хвост без ходовых объёмов")
    batch_size = sold + total
    pct_dates, pct_passed = {}, []
    for pc in (70, 75, 80, 90, int(rules["plan_next_batch_pct"])):
        tgt = batch_size * pc / 100
        if sold >= tgt:
            pct_dates[pc] = None                     # уже пройдено
            pct_passed.append(pc)
            continue
        jj = next((i for i, a in enumerate(cum) if sold + a >= tgt), None)
        pct_dates[pc] = _iso(today + timedelta(days=jj)) if jj is not None else None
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
    if sup and sup["lead_all"]:
        lead = {"days": sup["lead_all"][0], "src": "по заявкам"}
    else:
        lead = {"days": float(rules["lead_time_days"]), "src": "настройка"}
    return {
        "kind": "batch", "rf": rf, "group": key, "start": start, "start_how": how, "day": age,
        "stock": {"now": sum(x["now"] for x in vols.values()), "way": sum(x["way"] for x in vols.values()),
                  "ret": sum(x["ret"] for x in vols.values()), "total": round(total)},
        "sales": {"d3": round(sum(act[-3:]) / 3, 1) if age >= 3 else round(sum(act) / max(1, age), 1),
                  "d7": round(sum(act[-7:]) / min(7, max(1, age)), 1), "calc": round(rate(0), 1)},
        "rate": rate(0), "days_left": days_left, "volumes": vol_out,
        "first": {"what": first["variant"], "days": first["days"], "date": first["runout"]} if first else None,
        "sold": round(sold), "sold_pct": round(sold / batch_size * 100, 1) if batch_size else None,
        "pct_dates": pct_dates, "pct_passed": sorted(set(pct_passed)), "k": round(k, 2) if k else None, "refs": ref_keys, "share_src": share_src,
        "actual": [round(x) for x in act], "curve": ref_curve, "suggest": {"qty": size_next, "days": rules["target_days"]}
        if size_next else None,
        "history": sorted(hist.items())[-30:], "lead": lead,
        "inbound_ozon": inbound_of(sup, set(G["skus"]), way_cl, clusters),
        "forecast_fn": lambda j: capped[j] if j < len(capped) else 0.0,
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
    elif it["order_by"] and _days_between(t, it["order_by"]) <= int(rules["plan_warn_days"]):
        st = "yellow"
        why.append(f"отправить до {_dm(it['order_by'])} (через {_days_between(t, it['order_by'])} дн.)")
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
    while left > 0 and j < 90:
        fc.append([_iso(today + timedelta(days=j)), round(left)])
        left -= rate(j)
        j += 1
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
        if stale:
            warnings.append(f"Остатки устарели: последний снимок {_dmy(last)} — прогноз от него минус продажи после")
        if not last:
            warnings.append("В «Статистике Ozon» нет снимков остатков")
        skus = active_skus(c, shop, today, last)
        grp = sku_groups(c, shop)
        starts = batch_starts(c, shop)
        sup = supply_data(c, shop, today, clusters)
        batches = {}
        for s, name in skus.items():
            if DM.is_batch_kind(name) and grp.get(s):
                batches.setdefault(grp[s], []).append(s)
        done = {s for ss in batches.values() for s in ss}
        # линейки партий (по всем группам, где когда-либо продавались карты / флешки): карточки их будущих
        # партий (созданы, ещё без продаж и названия) — не отдельные товары, а «следующая партия» линейки
        blines = {line_of(k) for k in batches}
        if grp:
            for k, nm in c.execute("SELECT g.group_key, MAX(i.name) FROM sku_groups g JOIN hist_posting_item i "
                                   "ON i.shop = g.shop AND i.sku = g.sku WHERE g.shop = ? GROUP BY g.group_key, g.sku",
                                   (shop,)):
                if k and DM.is_batch_kind(nm):
                    blines.add(line_of(k))
            done |= {s for s in skus if grp.get(s) and line_of(grp[s]) in blines}
        since7 = _iso(today - timedelta(days=7))
        gl = NB.groups({"client_id": None}, None, _conn=c, _shop=shop)["groups"] if batches else []
        gnames = {g["key"]: g["name"] for g in gl}
        # в линейке подробно (по кривой образцов) считается только самая свежая партия, старые — хвосты
        gfirst = {g["key"]: g["first"] or "" for g in gl}
        newest = {}
        for k in batches:
            ln = line_of(k)
            if ln not in newest or (gfirst.get(k, ""), batch_no(k) or 0) > (gfirst.get(newest[ln], ""),
                                                                            batch_no(newest[ln]) or 0):
                newest[ln] = k
        steps = len(batches) + sum(1 for s in skus if s not in done and not DM.is_batch_kind(skus[s]))
        step = 0

        def tick():
            nonlocal step
            step += 1
            if progress:
                progress(step, steps)
        for key, ss in batches.items():
            tick()
            G_names = {}
            for s, nm in c.execute(f"SELECT sku, MAX(name) FROM hist_posting_item WHERE shop = ? AND sku IN "
                                   f"({','.join('?' * len(ss))}) GROUP BY sku", (shop, *[int(x) for x in ss])):
                G_names[str(s)] = nm or ""
            w = []
            it = plan_batch(c, shop, key, ss, G_names, profile, path, clusters, rules, today, last, stale, w, starts,
                            sup, light=newest.get(line_of(key)) != key)
            if not it or it["stock"]["total"] <= 0:       # распроданная партия — не планируется
                continue
            it.update(key="g:" + key, title=key, skus=[x for v in it["volumes"] for x in v["skus"]],
                      name=gnames.get(key, key), warnings=w,
                      price_rub=seller_price(c, shop, ss, since7))
            items.append(it)
        for s, name in skus.items():
            if s in done or DM.is_batch_kind(name):
                continue
            tick()
            w = []
            prod = (profile.get("products") or {}).get(s) or {}
            it = plan_card(c, shop, s, name, prod, clusters, rules, today, last, stale, w, sup)
            if not it["rate"] and not it["stock"]["total"]:
                continue
            it.update(key="s:" + s, title=prod.get("short") or (name or s)[:40], name=name or s, skus=[s], warnings=w,
                      price_rub=seller_price(c, shop, [s], since7))
            items.append(it)
        _lines(c, shop, items, last, sup, manual, today)
        _top(c, shop, items, rules, today)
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
    items.sort(key=lambda x: (x["order_by"] or "9999", x["title"]))
    return {"shop": shop, "profile_id": profile.get("id"), "profile": profile.get("name") or shop,
            "stock_date": last, "stale": stale if last else True, "rules": {k: rules[k] for k in rules
                                                                              if k.startswith("plan_") or k in (
                                                                                  "lead_time_days", "returns_factor")},
            "items": items, "warnings": warnings, "supply_orders": sup is not None,
            "lead_all": sup["lead_all"] if sup else None}


def _lines(c, shop, items, last, sup, manual, today):
    """Партии по линейкам («13микро», «12микро» → «микро»): в линейке видна только текущая (последняя по старту)
    партия; старые с остатком — хвосты (`tail_of`, в списке и «Что сделать» не показываются), уже созданные
    следующие группы той же линейки без продаж — «следующая создана» (`created_next`): остаток, что едет, дата
    приезда; дата приезда без ручной записи — следующая партия в прогнозе (`auto_next`)."""
    by = {}
    for it in items:
        if it["kind"] == "batch":
            by.setdefault(line_of(it["group"]), []).append(it)
    if not by:
        return
    allg = {}
    for k, s in c.execute("SELECT group_key, sku FROM sku_groups WHERE shop = ? AND group_key IS NOT NULL", (shop,)):
        allg.setdefault(k, []).append(str(s))
    have = {it["group"] for it in items if it["kind"] == "batch"}
    for ln, its in by.items():
        its.sort(key=lambda x: (x["start"] or "", batch_no(x["group"]) or 0))
        cur = its[-1]
        cur["line"] = ln
        cur["tails"] = []
        for x in its[:-1]:
            x["tail_of"] = "l:" + ln
            cur["tails"].append({"group": x["group"], "key": x["key"], "now": x["stock"]["now"],
                                 "way": x["stock"]["way"], "total": x["stock"]["total"]})
        n0 = batch_no(cur["group"])
        d0 = _DATE_RE.search(cur["group"])
        nxt = []
        for k, ss in allg.items():
            if k in have or line_of(k) != ln:
                continue
            n, d = batch_no(k), _DATE_RE.search(k)
            newer = (n is not None and n0 is not None and n > n0) or \
                (d is not None and d0 is not None and _date_key(d.group()) > _date_key(d0.group()))
            if not newer:
                continue
            now, way = group_stock(c, shop, ss, last)
            arr = [x["date"] for x in (sup or {}).get("open", []) if x["date"] and any(s in x["items"] for s in ss)]
            nxt.append({"group": k, "skus": ss, "now": now, "way": way, "date": min(arr) if arr else None})
        if not nxt:
            cur["created_next"] = None
            continue
        nxt.sort(key=lambda x: (batch_no(x["group"]) or 0, x["group"]))
        cn = nxt[0]
        cn.pop("skus")
        cur["created_next"] = cn
        if not manual.get(cur["key"]) and (cn["date"] or cn["now"] > 0):
            cur["auto_next"] = {"date": cn["date"] or _iso(today), "qty": cn["now"] + cn["way"],
                                "note": cn["group"], "src": "created"}


def _date_key(s):
    if "-" in s:
        return s
    d, m, y = s.split(".")
    return f"{('20' + y) if len(y) == 2 else y}-{int(m):02d}-{int(d):02d}"


def _top(c, shop, items, rules, today):
    """Самые продаваемые товары (не партии) за plan_top_days дней: `top_units`, `top_rank` (1…plan_top_n; дальше —
    None, в списке скрыты). plan_top_n = 0 — показывать все."""
    cards = [it for it in items if it["kind"] == "card"]
    since = _iso(today - timedelta(days=int(rules["plan_top_days"])))
    sold = top_sales(c, shop, [s for it in cards for s in it["skus"]], since)
    for it in cards:
        it["top_units"] = round(sum(sold.get(s, 0) for s in it["skus"]))
    n = int(rules["plan_top_n"])
    cards.sort(key=lambda x: (-x["top_units"], x["title"]))
    for i, it in enumerate(cards):
        it["top_rank"] = i + 1 if (not n or i < n) else None


def visible(it):
    """В списке и «Что сделать»: текущие партии линеек и топ товаров."""
    if it["kind"] == "batch":
        return not it.get("tail_of")
    return it.get("top_rank") is not None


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
            elif it["order_by"] and it["order_by"] < _iso(today or date.today()):
                act = f"кончится {_dm(it['runout'])}, " + (it["why"] if it["why"].startswith("отправить сейчас") else
                                                           "отправить уже поздно — отправить как можно скорее")
            else:
                act = f"отправить до {_dm(it['order_by'])} (кончится {_dm(it['runout'])})"
                if it.get("arrive"):
                    act += f", приедет ≈ {_dm(it['arrive'])}"
            if it.get("suggest") and it["suggest"].get("qty") and not it["gap"]:
                act += f", ≈ {it['suggest']['qty']} шт на {it['suggest']['days']} дн."
            out.append({"key": it["key"], "shop": sp["profile"], "profile_id": sp["profile_id"], "title": (f"{line_title(it['line'])} · {it['title']}" if it.get("line") else it["title"]),
                        "status": it["status"], "text": act, "order_by": it["order_by"] or ""})
    out.sort(key=lambda x: (x["status"] != "red", x["order_by"]))
    return out
