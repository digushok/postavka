"""Режим «Новая партия»: сколько закупить каждого объёма и как разложить по кластерам — по прошлым партиям.

Данные — база «Статистики Ozon» (ozon_data), только чтение:
  sku_groups — группы SKU (одна группа = одна партия: карточки, созданные в один день, или руками);
  hist_posting_item (+ hist_posting) — заказы FBO с ценой продавца и кластерами;
  snap_stock_cluster — остатки по дням (когда товар/объём кончился).

Ход расчёта:
  1. старт продаж группы = первый день, когда товар продан по акционной цене: цена продавца хотя бы на
     promo_drop_pct % ниже цены первой продажи (или дата из launch_dates);
  2. по каждой группе-образцу от старта: продажи по дням (без исключённых дней и дней без наличия),
     пик = медиана 3 лучших дней за max_days, разгон = первые 3 дня как доля пика;
  3. доли объёмов — по дням, когда в наличии были все объёмы (если остатков нет — до дня, когда
     первый объём перестал продаваться); объём, кончившийся первым, — предупреждение;
  4. образцы усредняются с весом по свежести (ref_half_life_days); цена новой партии считается такой же;
  5. размер партии: продажи за target_days (разгон + пик) / sell_through — тогда к target_days продано
     sell_through партии;
  6. по объёмам: размер × доля, кратно коробке; количество, указанное пользователем, не меняется;
  7. по кластерам: спрос по заказам всех образцов (cluster_map, надбавки, мин. доли — как в «По спросу»),
     запаса нет — «долив» сводится к пропорции.
"""
import re
import sqlite3
from datetime import date, timedelta

import demand as DM

VOL = re.compile(r"(\d+(?:[.,]\d+)?)\s?(гб|тб|gb|tb)\b", re.I)


def variant(name):
    """«Флешка 64 ГБ» → «64 ГБ»; без объёма — None."""
    m = VOL.search(str(name or ""))
    if not m:
        return None
    return f"{m.group(1).replace(',', '.')} {'ТБ' if m.group(2).lower() in ('тб', 'tb') else 'ГБ'}"


def vol_key(v):
    if not v:
        return 1e18
    n, u = v.split()
    return float(n) * (1024 if u == "ТБ" else 1)


def excluded(rules, group, sku, day):
    for e in rules["exclusions"]:
        g = e.get("group")
        if g is not None and str(g) != str(group):
            continue
        if g is None and str(e.get("sku") or "*") not in ("*", str(sku)):
            continue
        if DM.excl_hit(e, day):                 # в «Новой партии» событие календаря всегда исключает дни
            return True
    return False


