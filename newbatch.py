"""Режим «Новая партия»: сколько закупить каждого объёма и как разложить по кластерам — по прошлым партиям.

Данные — база «Статистики Ozon» (ozon_data), только чтение:
  sku_groups — группы SKU (одна группа = одна партия: карточки, созданные в один день, или руками);
  hist_posting_item (+ hist_posting) — заказы FBO с ценой продавца и кластерами;
  snap_stock_cluster — остатки по дням (когда товар/объём кончился).

Ход расчёта:
  1. старт продаж группы = первый день, когда товар продан по акционной цене: цена продавца хотя бы на
     promo_drop_pct % ниже цены первой продажи (или дата из launch_dates);
  2. по каждой группе-образцу от старта: реальные продажи по дням 0, 1, 2… (кривая партии). День, исключённый
     календарём или без товара, остаётся на своём месте пропуском и досчитывается по соседним дням (между ними —
     по прямой, в конце — средним двух последних известных); пик (медиана 3 лучших дней) и разгон — для справки;
  3. доли объёмов — по дням до того, как первый объём «кончился» (shares_window): по снимку остатков — его нет
     в больше чем половине кластеров, где он уже был, или осталось меньше variant_out_pct % наибольшего остатка;
     за дни без снимка — его доля в заказах упала вдвое при той же цене. Дни, когда цена объёма отличалась от
     обычной больше чем на share_price_pct %, в доли не берутся. Кончившийся первым и распродажа хвоста
     (цена ниже tail_sale_pct % обычной) — предупреждения; доли по дням — в ответе (refs[].daily);
  4. образцы усредняются по дням с весом по свежести (ref_half_life_days); цены новой партии сравниваются
     с образцами (если карточки уже есть в «Статистике Ozon») — расхождение больше 10% — предупреждение;
  5. размер партии: сумма средних продаж образцов по дням 0 … target_days − 1, делённая на sell_through;
  6. по объёмам: размер × доля, кратно коробке (или purchase_step); количество, указанное пользователем, не меняется;
     если задано общее количество (total) — оно (кратно purchase_step) раскладывается по долям объёмов на те объёмы,
     где количество не указано, методом наибольших остатков, кратно шагу каждого товара;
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
    stock, by_cl = {}, {}
    for sku, d, cl, a in c.execute(f"SELECT sku, date_msk, cluster_name, SUM(available) FROM snap_stock_cluster "
                                   f"WHERE shop = ? AND sku IN ({q}) GROUP BY 1, 2, 3", (shop, *skus)):
        stock.setdefault(str(sku), {})
        stock[str(sku)][d] = stock[str(sku)].get(d, 0) + (a or 0)
        by_cl.setdefault(str(sku), {}).setdefault(d, {})[cl] = a or 0
    return {"skus": [str(s) for s in skus], "orders": orders, "stock": stock, "stock_cl": by_cl}


def fill_gaps(vals):
    """Пропуски (None) — по соседним дням: между известными — по прямой, в конце — среднее двух последних
    известных, в начале — первое известное. Индексы дней не сдвигаются."""
    known = [i for i, v in enumerate(vals) if v is not None]
    if not known:
        return [0.0] * len(vals)
    out = list(vals)
    for i, v in enumerate(vals):
        if v is not None:
            continue
        prev = max((k for k in known if k < i), default=None)
        nxt = min((k for k in known if k > i), default=None)
        if prev is not None and nxt is not None:
            out[i] = vals[prev] + (vals[nxt] - vals[prev]) * (i - prev) / (nxt - prev)
        elif prev is not None:
            last = [vals[k] for k in known if k < i][-2:]
            out[i] = sum(last) / len(last)
        else:
            out[i] = vals[nxt]
    return out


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


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] + xs[(n - 1) // 2]) / 2 if n else None


def shares_window(G, rules, key, days, by_day, var, vars_, good, s0, warnings):
    """Окно долей объёмов образца и разбор по дням.

    Объём «кончился» в день d:
      • есть снимок остатков за d — его нет в больше чем половине кластеров, где он уже был, или суммарный
        остаток меньше variant_out_pct % наибольшего (начального) остатка, или 0;
      • снимка за d нет — его доля в заказах за d и d+1 упала в 2+ раза против прошлых дней при той же цене (±10%).
    Окно долей — дни до первого «кончившегося» объёма; дни, когда цена какого-то объёма отличалась от его обычной
    больше чем на share_price_pct %, в доли не берутся. Обычная цена — верхний квартиль дневных цен в дни 4–10 от старта.
    Распродажа хвоста — с первого дня (от 4-го), когда цена объёма ниже tail_sale_pct % обычной два дня подряд."""
    scl = G.get("stock_cl") or {}
    skus_of = {v: [s for s in G["skus"] if var[s] == v] for v in vars_}
    q = {v: {d: 0.0 for d in days} for v in vars_}
    for d in days:
        for s, x in by_day[d].items():
            if not excluded(rules, key, s, d):
                q[var[s]][d] += x
    tot = {d: sum(q[v][d] for v in vars_) for d in days}
    pr = {v: {} for v in vars_}
    for sku, d, _, price, qty, name, cancelled, *_ in G["orders"]:
        if d in by_day and price and not cancelled and str(sku) in var:
            pr[var[str(sku)]].setdefault(d, []).append(float(price))
    pm = {v: {d: _median(x) for d, x in pr[v].items()} for v in vars_}
    usual = {}
    for v in vars_:
        mid = [pm[v][d] for d in days[3:10] if d in pm[v]]
        early = [pm[v][d] for d in days[:10] if d in pm[v]]
        xs = sorted(mid if len(mid) >= 3 else early or list(pm[v].values()))
        usual[v] = xs[int(0.75 * (len(xs) - 1))] if xs else None     # верхний квартиль: ранняя распродажа не тянет вниз
    off_k = float(rules["share_price_pct"]) / 100
    tail_k = float(rules["tail_sale_pct"]) / 100
    out_k = float(rules["variant_out_pct"]) / 100

    def price_off(v, d):
        p, u = pm[v].get(d), usual.get(v)
        return bool(p and u and abs(p / u - 1) > off_k)

    def snap(v, d):
        cl, seen = {}, False
        for s in skus_of[v]:
            x = scl.get(s, {}).get(d)
            if x is not None:
                seen = True
                for name, a in x.items():
                    cl[name] = cl.get(name, 0) + (a or 0)
        return cl if seen else None

    snap_days = [d for d in days if any(snap(v, d) is not None for v in vars_)]
    out_day, out_how, sale_day, stock = {}, {}, {}, {v: {} for v in vars_}
    for v in vars_:
        seen, amax, base_v, base_t, n_base = set(), 0, 0.0, 0.0, 0
        for i, d in enumerate(days):
            x = snap(v, d)
            if x is not None:
                pos = {c for c, a in x.items() if a > 0}
                a = sum(x.values())
                stock[v][d] = (round(a), len(pos))
                seen |= pos
                amax = max(amax, a)
                if v not in out_day and amax > 0 and (a <= 0 or len(pos) < 0.5 * len(seen) or a < out_k * amax):
                    out_day[v], out_how[v] = d, "остаток"
            elif v not in out_day and n_base >= 3 and base_v >= 5 and base_t > 0:
                win = days[i:i + 2]
                wt = sum(tot[y] for y in win)
                wv = sum(q[v][y] for y in win)
                if wt >= 10 and wv / wt < 0.5 * base_v / base_t and not any(price_off(v, y) for y in win):
                    out_day[v], out_how[v] = d, "заказы"
            if v not in out_day and d in good and tot[d] > 0 and not price_off(v, d):
                base_v += q[v][d]
                base_t += tot[d]
                n_base += 1
        u = usual.get(v)
        priced = [d for d in days[3:] if d in pm[v]]
        for j, d in enumerate(priced):
            nxt = priced[j + 1] if j + 1 < len(priced) else None
            if u and pm[v][d] < tail_k * u and (nxt is None or pm[v][nxt] < tail_k * u):
                sale_day[v] = d
                break
    cut = min(out_day.values()) if out_day else None
    before = [d for d in good if not cut or d < cut]
    off_days = [d for d in before if any(price_off(v, d) for v in vars_)]
    share_days = [d for d in before if d not in off_days]
    if len(share_days) < 3 and len(before) > len(share_days):
        share_days = before
        warnings.append(f"Группа {key}: почти все дни до конца окна долей — с ценой не как обычно; доли посчитаны "
                        f"по всем этим дням — ненадёжно")
    elif off_days:
        warnings.append(f"Группа {key}: {len(off_days)} дн. с ценой объёма не как обычно (больше чем на "
                        f"{rules['share_price_pct']}%) не взяты в доли: "
                        + ", ".join(f"{(date.fromisoformat(d) - s0).days + 1}-й" for d in off_days))
    share_days = share_days or good[:1]
    nday = lambda d: (date.fromisoformat(d) - s0).days + 1     # noqa: E731 — день от старта, с 1
    first_out = min(out_day, key=lambda v: out_day[v]) if out_day else None
    if first_out and len(vars_) > 1:
        how = ("пропал из большинства кластеров / остаток ниже " + f"{rules['variant_out_pct']}% начального"
               if out_how[first_out] == "остаток" else "его доля в заказах упала вдвое при той же цене")
        warnings.append(f"Группа {key}: первым кончился {first_out} — на {nday(out_day[first_out])}-й день ({how}); "
                        f"доли посчитаны по дням до него. В образце его не хватило — в новой партии его долю, "
                        f"скорее всего, стоит увеличить")
    # распродажа «лишнего»: началась на 2+ дня раньше медианы концов по объёмам (распродажа или «кончился»),
    # или на её старте осталось больше tail_left_pct % наибольшего остатка; иначе — обычный конец партии
    ends = sorted(date.fromisoformat(sale_day.get(v) or out_day[v]).toordinal()
                  for v in vars_ if v in sale_day or v in out_day)
    med = (ends[len(ends) // 2] + ends[(len(ends) - 1) // 2]) / 2 if ends else None
    sale_flag = {}
    for v in sale_day:
        x = snap(v, sale_day[v])
        amax = max((a for a, _ in stock[v].values()), default=0)
        left = sum(x.values()) / amax if x is not None and amax else None
        early = med is not None and date.fromisoformat(sale_day[v]).toordinal() <= med - 2
        sale_flag[v] = bool(early or (left is not None and left > float(rules["tail_left_pct"]) / 100))
    for v in vars_:
        if sale_flag.get(v):
            warnings.append(f"Группа {key}: {v} — хвост распродавался со скидкой с {nday(sale_day[v])}-го дня (цена ниже "
                            f"{rules['tail_sale_pct']}% обычной) — его закупили больше, чем продалось бы по обычной "
                            f"цене; в новой партии его долю, скорее всего, стоит уменьшить")
    if not snap_days:
        warnings.append(f"Группа {key}: снимков остатков по кластерам за дни образца нет — конец окна долей найден "
                        f"по падению заказов объёма")
    elif len(snap_days) < len(days):
        warnings.append(f"Группа {key}: снимки остатков есть за {len(snap_days)} из {len(days)} дн. образца "
                        f"({_dm(snap_days[0])}–{_dm(snap_days[-1])}); в остальные дни конец окна — по падению заказов")
    share_set = set(share_days)
    daily = []
    for d in days:
        why = ("" if d in share_set else "календарь / нет товара" if d not in good else
               "после окна" if cut and d >= cut else "цена не как обычно" if d in off_days else "")
        daily.append({"n": nday(d), "date": d, "total": round(tot[d]), "use": d in share_set, "why": why,
                      "v": {v: {"q": round(q[v][d]), "share": round(100 * q[v][d] / tot[d], 1) if tot[d] else None,
                                "price": round(pm[v][d]) if d in pm[v] else None,
                                "stock": stock[v].get(d, (None, None))[0], "cl": stock[v].get(d, (None, None))[1],
                                "off": price_off(v, d)} for v in vars_}})
    info = {v: {"out": nday(out_day[v]) if v in out_day else None, "out_how": out_how.get(v),
                "sale": nday(sale_day[v]) if v in sale_day else None, "sale_flag": sale_flag.get(v, False),
                "usual": round(usual[v]) if usual.get(v) else None} for v in vars_}
    return {"share_days": share_days, "out_day": out_day, "first_out": first_out, "daily": daily, "info": info,
            "cut": nday(cut) if cut else None}


def _dm(d):
    return f"{d[8:10]}.{d[5:7]}"


def soldout_day(G, rules, all_days, today):
    """Первый день от старта (k ≥ 1), с которого образец «распродан»: суммарный остаток группы по снимку меньше
    soldout_stock_pct % наибольшего, или продано (с первой продажи до этого дня) больше soldout_sold_pct % партии.
    Партия = наибольшее (остаток по снимку + продано до снимка); без снимков — всё проданное, если продаж нет
    уже 7 дней (партия закончилась). Возвращает (k, причина) или None."""
    st = G["stock"]
    tot_stock = {}
    for s in G["skus"]:
        for d, a in (st.get(s) or {}).items():
            tot_stock[d] = tot_stock.get(d, 0) + (a or 0)
    sold_by = {}
    for sku, d, _, price, qty, name, cancelled, *_ in G["orders"]:
        if not cancelled:
            sold_by[d] = sold_by.get(d, 0.0) + float(qty or 0)
    order_days = sorted(sold_by)
    if not order_days:
        return None
    cum, acc = {}, 0.0          # продано до дня d (не включая d)
    for d in sorted(set(order_days) | set(tot_stock) | set(all_days)):
        cum[d] = acc
        acc += sold_by.get(d, 0.0)
    total = acc
    batch = max((a + cum[d] for d, a in tot_stock.items()), default=0)
    if not batch and order_days[-1] < (today - timedelta(days=7)).isoformat():
        batch = total
    sp, sl = float(rules["soldout_stock_pct"]) / 100, float(rules["soldout_sold_pct"]) / 100
    amax = max((a for d, a in tot_stock.items() if d < all_days[0]), default=0)
    for k, d in enumerate(all_days):
        if d >= today.isoformat():
            break
        a = tot_stock.get(d)
        if a is not None:
            amax = max(amax, a)
        if k < 1:
            continue
        if a is not None and amax > 0 and a < sp * amax:
            return k, f"остаток {round(a)} шт — меньше {rules['soldout_stock_pct']}% наибольшего ({round(amax)})"
        if batch and cum.get(d, 0) > sl * batch:
            return k, f"продано {round(cum[d])} из ≈{round(batch)} шт — больше {rules['soldout_sold_pct']}%"
    return None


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
    # кривая партии: продажи по дням от старта; пропуски (календарь, нет товара, образец моложе) — по соседним
    all_days = [(s0 + timedelta(days=k)).isoformat() for k in range(D)]
    raw = [tot.get(d) for d in all_days]
    young = sum(1 for d in all_days if d >= today.isoformat())
    so = soldout_day(G, rules, all_days, today)
    filled = [v is None for v in raw]
    if so:
        k0, why = so
        head = fill_gaps(raw[:k0])
        tail_n = head[-3:]
        level = sum(tail_n) / len(tail_n)
        decay = float(rules["soldout_decay"])
        curve = head + [level * decay ** (j + 1) for j in range(D - k0)]
        filled = filled[:k0] + [True] * (D - k0)
        T = min(int(rules["target_days"]), D)
        if k0 < T:
                warnings.append(f"Группа {key}: образец распродан на {k0 + 1}-й день от старта (д{k0}: {why}) — продажи "
                            f"падали из-за конца товара, а не спроса; дни д{k0}…д{T - 1} досчитаны: уровень "
                            f"{level:.0f} шт/день × {decay:g} в день")
    else:
        curve = fill_gaps(raw)
    gaps = sum(filled[:D - young]) if not so else sum(filled)
    # доли объёмов: дни до того, как первый объём «кончился», без дней с необычной ценой (см. shares_window)
    sw = shares_window(G, rules, key, days, by_day, var, vars_, good, s0, warnings)
    share_days, out_day, first_out = sw["share_days"], sw["out_day"], sw["first_out"]
    units = {v: 0.0 for v in vars_}
    for d in share_days:
        for s, q in by_day[d].items():
            if not excluded(rules, key, s, d):
                units[var[s]] += q
    su = sum(units.values()) or 1
    sold = sum(tot.values())
    # цены образца по объёмам: первая продажа и на старте (медиана цен продавца в дни 0–2)
    first_p, start_p = {}, {}
    for sku, d, _, price, *_ in G["orders"]:
        if not price:
            continue
        v = var.get(str(sku))
        first_p.setdefault(v, price)
        if start <= d < (s0 + timedelta(days=3)).isoformat():
            start_p.setdefault(v, []).append(price)
    start_p = {v: sorted(x)[len(x) // 2] for v, x in start_p.items()}
    return {"key": key, "start": start, "start_how": how, "peak": round(peak, 1), "ramp": ramp,
            "days": len(good), "sold": round(sold), "shares": {v: units[v] / su for v in vars_},
            "share_days": len(share_days), "first_out": first_out, "variants": sw["info"], "daily": sw["daily"], "cut": sw["cut"], "curve": curve,
            "filled": filled, "soldout": so[0] if so else None, "share_days_n": len(share_days), "gaps": gaps,
            "young": young, "prices": {"first": first_p, "start": start_p},
            "age": (today - s0).days, "cluster_orders": G["orders"]}


def _avg_price(profs, w, kind):
    out = {}
    for p in profs:
        for v, x in p["prices"][kind].items():
            out.setdefault(v, []).append((x, w[p["key"]]))
    return {v: sum(a * b for a, b in xs) / sum(b for _, b in xs) for v, xs in out.items()}


def price_check(products, profs, w, path, shop, warnings):
    """Цены новой партии против образцов: уровень и разрывы между соседними объёмами (больше 10% — предупреждение).
    Цена новой карточки — последняя цена с акциями продавца из «Статистики Ozon», если карточка там уже есть."""
    skus = [p["sku"] for p in products if str(p["sku"]).isdigit()]
    new = {}
    if skus:
        try:
            c = DM.connect(path)
            try:
                if _has_table(c, "snap_price"):
                    for sku, price in c.execute(
                            f"SELECT sku, COALESCE(marketing_seller_price, price) FROM snap_price s WHERE shop = ? "
                            f"AND sku IN ({','.join('?' * len(skus))}) AND snapshot_at = (SELECT MAX(snapshot_at) "
                            f"FROM snap_price x WHERE x.shop = s.shop AND x.sku = s.sku)", (shop, *map(int, skus))):
                        if price:
                            new[str(sku)] = float(price)
            finally:
                c.close()
        except (DM.DemandError, sqlite3.Error):
            pass
    vp = {p["variant"]: new[str(p["sku"])] for p in products if str(p["sku"]) in new and p["variant"]}
    _check_prices(vp, profs, w, warnings)
    return vp


def _check_prices(vp, profs, w, warnings):
    if not vp:
        warnings.append("Цены новой партии неизвестны (карточек ещё нет в «Статистике Ozon») — проверьте сами, что "
                        "цены и разрывы между объёмами как у образцов: иначе доли и темп продаж ненадёжны")
        return
    first, start = _avg_price(profs, w, "first"), _avg_price(profs, w, "start")
    off = []
    for v, x in vp.items():
        refs = [r for r in (first.get(v), start.get(v)) if r]
        if refs and min(abs(x / r - 1) for r in refs) > 0.10:
            off.append(f"{v}: {round(x)} ₽, у образцов {' / '.join(str(round(r)) for r in refs)} ₽")
    if off:
        warnings.append("Цена новой партии отличается от образцов больше чем на 10% (первая продажа / старт): "
                        + "; ".join(off) + " — доли и темп продаж ненадёжны")
    vs = sorted(vp, key=vol_key)
    gaps = []
    for a, b in zip(vs, vs[1:]):
        ref = first.get(b) and first.get(a) and first[b] / first[a]
        if ref and abs((vp[b] / vp[a]) / ref - 1) > 0.10:
            gaps.append(f"{a} → {b}: ×{vp[b] / vp[a]:.2f}, у образцов ×{ref:.2f}")
    if gaps:
        warnings.append("Разрывы цен между соседними объёмами не как у образцов (больше 10%): " + "; ".join(gaps)
                        + " — доли объёмов ненадёжны")


def split_total(total, items):
    """Разложить total по долям: items [(sku, доля, шаг)]. Кратно шагу каждого товара, методом наибольших остатков;
    то, что не делится на шаги, — товару с наибольшей долей. Возвращает {sku: шт}."""
    s = sum(x for _, x, _ in items)
    if total <= 0 or not items or s <= 0:
        return {sku: 0 for sku, _, _ in items}
    want = {sku: total * x / s for sku, x, _ in items}
    step = {sku: st for sku, _, st in items}
    out = {sku: int(want[sku] // step[sku]) * step[sku] for sku in want}
    left = total - sum(out.values())
    while left > 0:
        fit = [k for k in out if step[k] <= left]
        if not fit:
            break
        k = max(fit, key=lambda k: ((want[k] - out[k]) / step[k], want[k]))
        out[k] += step[k]
        left -= step[k]
    if left > 0:
        out[max(want, key=want.get)] += left
    return out


def plan(profile, products, clusters, refs, rules=None, today=None, path=None, skip=None, total=None):
    """total — сколько закупить всего (раскладывается по долям объёмов); products: [{sku, qty, name, box_size, multiple, boxes}] — новая партия (qty 0 — посчитать);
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
    min_win = int(rules["share_min_days"])
    for p in profs:
        # окно долей короче share_min_days — доля ненадёжна, вес образца в долях меньше пропорционально
        p["share_k"] = min(1.0, p["share_days_n"] / min_win) if min_win else 1.0
        if p["share_k"] < 1:
            warnings.append(f"Группа {p['key']}: доли объёмов посчитаны всего по {p['share_days_n']} дн. (меньше "
                            f"{min_win}) — ненадёжны, вес этого образца в долях уменьшен до "
                            f"{round(p['share_k'] * 100)}%")
        for v, x in p["shares"].items():
            shares.setdefault(v, []).append((x, w[p["key"]] * p["share_k"]))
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
    # кривая новой партии: средние продажи образцов по дням от старта (вес — свежесть образца)
    T = int(rules["target_days"])
    D = max(len(p["curve"]) for p in profs)
    curve = []
    for k in range(D):
        xs = [(p["curve"][k], w[p["key"]]) for p in profs if k < len(p["curve"])]
        curve.append(sum(a * b for a, b in xs) / sum(b for _, b in xs))
    for p in profs:
        if p["young"]:
            warnings.append(f"Группа {p['key']}: образцу меньше {rules['max_days']} дн. — последние {p['young']} дн. "
                            f"кривой досчитаны по последним известным дням")
    tail = sum(curve[-2:]) / len(curve[-2:]) if curve else 0.0

    def sales(k):
        return curve[k] if k < len(curve) else tail

    sold_t = sum(sales(k) for k in range(T))
    size = sold_t / float(rules["sell_through"] or 1)

    def day_of(frac, total):
        acc, k = 0.0, 0
        while acc < frac * total and k < 400:
            acc += sales(k)
            k += 1
        return k

    # по объёмам: размер × доля, кратно коробке (или purchase_step); заданное пользователем — как есть
    ps = int(rules["purchase_step"])
    rec = {}
    for p in products:
        p["step"] = int(p.get("box_size") or 1) if p.get("multiple") and p.get("box_size") else ps
        x = size * vshare.get(p["variant"], 0)
        rec[p["sku"]] = int(round(x / p["step"])) * p["step"]
    for p in products:
        p["given"] = int(p.get("qty") or 0)
        p["qty"] = p["given"] or rec[p["sku"]]
    total_in = None
    if total:
        total_in = int(round(float(total) / ps)) * ps
        if total_in != int(float(total)):
            warnings.append(f"Всего {int(float(total))} шт округлено до кратного {ps}: {total_in} шт")
        free = [p for p in products if not p["given"]]
        rest = total_in - sum(p["given"] for p in products)
        if rest < 0:
            warnings.append(f"Указанные вручную объёмы ({total_in - rest} шт) больше общего количества {total_in} шт")
        split = split_total(max(0, rest), [(p["sku"], vshare.get(p["variant"], 0), p["step"]) for p in free])
        for p in free:
            p["qty"] = split[p["sku"]]
    vp = price_check(products, profs, w, path, shop, warnings) or {}
    for p in profs:                      # цена объёма образца против плана / других образцов
        for v, inf in p["variants"].items():
            u = inf.get("usual")
            if not u:
                continue
            others = [q["variants"][v]["usual"] for q in profs if q is not p and (q["variants"].get(v) or {}).get("usual")]
            if v in vp:
                ref, what = vp[v], "в новой партии"
            elif len(others) >= 2:       # 3+ образца — против медианы всех: виден тот, что выбивается
                ref, what = _median(others + [u]), "обычно у образцов"
            elif others:
                ref, what = others[0], "у другого образца"
            else:
                continue
            dev = u / ref - 1
            if abs(dev) > float(rules["share_price_pct"]) / 100:
                inf["price_note"] = f"цена {u} ₽, {what} {round(ref)} ₽ ({dev * 100:+.0f}%)"
                warnings.append(f"Группа {p['key']}: {v} продавался по {u} ₽, {what} {round(ref)} ₽ ({dev * 100:+.0f}%) — "
                                f"его доля {p['shares'][v] * 100:.1f}% в этом образце может быть искажена ценой")
    total = sum(p["qty"] for p in products)
    if (any(p["given"] for p in products) or total_in) and total and abs(total - size) / size > 0.25:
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
                    "step": p["step"],
                    "given": p["given"], "recommended": rec[p["sku"]], "send": send, "layouts": layouts,
                    "rows": rows, "level_days": 0, "cancel_pct": {}, "stock_date": None})
    cancel = {to: round(100 * a / t, 1) for to, (a, t) in canc.items() if t >= 5}
    refs_out = [{k: p[k] for k in ("key", "start", "start_how", "peak", "ramp", "days", "sold", "share_days",
                                   "first_out", "gaps", "variants", "daily", "cut", "soldout", "filled")} | {"share_k": round(p["share_k"], 2)} | {"curve": [round(x, 1) for x in p["curve"]]} | {"shares": {v: round(x * 100, 1) for v, x in p["shares"].items()},
                                                    "weight": round(w[p["key"]] / ws * 100)} for p in profs]
    return {"mode": "new", "shop": shop, "rules": rules, "products": out, "refs": refs_out, "skip": sorted(skip - set(blocked)),
            "blocked": blocked, "peak": round(peak, 1), "ramp": [round(x, 2) for x in ramp], "size": round(size),
            "shares_avg": {v: round(sum(a * b for a, b in xs) / sum(b for _, b in xs) * 100, 1)
                           for v, xs in sorted(shares.items(), key=lambda kv: vol_key(kv[0]))},
            "curve": [round(x, 1) for x in curve], "sold_target": round(sold_t), "total_in": total_in,
            "purchase_step": ps,
            "total": total, "days80": day_of(0.8, total), "days90": day_of(0.9, total),
            "uplift": uplift, "cancel_pct": cancel, "warnings": list(dict.fromkeys(warnings))}