def _has_table(c, name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def groups(profile, path=None):
    """Группы SKU магазина: [{key, skus, variants, name, first, last, units}], свежие сверху."""
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    c = DM.connect(path)
    try:
        if not _has_table(c, "sku_groups"):
            raise DM.DemandError("В базе «Статистики Ozon» нет групп SKU — обновите «Статистику Ozon»")
        rows = c.execute(
            "SELECT g.group_key, i.sku, MAX(i.name), MIN(i.date_msk), MAX(i.date_msk), SUM(i.quantity) "
            "FROM sku_groups g JOIN hist_posting_item i ON i.shop = g.shop AND i.sku = g.sku AND i.scheme = 'FBO' "
            "WHERE g.shop = ? AND g.group_key IS NOT NULL GROUP BY 1, 2", (shop,)).fetchall()
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    out = {}
    for key, sku, name, first, last, units in rows:
        g = out.setdefault(key, {"key": key, "skus": [], "variants": [], "names": [], "first": first, "last": last,
                                 "units": 0})
        g["skus"].append(str(sku))
        v = variant(name)
        if v and v not in g["variants"]:
            g["variants"].append(v)
        g["names"].append(name or str(sku))
        g["first"], g["last"] = min(g["first"], first), max(g["last"], last)
        g["units"] += int(units or 0)
    res = []
    for g in out.values():
        g["variants"].sort(key=vol_key)
        g["name"] = re.sub(r"\s+", " ", VOL.sub("", min(g.pop("names"), key=len))).strip(" ,.-") or g["key"]
        res.append(g)
    res.sort(key=lambda g: g["first"], reverse=True)
    return {"shop": shop, "groups": res}


def _load_group(c, shop, key):
    skus = [r[0] for r in c.execute("SELECT sku FROM sku_groups WHERE shop = ? AND group_key = ?", (shop, key))]
    if not skus:
        return None
    q = ",".join("?" * len(skus))
    orders = c.execute(
        f"SELECT i.sku, i.date_msk, COALESCE(i.created_at, i.date_msk), i.price, i.quantity, i.name, "
        f"       (i.status = 'cancelled' OR p.status = 'cancelled'), COALESCE(p.cluster_to, ''), "
        f"       COALESCE(p.cluster_from, '') "
        f"FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        f"WHERE i.shop = ? AND i.scheme = 'FBO' AND i.sku IN ({q}) ORDER BY 3", (shop, *skus)).fetchall()
    stock = {}
    for sku, d, a in c.execute(f"SELECT sku, date_msk, SUM(available) FROM snap_stock_cluster "
                               f"WHERE shop = ? AND sku IN ({q}) GROUP BY 1, 2", (shop, *skus)):
        stock.setdefault(str(sku), {})[d] = a or 0
    return {"skus": [str(s) for s in skus], "orders": orders, "stock": stock}


def start_of(G, rules, key, warnings):
    """Старт продаж: первый день с ценой продавца ≤ (цена первой продажи × (1 − promo_drop_pct %))."""
    if key in rules["launch_dates"]:
        return str(rules["launch_dates"][key]), "задан вручную"
    drop = float(rules["promo_drop_pct"]) / 100
    first, start = {}, None
    for sku, d, _, price, *_ in G["orders"]:
        if not price:
            continue
        sku = str(sku)
        if sku not in first:
            first[sku] = price
        elif price <= first[sku] * (1 - drop) + 1e-6 and (start is None or d < start):
            start = d
    if start:
        return start, f"цена ниже первой на {rules['promo_drop_pct']}%"
    d0 = min((o[1] for o in G["orders"]), default=None)
    if d0:
        warnings.append(f"Группа {key}: цена не опускалась на {rules['promo_drop_pct']}% ниже первой — старт взят по "
                        f"первой продаже ({d0}); при необходимости задайте его в launch_dates")
    return d0, "первая продажа"


def profile_of(G, rules, key, today, warnings):
    """Продажи образца по дням от старта, пик, разгон, доли объёмов."""
    start, how = start_of(G, rules, key, warnings)
    if not start:
        return None
    s0 = date.fromisoformat(start)
    D = int(rules["max_days"])
    days = [(s0 + timedelta(days=k)).isoformat() for k in range(D)]
    days = [d for d in days if d < today.isoformat()]
    names = {}
    by_day = {d: {} for d in days}
    for sku, d, _, price, qty, name, cancelled, *_ in G["orders"]:
        sku = str(sku)
        names.setdefault(sku, name)
        if d in by_day and not (cancelled and not rules["count_cancelled"]):
            by_day[d][sku] = by_day[d].get(sku, 0.0) + float(qty or 0)
    var = {s: variant(names.get(s)) or s for s in G["skus"]}
    vars_ = sorted(set(var.values()), key=vol_key)
    st = G["stock"]
    has_stock = any(st.get(s) for s in G["skus"])

    def in_stock(s, d):
        x = st.get(s, {})
        return x.get(d, 1) > 0 if x else True

    good = [d for d in days if not all(excluded(rules, key, s, d) for s in G["skus"])
            and (not has_stock or any(in_stock(s, d) for s in G["skus"]))]
    tot = {d: sum(v for s, v in by_day[d].items() if not excluded(rules, key, s, d)) for d in good}
    if not good or not sum(tot.values()):
        warnings.append(f"Группа {key}: нет продаж от старта ({start})")
        return None
    best = sorted(tot.values(), reverse=True)[:3]
    peak = sorted(best)[len(best) // 2]
    ramp = []
    for k in range(3):
        d = (s0 + timedelta(days=k)).isoformat()
        ramp.append(min(1.0, tot[d] / peak) if d in tot and peak else None)
    # доли объёмов: дни, когда все объёмы в наличии; без остатков — пока продаются все
    out_day = {}
    for v in vars_:
        ss = [s for s in G["skus"] if var[s] == v]
        if has_stock:
            gone = [d for d in days if all(st.get(s) and not in_stock(s, d) for s in ss)]
        else:
            last = max((d for d in days if any(by_day[d].get(s) for s in ss)), default=None)
            gone = [d for d in days if last and d > last] if last and last < days[-1] else []
        if gone:
            out_day[v] = gone[0]
    cut = min(out_day.values()) if out_day else None
    share_days = [d for d in good if not cut or d < cut] or good[:1]
    units = {v: 0.0 for v in vars_}
    for d in share_days:
        for s, q in by_day[d].items():
            if not excluded(rules, key, s, d):
                units[var[s]] += q
    su = sum(units.values()) or 1
    first_out = min(out_day, key=lambda v: out_day[v]) if out_day else None
    if first_out and len(vars_) > 1:
        k = (date.fromisoformat(out_day[first_out]) - s0).days + 1
        warnings.append(f"Группа {key}: первым кончился {first_out} (на {k}-й день) — его доля в образце может быть "
                        f"занижена; доли посчитаны до этого дня")
    sold = sum(tot.values())
    return {"key": key, "start": start, "start_how": how, "peak": round(peak, 1), "ramp": ramp,
            "days": len(good), "sold": round(sold), "shares": {v: units[v] / su for v in vars_},
            "share_days": len(share_days), "first_out": first_out,
            "age": (today - s0).days, "cluster_orders": G["orders"]}


def plan(profile, products, clusters, refs, rules=None, today=None, path=None, skip=None):
    """products: [{sku, qty, name, box_size, multiple, boxes}] — новая партия (qty 0 — посчитать);
    refs — ключи групп-образцов из ozon_data."""
    rules = DM.check_rules(rules if rules is not None else (profile or {}).get("calc_rules") or {})
    today = today or date.today()
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    clusters = [{"id": str(c["id"]), "name": c["name"]} for c in clusters if c.get("id")]
    skip = {str(x) for x in (skip or [])}
    if not clusters:
        raise DM.DemandError("Нет списка кластеров Озона — проверьте подключение к Озону")
    if not refs:
        raise DM.DemandError("Выберите хотя бы одну прошлую партию-образец")
    products = [dict(p) for p in products if p.get("sku")]
    if not products:
        raise DM.DemandError("Укажите товары новой партии (шаг 1)")
    blocked = DM.blocked_clusters(rules, clusters, today)
    skip = skip | set(blocked)
    warnings, profs = [], []
    c = DM.connect(path)
    try:
        if not _has_table(c, "sku_groups"):
            raise DM.DemandError("В базе «Статистики Ozon» нет групп SKU — обновите «Статистику Ozon»")
        for key in refs:
            G = _load_group(c, shop, key)
            if not G:
                warnings.append(f"Группа {key}: нет в базе")
                continue
            p = profile_of(G, rules, key, today, warnings)
            if p:
                profs.append(p)
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    if not profs:
        raise DM.DemandError("По выбранным партиям нет продаж — выберите другие")
    hl = float(rules["ref_half_life_days"]) or 1e9
    w = {p["key"]: 0.5 ** (max(0, p["age"]) / hl) for p in profs}
    ws = sum(w.values())
    peak = sum(p["peak"] * w[p["key"]] for p in profs) / ws
    ramp = []
    for k in range(3):
        xs = [(p["ramp"][k], w[p["key"]]) for p in profs if p["ramp"][k] is not None]
        ramp.append(sum(a * b for a, b in xs) / sum(b for _, b in xs) if xs else 1.0)
    # доли объёмов по образцам (у каждого образца — свои объёмы)
    shares = {}
    for p in profs:
        for v, x in p["shares"].items():
            shares.setdefault(v, []).append((x, w[p["key"]]))
    # объёмы новой партии
    for p in products:
        p["variant"] = variant(p.get("full_name") or p.get("name")) or variant(p.get("name"))
    new_vars = [p["variant"] for p in products]
    vshare = {}
    for v in new_vars:
        xs = shares.get(v)
        if not xs:
            warnings.append(f"Объёма {v or '(не понятен по названию)'} нет в образцах — его доля не посчитана")
            vshare[v] = 0.0
            continue
        # среднее по образцам, где этот объём был; доли нормируются на объёмы новой партии
        vshare[v] = sum(a * b for a, b in xs) / sum(b for _, b in xs)
    sv = sum(vshare.values())
    if sv <= 0 and len(products) == 1:
        vshare = {new_vars[0]: 1.0}
        sv = 1.0
    vshare = {k: v / sv for k, v in vshare.items()} if sv else vshare
    # размер партии
    T = int(rules["target_days"])
    daily = [peak * (ramp[k] if k < 3 else 1.0) for k in range(max(T, 1))]
    sold_t = sum(daily[:T])
    size = sold_t / float(rules["sell_through"] or 1)

    def day_of(frac, total):
        acc, k = 0.0, 0
        while acc < frac * total and k < 400:
            acc += peak * (ramp[k] if k < 3 else 1.0)
            k += 1
        return k

    # по объёмам: размер × доля, кратно коробке; заданное пользователем — как есть
    rec = {}
    for p in products:
        step = int(p.get("box_size") or 1) if p.get("multiple") else 1
        x = size * vshare.get(p["variant"], 0)
        rec[p["sku"]] = int(round(x / step)) * step if step > 1 else int(round(x))
    for p in products:
        p["given"] = int(p.get("qty") or 0)
        p["qty"] = p["given"] or rec[p["sku"]]
    total = sum(p["qty"] for p in products)
    if any(p["given"] for p in products) and total and abs(total - size) / size > 0.25:
        warnings.append(f"Указано {total} шт, а по образцам на {T} дн. нужно ≈ {round(size)} шт — "
                        f"партия продастся примерно за {day_of(rules['sell_through'], total)} дн.")
    # спрос по кластерам — по заказам всех образцов
    dem, src, canc = {}, {}, {}
    for pr in profs:
        for sku, d, _, price, qty, name, cancelled, to, frm in pr["cluster_orders"]:
            q = float(qty or 0)
            cc = canc.setdefault(to, [0.0, 0.0])
            cc[1] += q
            if cancelled:
                cc[0] += q
            if cancelled and not rules["count_cancelled"]:
                continue
            if excluded(rules, pr["key"], sku, d):
                continue
            dem[to] = dem.get(to, 0.0) + q * w[pr["key"]]
            if frm:
                src.setdefault(to, {})
                src[to][frm] = src[to].get(frm, 0.0) + q
    s = sum(dem.values()) or 1
    dem = {k: v / s * peak for k, v in dem.items()}       # шт/день на пике
    sup = DM.to_supply(dem, src, rules, clusters, warnings)
    sup, uplift = DM.apply_rules(sup, rules, clusters)
    names = {c["id"]: c["name"] for c in clusters}
    out = []
    for p in products:
        _, send, layouts = DM.allocate(p, sup, {}, rules, clusters, skip)
        if p["qty"] and send and sum(send.values()) != p["qty"]:
            warnings.append(f"{p.get('name') or p['sku']}: распределено {sum(send.values())} шт из {p['qty']}")
        vs = vshare.get(p["variant"], 0)
        rows = {}
        for k in set(sup) | set(send):
            d = sup.get(k, 0.0) * vs
            rows[k] = {"name": names[k], "demand": round(d, 3), "ozon": 0, "now": 0, "way": 0,
                       "send": send.get(k, 0), "days_after": round(send.get(k, 0) / d, 1) if d > 0 else None,
                       "skip": k in skip}
        out.append({"sku": p["sku"], "variant": p["variant"], "share": round(vs * 100, 1), "qty": p["qty"],
                    "given": p["given"], "recommended": rec[p["sku"]], "send": send, "layouts": layouts,
                    "rows": rows, "level_days": 0, "cancel_pct": {}, "stock_date": None})
    cancel = {to: round(100 * a / t, 1) for to, (a, t) in canc.items() if t >= 5}
    refs_out = [{k: p[k] for k in ("key", "start", "start_how", "peak", "ramp", "days", "sold", "share_days",
                                   "first_out")} | {"shares": {v: round(x * 100, 1) for v, x in p["shares"].items()},
                                                    "weight": round(w[p["key"]] / ws * 100)} for p in profs]
    return {"mode": "new", "shop": shop, "rules": rules, "products": out, "refs": refs_out, "skip": sorted(skip - set(blocked)),
            "blocked": blocked, "peak": round(peak, 1), "ramp": [round(x, 2) for x in ramp], "size": round(size),
            "total": total, "days80": day_of(0.8, total), "days90": day_of(0.9, total),
            "uplift": uplift, "cancel_pct": cancel, "warnings": list(dict.fromkeys(warnings))}
