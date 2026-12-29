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
import copy
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

import demand as DM
import progress as PR

VOL = re.compile(r"(\d+(?:[.,]\d+)?)\s?(гб|тб|gb|tb)\b", re.I)


def vol_gb(name):
    """Ёмкость в ГБ — единый числовой ключ объёма: «1 ТБ», «1024 ГБ», «1024 ГБ 1 ТБ», «2048GB» → 1024 / 2048.
    Берётся первое упоминание объёма в строке («1024 ГБ 1 ТБ» — один объём, не два). Без объёма — None."""
    m = VOL.search(str(name or ""))
    if not m:
        return None
    x = float(m.group(1).replace(",", "."))
    return x * 1024 if m.group(2).lower() in ("тб", "tb") else x


def variant(name):
    """«Флешка 64 ГБ» → «64 ГБ»; одна подпись на ёмкость: «1024 ГБ», «1 ТБ», «1024 ГБ 1 ТБ» → «1 ТБ»
    (от 1024 ГБ — в ТБ), так образцы и новые карточки с разными обозначениями — один объём. Без объёма — None."""
    gb = vol_gb(name)
    if gb is None:
        return None
    return f"{gb / 1024:g} ТБ" if gb >= 1024 else f"{gb:g} ГБ"


_GENERIC = {"micro", "microsd", "microsdxc", "microsdhc", "sd", "sdxc", "sdhc", "usb", "flash", "card", "class",
            "uhs", "gb", "tb", "mb", "type", "drive", "memory", "for", "and", "the", "with", "pro", "plus"}


def line_of(name):
    """Марка/линейка товара внутри партии: латинские слова названия без объёма и общих слов («REMAX», «BOROFONE»).
    В одной партии бывают две марки одного объёма — их цены и доли считаются отдельно. Не понять — «»."""
    n = VOL.sub(" ", str(name or "").lower())
    words = {w for w in re.findall(r"[a-z]{3,}", n) if w not in _GENERIC}
    return " ".join(sorted(words))


def ref_skus(var, names, weight):
    """Один SKU на объём для цен объёма: марка, у которой больше всего объёмов в группе (при равенстве — больше
    продаж), иначе SKU объёма с наибольшими продажами. var {sku: объём}, names {sku: название}, weight {sku: шт}."""
    lines = {}
    for s, v in var.items():
        lines.setdefault(line_of(names.get(s)), set()).add(v)
    sold = {}
    for s in var:
        ln = line_of(names.get(s))
        sold[ln] = sold.get(ln, 0) + weight.get(s, 0)
    main = max(lines, key=lambda ln: (len(lines[ln]), sold.get(ln, 0))) if lines else ""
    out = {}
    for v in set(var.values()):
        xs = [s for s in var if var[s] == v]
        own = [s for s in xs if line_of(names.get(s)) == main] or xs
        out[v] = max(own, key=lambda s: (weight.get(s, 0), s))
    return out


def vol_key(v):
    """Порядок объёмов: «64 ГБ» < «1 ТБ»; не объём (SKU без объёма в названии) — в конце."""
    gb = vol_gb(v)
    return 1e18 if gb is None else gb


def _has_table(c, name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def groups(profile, path=None, _conn=None, _shop=None, with_empty=False):
    """Группы SKU магазина: [{key, skus, variants, name, kind, items, first, last, units}], свежие сверху.
    items — [{sku, variant, name}] (для привязки SKU к черновику)."""
    if _conn is not None:
        shop, c = _shop, _conn
    else:
        path = path or DM.db_path(profile)
        shop, _ = DM.pick_shop(path, profile)
        c = DM.connect(path)
    try:
        if not _has_table(c, "sku_groups"):
            raise DM.DemandError("В базе «Статистики Ozon» нет групп SKU — обновите «Статистику Ozon»")
        # with_empty — и группы без продаж (только что созданные карточки): для привязки SKU к черновику
        stats, rows = sku_stats(c, shop), []
        for key, sku, made in c.execute("SELECT group_key, sku, MAX(substr(collected_at, 1, 10)) FROM sku_groups "
                                        "WHERE shop = ? AND group_key IS NOT NULL GROUP BY 1, 2", (shop,)):
            name, first, last, units, n = stats.get(str(sku), {}).get("FBO") or (None, None, None, None, 0)
            if n or with_empty:
                rows.append((key, sku, name, first or made or "", last or made or "", units or 0))
        offers = dict(((k, str(s)), o) for k, s, o in c.execute(
            "SELECT group_key, sku, offer_id FROM sku_groups WHERE shop = ?", (shop,)))
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        if _conn is None:
            c.close()
    out = {}
    for key, sku, name, first, last, units in rows:
        g = out.setdefault(key, {"key": key, "skus": [], "variants": [], "names": [], "first": first, "last": last,
                                 "units": 0, "items": []})
        g["skus"].append(str(sku))
        v = variant(name) or variant(offers.get((key, str(sku))))
        if v and v not in g["variants"]:
            g["variants"].append(v)
        g["items"].append({"sku": str(sku), "variant": v, "name": name or ""})
        g["names"].append(name or str(sku))
        g["first"], g["last"] = min(g["first"], first), max(g["last"], last)
        g["units"] += int(units or 0)
    res = []
    for g in out.values():
        g["variants"].sort(key=vol_key)
        g["all_names"] = g.pop("names")
        ks = {kind_of(n) for n in g["all_names"]} - {None}
        g["kind"] = ks.pop() if len(ks) == 1 else None
        real = [n for n in g["all_names"] if n and not str(n).isdigit()]      # у карточек без продаж названия нет
        g["name"] = (re.sub(r"\s+", " ", VOL.sub("", min(real, key=len))).strip(" ,.-") if real else "") or g["key"]
        res.append(g)
    res.sort(key=lambda g: g["first"], reverse=True)
    return {"shop": shop, "groups": res}


_MEMO = threading.local()


class memo:
    """На время одного расчёта (например, всего «Планирования» магазина) запоминает прочитанные группы и профили
    образцов: у нескольких партий одни и те же образцы — второй раз из базы не читаются и не считаются.
    Только в своём потоке; вне `with memo():` ничего не запоминается."""
    def __enter__(self):
        self.prev = getattr(_MEMO, "d", None)
        _MEMO.d = {} if self.prev is None else self.prev
        return self

    def __exit__(self, *a):
        _MEMO.d = self.prev


def _same(x):
    return x


STATS = {}                  # (файл базы, магазин) → (отпечаток базы, sku_stats): база не менялась — второй раз не читаем


def _db_sig(path):
    """Время и размер файла базы и его журнала -wal; менялась меньше 2 секунд назад — None (может меняться сейчас)."""
    sig = []
    for f in (path, path + "-wal"):
        try:
            st = os.stat(f)
        except OSError:
            sig.append(None)
            continue
        if time.time() - st.st_mtime < 2:
            return None
        sig.append((st.st_mtime_ns, st.st_size))
    return tuple(sig) if sig[0] else None


def sku_stats(c, shop):
    """Итоги заказов по товарам — одно чтение на все расчёты, пока база не изменилась (названия, первые и последние
    продажи нужны «Планированию», «Ценам», группам и подбору образцов). Не менять результат!
    {sku: {схема: (название, первый день, последний день, штук, заказов)}}."""
    def read():
        path = next((r[2] for r in c.execute("PRAGMA database_list") if r[1] == "main"), "")
        sig = _db_sig(path) if path else None      # отпечаток — до чтения: изменится во время него — прочитаем снова
        hit = STATS.get((path, shop))
        if sig and hit and hit[0] == sig:
            return hit[1]
        out = {}
        for sku, scheme, *r in c.execute("SELECT sku, scheme, MAX(name), MIN(date_msk), MAX(date_msk), SUM(quantity), "
                                         "COUNT(*) FROM hist_posting_item WHERE shop = ? GROUP BY sku, scheme", (shop,)):
            out.setdefault(str(sku), {})[scheme] = tuple(r)
        if sig:
            STATS[(path, shop)] = (sig, out)
        return out
    return _memo_get(("sku_stats", shop), read, _same)


def order_names(c, shop):
    """{sku: название из заказов} (любая схема); None — в заказах названия нет."""
    out = {}
    for sku, by in sku_stats(c, shop).items():
        out[sku] = max((r[0] for r in by.values() if r[0] is not None), default=None)
    return out


def _memo_get(key, fn, cp=copy.deepcopy):
    d = getattr(_MEMO, "d", None)
    if d is None:
        return fn()
    if key not in d:
        d[key] = fn()
    return cp(d[key])


def _copy_group(G):
    """Копия группы без глубокого копирования строк заказов (кортежи не меняются)."""
    if G is None:
        return None
    return {"skus": list(G["skus"]), "orders": list(G["orders"]),
            "stock": {k: dict(v) for k, v in G["stock"].items()},
            "stock_cl": {k: {d: dict(x) for d, x in v.items()} for k, v in G["stock_cl"].items()},
            "offers": dict(G["offers"])}


def _copy_profile(pw):
    """(профиль, предупреждения): заказы образца (кортежи) — без глубокого копирования, остальное — копия."""
    p, w = pw
    if p is None:
        return None, list(w)
    return {k: (list(v) if k == "cluster_orders" else copy.deepcopy(v)) for k, v in p.items()}, list(w)


def _load_group(c, shop, key):
    return _memo_get(("group", shop, key), lambda: _load_group_db(c, shop, key), _copy_group)


def _load_group_db(c, shop, key):
    rows = c.execute("SELECT sku, offer_id FROM sku_groups WHERE shop = ? AND group_key = ?", (shop, key)).fetchall()
    skus = [r[0] for r in rows]
    if not skus:
        return None
    offers = {str(s): o for s, o in rows}
    q = ",".join("?" * len(skus))
    orders = c.execute(
        f"SELECT i.sku, i.date_msk, COALESCE(i.created_at, i.date_msk), i.price, i.quantity, i.name, "
        f"       (i.status = 'cancelled' OR p.status = 'cancelled'), COALESCE(p.cluster_to, ''), "
        f"       COALESCE(p.cluster_from, '') "
        f"FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        f"WHERE i.shop = ? AND i.scheme = 'FBO' AND i.sku IN ({q}) ORDER BY 3", (shop, *skus)).fetchall()
    stock, by_cl = {}, {}
    cond, days = DM.snap_days(c, shop)
    for sku, d, cl, a in c.execute(f"SELECT sku, date_msk, cluster_name, SUM(available) FROM snap_stock_cluster "
                                   f"WHERE shop = ? AND sku IN ({q}) {cond}GROUP BY 1, 2, 3", (shop, *skus, *days)):
        stock.setdefault(str(sku), {})
        stock[str(sku)][d] = stock[str(sku)].get(d, 0) + (a or 0)
        by_cl.setdefault(str(sku), {}).setdefault(d, {})[cl] = a or 0
    return {"skus": [str(s) for s in skus], "orders": orders, "stock": stock, "stock_cl": by_cl, "offers": offers}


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


def _norm(s):
    return re.sub(r"[\s_\-]+", "", str(s or "")).lower()


def _when(s, end=False):
    """«2026-11-25» → «2026-11-25 00:00» (конец — «23:59»); «2026-11-25 15:00» / «2026-11-25T15:00» — как есть."""
    s = str(s or "").strip().replace("T", " ")
    return s[:10] + (" 23:59" if end else " 00:00") if len(s) <= 10 else s[:16]


def _shift(ts, days):
    return (datetime.strptime(ts, "%Y-%m-%d %H:%M") + timedelta(days=days)).strftime("%Y-%m-%d %H:%M") \
        if days and ts[:4] != "9999" else ts


def _msk(created, day):
    """Время заказа по Москве «ГГГГ-ММ-ДД ЧЧ:ММ»: created_at из «Статистики Ozon» — UTC (…Z); нет времени — полдень."""
    s = str(created or "")
    if len(s) >= 16 and s[10] in "T ":
        try:
            t = datetime.fromisoformat(s[:19])
        except ValueError:
            return day + " 12:00"
        if s.endswith("Z") or s[19:].startswith(("+00", "Z")) or len(s) == 19:
            t += timedelta(hours=3)
        x = t.strftime("%Y-%m-%d %H:%M")
        return x if x[:10] == day else day + " " + x[11:]
    return day + " 12:00"


def black_friday(year):
    """Последняя пятница ноября."""
    d = date(year, 11, 30)
    return d - timedelta(days=(d.weekday() - 4) % 7)


_CAL = {}                   # год → (календарь, его распродажи): спрашивают на каждый день каждого товара


def _cal_spans(rules, year):
    """Распродажи Озона из sale_calendar на этот год: [(с, по, affects, название)]. Результат не менять."""
    cal = rules.get("sale_calendar") or []
    hit = _CAL.get(year)
    if hit and hit[0] == cal:
        return hit[1]
    out = _cal_spans_of(cal, year)
    _CAL[year] = (copy.deepcopy(cal), out)
    return out


def _cal_spans_of(cal, year):
    out = []
    for e in cal:
        if "black_friday" in e:
            a = black_friday(year) - timedelta(days=int(e.get("black_friday") or 0))
            b = a + timedelta(days=max(1, int(e.get("days") or 1)) - 1)
        else:
            try:
                a = date.fromisoformat(f"{year}-{e['from']}")
                b = date.fromisoformat(f"{year}-{e['to']}")
            except (KeyError, ValueError):
                continue
        out.append((a.isoformat() + " 00:00", b.isoformat() + " 23:59", e.get("affects") or "both",
                    e.get("name") or "распродажа Озона"))
    return out


def sale_event(rules, day):
    """Распродажа Озона из sale_calendar на этот день: название или None."""
    for a, b, _, name in _cal_spans(rules, int(day[:4])):
        if a[:10] <= day <= b[:10]:
            return name
    return None


def _spans(rules, group, sku, year):
    """Исключения для товара группы: календарь Озона + exclusions (по группе — ключ или название группы, по SKU).
    Спрашивают на каждый заказ — в memo() считаются один раз (правила во время расчёта не меняются на месте)."""
    return _memo_get(("spans", id(rules), group, str(sku), year),
                     lambda: (rules, _spans_of(rules, group, sku, year)), _same)[1]     # rules — чтобы id не достался другим


def _spans_of(rules, group, sku, year):
    out = list(_cal_spans(rules, year))
    names = (_norm(group), _norm(rules.get("_gname")))
    for e in rules["exclusions"]:
        g = e.get("group")
        if g is not None:
            if _norm(g) not in names:
                continue
        elif str(e.get("sku") or "*") not in ("*", str(sku)):
            continue
        a = _when(e["from"])
        b = _shift(_when(e["to"], True), int(e.get("after_days") or 0))
        out.append((a, b, e.get("affects") or "both", e.get("reason") or "календарь"))
    return out


def _aff(a, kind):
    return kind == "any" or a == "both" or a == kind


def excluded(rules, group, sku, day, kind="volume"):
    """День задет исключением (хотя бы частично): причина или None. kind — volume (размер), shares (доли), any."""
    for a, b, aff, why in _spans(rules, group, sku, int(day[:4])):
        if _aff(aff, kind) and a <= day + " 23:59" and b >= day + " 00:00":
            return why
    return None


def excluded_at(rules, group, sku, ts, kind="shares"):
    """Момент ts («ГГГГ-ММ-ДД ЧЧ:ММ») попадает в исключение: причина или None."""
    for a, b, aff, why in _spans(rules, group, sku, int(ts[:4])):
        if _aff(aff, kind) and a <= ts <= b:
            return why
    return None


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] + xs[(n - 1) // 2]) / 2 if n else None


def _em_shares(cells, vars_):
    """Доли объёмов по ячейкам (объём, день) → шт, где объём в окне. Заказы ≈ доля объёма × спрос дня:
    поочерёдно уточняем доли и спрос дня (в днях, где часть объёмов отсечена, спрос дня считается по остальным).
    Если все объёмы в окне все дни — это просто штуки объёма / все штуки."""
    vs = [v for v in vars_ if any(k[0] == v for k in cells)]
    if not vs:
        return {}
    days = sorted({d for _, d in cells})
    tot_v = {v: sum(x for (a, _), x in cells.items() if a == v) for v in vs}
    s = {v: (tot_v[v] or 1e-9) / (sum(tot_v.values()) or 1) for v in vs}
    for _ in range(200):
        T = {}
        for d in days:
            have = [v for v in vs if (v, d) in cells]
            T[d] = sum(cells[(v, d)] for v in have) / (sum(s[v] for v in have) or 1e-9)
        new = {v: tot_v[v] / (sum(T[d] for d in days if (v, d) in cells) or 1e-9) for v in vs}
        z = sum(new.values()) or 1
        new = {v: x / z for v, x in new.items()}
        if max(abs(new[v] - s[v]) for v in vs) < 1e-7:
            s = new
            break
        s = new
    return s


def shares_window(G, rules, key, days, var, vars_, s0, warnings, next_start=None):
    """Окно долей объёмов образца (правила — docs/Правила_расчёта_Поставки.md, «Доли объёмов»).

    Окно образца: с д0 до распродажи партии (цена ≥ половины объёмов на tail_sale_pct %+ ниже их цены на старте),
    старта следующей партии; заказы в исключениях календаря/журнала (affects shares/both) не берутся — по времени заказа.
    Объём отсекается (дальше его дни — пропуск, только для него):
      • цены «перевернулись»: его цена ≥ цены следующего большего объёма или ≤ следующего меньшего (на старте было не
        так); отсекаются оба объёма пары; день, когда цены сдвинулись у всех, — нет;
      • его распродажа: цена на tail_sale_pct %+ ниже его цены на старте;
      • «кончился»: по снимку остатков — меньше variant_low_units шт или дня спроса в большинстве кластеров, где был
        (или остаток < variant_out_pct % наибольшего); снимка нет — его доля в дне < variant_low_orders_pct % обычной
        (обычная — по первым 5 дням окна) 2 дня подряд (только объёмы ≥ 20 шт/день; не в день смены его цены и не когда упали все объёмы разом).
    Своя цена ушла от стартовой > share_price_pct %, но не «перевернулась» — только пометка.
    Защита: у объёма после отсечений < 4 дней или < 100 заказов — «ненадёжно» (вес × 0,5); причина «кончился» — не
    отсекаем, «перевернулись»/распродажа — отсекаем всё равно.
    Доли — _em_shares по ячейкам (объём, день) в окне."""
    log = []

    def note(d, v, text):
        log.append({"d": (date.fromisoformat(d) - s0).days if d else None, "v": v or "", "text": text})

    dn = lambda d: (date.fromisoformat(d) - s0).days            # noqa: E731 — д от старта (с 0)
    dset = set(days)
    q = {v: {d: 0.0 for d in days} for v in vars_}
    pr = {v: {} for v in vars_}
    cut_at = {}                                                  # день → причина исключения (первая)
    part = {}
    n_canc = {}                                                  # отменённых штук (объём, день) — в спросе
    # цена объёма — по одному SKU (своя марка): у двух марок одного объёма цены разные, смесь даёт ложные скачки
    o_names, o_w = {}, {}
    for sku, d, created, price, qty, name, *_ in G["orders"]:
        o_names.setdefault(str(sku), name)
        o_w[str(sku)] = o_w.get(str(sku), 0) + float(qty or 0)
    ref = ref_skus({s: v for s, v in var.items() if s in G["skus"]}, o_names, o_w)
    for sku, d, created, price, qty, name, cancelled, to, frm in G["orders"]:
        s = str(sku)
        if d not in dset or s not in var:
            continue
        why = excluded_at(rules, key, s, _msk(created, d), "shares")
        if why:
            part.setdefault(d, why)
            continue
        if cancelled and not rules["count_cancelled"]:
            continue
        q[var[s]][d] += float(qty or 0)
        if cancelled:
            n_canc[(var[s], d)] = n_canc.get((var[s], d), 0.0) + float(qty or 0)
        if price and not cancelled and ref.get(var[s]) == s:
            pr[var[s]].setdefault(d, []).append(float(price))
    tot = {d: sum(q[v][d] for v in vars_) for d in days}
    for d in days:                                               # день целиком в исключении — нет в окне
        if d in part and not tot[d]:
            cut_at[d] = part[d]
        elif d not in part:
            why = None
            for s in G["skus"]:
                why = why or excluded(rules, key, s, d, "shares")
            if why and not tot[d]:
                cut_at[d] = why
    pm = {v: {d: _median(x) for d, x in pr[v].items()} for v in vars_}
    start_p = {}
    for v in vars_:
        first = [pm[v][d] for d in days if d in pm[v] and d not in cut_at][:3]
        start_p[v] = _median(first) if first else None
    off_k = float(rules["share_price_pct"]) / 100
    sale_k = float(rules["tail_sale_pct"]) / 100
    out_k = float(rules["variant_out_pct"]) / 100
    low_q = float(rules["variant_low_orders_pct"]) / 100
    low = float(rules["variant_low_units"])
    scl = G.get("stock_cl") or {}
    skus_of = {v: [s for s in G["skus"] if var[s] == v] for v in vars_}

    def snap(v, d):
        cl, seen = {}, False
        for s in skus_of[v]:
            x = scl.get(s, {}).get(d)
            if x is not None:
                seen = True
                for nm, a in x.items():
                    cl[nm] = cl.get(nm, 0) + (a or 0)
        return cl if seen else None

    qcl = {v: {} for v in vars_}          # заказы объёма по кластеру отгрузки — спрос кластера в день
    for sku, d, _, price, qty, name, cancelled, to, frm in G["orders"]:
        if d in dset and frm and str(sku) in var and not cancelled:
            x = qcl[var[str(sku)]].setdefault(d, {})
            x[frm] = x.get(frm, 0.0) + float(qty or 0)

    cut, out_day, out_how, sale_day, moved_note = {}, {}, {}, {}, {}
    seen = {v: set() for v in vars_}
    amax = {v: 0 for v in vars_}
    dem_cl = {v: {} for v in vars_}
    base_v = {v: [] for v in vars_}
    base_t = []
    base_vt = {v: [] for v in vars_}                             # (шт объёма, шт всех) по дням, пока объём не отсечён
    last_p = {}
    stock = {v: {} for v in vars_}
    group_end = None
    win = []                                                     # дни окна образца (без исключённых целиком)
    pairs = list(zip(vars_, vars_[1:]))
    was_ok = {}
    for i, d in enumerate(days):
        if next_start and d >= next_start:
            group_end = (d, "старт следующей партии")
            break
        if d in cut_at:
            prev = log[-1] if log else None
            if prev and prev.get("ex") == cut_at[d] and prev.get("to") == dn(d) - 1:
                prev["to"] = dn(d)
                prev["text"] = f"дни д{prev['d']}–д{dn(d)} исключены: {cut_at[d]}"
            else:
                note(d, "", f"день исключён: {cut_at[d]}")
                log[-1].update(ex=cut_at[d], to=dn(d))
            continue
        if d in part:
            note(d, "", f"день частично: заказы в исключении «{part[d]}» не берутся")
        p = {v: pm[v].get(d) for v in vars_}
        priced = [v for v in vars_ if p[v]]
        moved = [v for v in priced if last_p.get(v) and abs(p[v] / last_p[v] - 1) > 0.05]
        all_moved = len(priced) >= 2 and len(moved) >= 0.8 * len(priced)
        # распродажа партии: половина объёмов и больше — цена на 30%+ ниже их цены на старте
        dropped = [v for v in priced if i >= 1 and start_p[v] and p[v] <= sale_k * start_p[v]]
        if i >= 1 and dropped and len(dropped) >= len(vars_) / 2:
            group_end = (d, "распродажа партии: " + ", ".join(
                f"{v} {round(start_p[v])} → {round(p[v])}" for v in dropped))
            for v in dropped:
                sale_day.setdefault(v, d)
            break
        win.append(d)
        for v in dropped:
            sale_day.setdefault(v, d)
            if v not in cut:
                cut[v] = (d, f"распродажа: цена {round(start_p[v])} → {round(p[v])} "
                             f"({(p[v] / start_p[v] - 1) * 100:+.0f}% к старту)", "sale")
        # цены «перевернулись» с соседним объёмом
        cur = {v: p[v] or last_p.get(v) for v in vars_}
        for a, b in pairs:
            if not (start_p[a] and start_p[b] and cur[a] and cur[b]):
                continue
            now_ok = cur[a] < cur[b]
            # «перевернулись» — был порядок (меньший объём дешевле), стал ≥; равенство с самого старта — не в счёт
            if not now_ok and was_ok.get((a, b)) and (p[a] or p[b]) and not all_moved:
                # отсекаем оба: покупатели одного уходят к соседу, доля соседа тоже искажена
                why = f"цены перевернулись: {a} {round(cur[a])} ≥ {b} {round(cur[b])}"
                for vic in (a, b):
                    if vic not in cut:
                        cut[vic] = (d, why, "price")
            was_ok[(a, b)] = now_ok
        # своя цена ушла от стартовой больше чем на 10% — пометка
        for v in priced:
            if v not in moved_note and start_p[v] and abs(p[v] / start_p[v] - 1) > off_k:
                moved_note[v] = d
                note(d, v, f"цена менялась: {round(start_p[v])} → {round(p[v])} "
                           f"({(p[v] / start_p[v] - 1) * 100:+.0f}%) с д{i}")
        # «кончился»
        avg_t = sum(base_t) / len(base_t) if base_t else 0

        def hold(d):
            """Хоть один объём (от 20 шт/день) в день d продаёт ≥ 70% своих обычных шт/день (первые 5 дней окна)."""
            for u in vars_:
                b = base_vt[u][:5]
                a = sum(x for x, _ in b) / len(b) if b else 0
                if u not in cut and a >= 20 and q[u][d] >= 0.7 * a:
                    return True
            return False
        nxt = next((y for y in days[i + 1:] if y not in cut_at), None)
        for v in vars_:
            x = snap(v, d)
            if x is not None:
                n_dem = len(base_v[v])
                need = {c: max(low, dem_cl[v].get(c, 0.0) / n_dem if n_dem else 0.0) for c in x}
                pos = {c for c, a in x.items() if a >= need[c] and a > 0}
                a = sum(x.values())
                stock[v][d] = (round(a), len(pos))
                seen[v] |= {c for c, y in x.items() if y >= low}
                amax[v] = max(amax[v], a)
                if v not in out_day and amax[v] > 0 and (a <= 0 or len(pos & seen[v]) < 0.5 * len(seen[v])
                                                         or a < out_k * amax[v]):
                    out_day[v], out_how[v] = d, (f"остаток {round(a)} шт, есть в {len(pos & seen[v])} из "
                                                 f"{len(seen[v])} кластеров")
            elif v not in out_day and len(base_vt[v]) >= 2 and tot[d]:
                # «обычная» доля и шт/день — по первым 5 дням окна: иначе обычная сползает вслед за падением
                b5 = base_vt[v][:5]
                avg_v = sum(a for a, _ in b5) / len(b5)
                usual = sum(a for a, _ in b5) / (sum(t for _, t in b5) or 1)
                sh = q[v][d] / tot[d]
                sh2 = q[v][nxt] / tot[nxt] if nxt and tot.get(nxt) else None
                all_down = avg_t and tot[d] < 0.5 * avg_t
                if not all_down:
                    if (avg_v >= 20 and sh < low_q * usual and (sh2 is None or sh2 < low_q * usual)
                            and v not in moved):
                        out_day[v], out_how[v] = d, f"доля в дне {sh * 100:.1f}% при обычной {usual * 100:.1f}%"
                elif hold(d) and v not in moved:
                    # спрос дня упал, но не у всех (кто-то держит свои обычные шт/день) — кончаются объёмы, а не
                    # общий провал: доля тут не годится, сравниваем штуки с обычными шт/день объёма
                    n2 = q[v][nxt] if nxt else None
                    if avg_v >= 20 and q[v][d] < low_q * avg_v and (n2 is None or n2 < low_q * avg_v):
                        out_day[v], out_how[v] = d, (f"заказов в дне {round(q[v][d])} при обычных "
                                                     f"{avg_v:.0f} шт/день (упали не все объёмы)")
            if v in out_day and out_day[v] == d:
                note(d, v, f"кончился: {out_how[v]}")
                if v not in cut:
                    cut[v] = (d, f"кончился ({out_how[v]})", "out")
        for v in vars_:
            if v not in cut:
                base_v[v].append(q[v][d])
                base_vt[v].append((q[v][d], tot[d]))
                for c, y in (qcl[v].get(d) or {}).items():
                    dem_cl[v][c] = dem_cl[v].get(c, 0.0) + y
        base_t.append(tot[d])
        for v in priced:
            last_p[v] = p[v]
    if not group_end:                     # окно кончилось исключением до конца образца («с 25.11 15:00»)
        tail = None
        for d in reversed(days):
            if d in cut_at:
                tail = d
            else:
                break
        if tail and tail > days[0]:
            group_end = (tail, "исключение: " + cut_at[tail])
    if group_end:
        note(group_end[0], "", "конец окна: " + group_end[1])
    # защита: после отсечений у объёма < 4 дней или < 100 заказов — не отсекаем, «ненадёжно»
    unreliable, n_days = {}, {}
    for v in vars_:
        mine = [d for d in win if v not in cut or d < cut[v][0]]
        n_q = sum(q[v][d] for d in mine)
        if v in cut:
            note(cut[v][0], v, f"отсечён: {cut[v][1]}")
            if len(mine) < 4 or n_q < 100:
                # кончился / цены перевернулись / распродажа объёма — дни искажены, режем всегда; короткое окно — «ненадёжно»
                note(cut[v][0], v, f"окно короткое: {len(mine)} дн. и {round(n_q)} заказов — ненадёжно"
                     + ("; дней в окне нет — доля только из других образцов" if not mine else ""))
        mine = [d for d in win if v not in cut or d < cut[v][0]]
        n_q = sum(q[v][d] for d in mine)
        if v not in unreliable and (len(mine) < 4 or n_q < 100):
            unreliable[v] = f"окно {len(mine)} дн., {round(n_q)} шт"
        # ни одного заказа в окне (свежая партия, карточка без продаж) — данных о доле нет, а не «доля 0»
        n_days[v] = len(mine) if n_q > 0 else 0
        if not n_q:
            note(None, v, "нет заказов в окне — доля только из других образцов")
    cells = {(v, d): q[v][d] for v in vars_ for d in win if v not in cut or d < cut[v][0]}
    shares = _em_shares(cells, vars_)
    # окно долей словами: с какого по какое время, сколько штук (с отменами) по объёмам — чтобы сверить с ручным
    # подсчётом по выгрузке заказов; доли считаются по этим штукам (с отсечёнными днями — с поправкой, _em_shares)
    used = [d for d in win if any(cells.get((v, d)) for v in vars_)]
    window = None
    if used:
        def part_from(d):                                        # с какого времени день в исключении
            ts = [a for sk in G["skus"] for a, _, aff, _ in _spans(rules, key, sk, int(d[:4]))
                  if _aff(aff, "shares") and d + " 00:00" < a <= d + " 23:59"]
            return min(ts) if ts else None
        a, b = used[0], used[-1]
        pb = part_from(b) if b in part else None
        window = {"from": a + " 00:00",
                  "to": (datetime.strptime(pb, "%Y-%m-%d %H:%M") - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
                  if pb else b + " 23:59",
                  "days": len(used), "orders": round(sum(cells.values())),
                  "cancelled": round(sum(x for (v, d), x in n_canc.items() if (v, d) in cells)),
                  "units": {v: round(sum(x for (u, _), x in cells.items() if u == v)) for v in vars_},
                  "partial": [{"date": d, "from": part_from(d), "why": part[d]} for d in used if d in part],
                  "cut": {v: dn(c[0]) for v, c in cut.items()}, "em": bool(cut)}
    shares = {v: shares.get(v, 0.0) for v in vars_}
    first_out = min(out_day, key=lambda v: out_day[v]) if out_day else None
    if first_out and len(vars_) > 1:
        warnings.append(f"Группа {key}: первым кончился {first_out} — на д{dn(out_day[first_out])} "
                        f"({out_how[first_out]}). В образце его не хватило — в новой партии его долю, скорее всего, "
                        f"стоит увеличить")
    batch_sale = group_end[0] if group_end and group_end[1].startswith("распродажа") else None
    sale_flag = {}
    for v, d in sale_day.items():
        x = snap(v, d)
        left = sum(x.values()) / amax[v] if x is not None and amax[v] else None
        early = batch_sale is None or date.fromisoformat(d) <= date.fromisoformat(batch_sale) - timedelta(days=2)
        sale_flag[v] = bool(early or (left is not None and left > float(rules["tail_left_pct"]) / 100))
        if sale_flag[v]:
            warnings.append(f"Группа {key}: {v} — распродажа с д{dn(d)}, раньше остальных объёмов — его закупили "
                            f"больше спроса; в новой партии его долю, скорее всего, стоит уменьшить")
    cuts = [f"{v} с д{dn(c[0])} ({c[1]})" for v, c in cut.items()]
    if cuts:
        warnings.append(f"Группа {key}: отсечены объёмы — " + "; ".join(cuts) + ". Подробности — «Журнал исключений»")
    if unreliable:
        warnings.append(f"Группа {key}: ненадёжные доли — " + "; ".join(f"{v}: {x}" for v, x in unreliable.items())
                        + " — вес этих объёмов в долях уменьшен вдвое")
    usual = {v: _median([pm[v][d] for d in win if d in pm[v] and (v not in cut or d < cut[v][0])])
             for v in vars_}
    daily = []
    for d in days:
        in_win = d in win
        daily.append({"n": dn(d), "date": d, "total": round(tot[d]), "use": in_win,
                      "why": "" if in_win else cut_at.get(d) or ("после окна" if group_end and d >= group_end[0]
                                                                  else ""),
                      "v": {v: {"q": round(q[v][d]), "share": round(100 * q[v][d] / tot[d], 1) if tot[d] else None,
                                "price": round(pm[v][d]) if d in pm[v] else None,
                                "stock": stock[v].get(d, (None, None))[0], "cl": stock[v].get(d, (None, None))[1],
                                "off": not in_win or (v in cut and d >= cut[v][0])} for v in vars_}})
    info = {v: {"out": dn(out_day[v]) if v in out_day else None, "out_how": out_how.get(v),
                "sale": dn(sale_day[v]) if v in sale_day else None, "sale_flag": sale_flag.get(v, False),
                "cut": dn(cut[v][0]) if v in cut else None, "cut_why": cut[v][1] if v in cut else None,
                "moved": dn(moved_note[v]) if v in moved_note else None,
                "unreliable": unreliable.get(v), "days": n_days.get(v, 0),
                "usual": round(usual[v]) if usual.get(v) else None,
                "start_price": round(start_p[v]) if start_p.get(v) else None} for v in vars_}
    for x in log:
        x.pop("ex", None)
        x.pop("to", None)
    return {"shares": shares, "share_days_n": len(win), "out_day": out_day, "first_out": first_out,
            "daily": daily, "info": info, "log": log, "cut": dn(group_end[0]) if group_end else None,
            "cut_why": group_end[1] if group_end else None, "batch_sale": batch_sale, "window": window, "ref": ref}


def _dmy(d):
    return f"{d[8:10]}.{d[5:7]}.{d[:4]}"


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


def _words(name):
    return {w for w in re.findall(r"[a-zа-яё]+", VOL.sub("", str(name or "")).lower()) if len(w) > 2}


def _first_days(c, shop):
    """[(группа, первый день заказов)] всех групп магазина — в memo() читается один раз на расчёт."""
    def read():
        out = {}
        for key, sku in c.execute("SELECT group_key, sku FROM sku_groups WHERE shop = ? AND group_key IS NOT NULL "
                                  "ORDER BY 1", (shop,)):
            r = sku_stats(c, shop).get(str(sku), {}).get("FBO")
            if r:
                out[key] = min(x for x in (out.get(key), r[1]) if x) if out.get(key) or r[1] else None
        return list(out.items())
    return _memo_get(("first_days", shop), read, list)


def next_batch(c, shop, G, key, start, rules, D):
    """Следующая партия того же товара (названия совпадают ≥ 60% слов), стартовавшая в дни образца: (дата, ключ)."""
    end = (date.fromisoformat(start) + timedelta(days=D)).isoformat()
    mine = set()
    for o in G["orders"][:50]:
        mine |= _words(o[5])
    if not mine:
        return None
    best = None
    since = (date.fromisoformat(start) - timedelta(days=14)).isoformat()
    for k2, first in _first_days(c, shop):
        if k2 == key or not first or not since < first < end:
            continue
        G2 = _load_group(c, shop, k2)
        if not G2 or not G2["orders"]:
            continue
        theirs = set()
        for o in G2["orders"][:50]:
            theirs |= _words(o[5])
        if not theirs or len(mine & theirs) / len(mine | theirs) < 0.6:
            continue
        s2, _ = start_of(G2, rules, k2, [])
        if s2 and start < s2 < end and (best is None or s2 < best[0]):
            best = (s2, k2)
    return best


def journal_events(c, shop):
    """Ручные события журнала «Статистики Ozon» (events, source = manual): [{scope, sku, group, type, at, day, title}]."""
    if c is None or not _has_table(c, "events"):
        return []
    try:
        rows = c.execute("SELECT scope, sku, group_key, type, at_msk, date_msk, title FROM events "
                         "WHERE shop = ? AND source = 'manual' ORDER BY at_msk", (shop,)).fetchall()
    except sqlite3.Error:
        return []
    return [{"scope": r[0] or "shop", "sku": str(r[1]) if r[1] is not None else None, "group": r[2], "type": r[3],
             "at": _when(r[4] or r[5]), "day": r[5] or str(r[4] or "")[:10], "title": r[6] or r[3]}
            for r in rows if r[5] or r[4]]


def events_for(evs, G, key, rules):
    """События журнала → исключения образца (affects both): по магазину — этот день; по группе или её товару —
    с момента события и дальше («5 сд» с 25.11 15:00 — заказы до 15:00 ещё в окне)."""
    skus = set(G["skus"])
    extra = []
    for e in evs:
        if e["scope"] == "shop":
            extra.append({"from": e["day"], "to": e["day"], "affects": "both", "reason": "журнал: " + e["title"]})
        elif (e["scope"] == "group" and str(e["group"]) == str(key)) or (e["scope"] == "sku" and e["sku"] in skus):
            extra.append({"group": key, "from": e["at"], "to": "9999-12-31", "affects": "both",
                          "reason": f"журнал: {e['title']} (с {_dmy(e['at'][:10])} {e['at'][11:16]})"})
    return dict(rules, exclusions=list(rules["exclusions"]) + extra) if extra else rules


def profile_of(G, rules, key, today, warnings, c=None, shop=None, evs=None):
    """Продажи образца по дням от старта, кривая, доли объёмов (shares_window). В `memo()` — один раз на образец
    (те же правила, день и события)."""
    if getattr(_MEMO, "d", None) is None:
        return _profile_of(G, rules, key, today, warnings, c, shop, evs)
    mk = ("profile", shop, key, str(today), json.dumps(rules, sort_keys=True, default=str),
          json.dumps(evs, sort_keys=True, default=str), c is not None)

    def calc():
        w = []
        return _profile_of(G, rules, key, today, w, c, shop, evs), w
    p, w = _memo_get(mk, calc, _copy_profile)
    warnings.extend(w)
    return p


def _profile_of(G, rules, key, today, warnings, c=None, shop=None, evs=None):
    names = {}
    for sku, d, _, price, qty, name, *_ in G["orders"]:
        names.setdefault(str(sku), name)
    gname = re.sub(r"\s+", " ", VOL.sub("", min(names.values(), key=lambda n: len(str(n or "")), default="") or ""))
    rules = dict(rules, _gname=gname.strip(" ,.-"))
    start, how = start_of(G, rules, key, warnings)
    if not start:
        return None
    s0 = date.fromisoformat(start)
    D = int(rules["max_days"])
    nb = next_batch(c, shop, G, key, start, rules, D) if c is not None else None
    last = (s0 + timedelta(days=D)).isoformat()
    skus = {str(s) for s in G["skus"]}
    mine = lambda e: (e["scope"] == "shop" or (e["scope"] == "group" and str(e["group"]) == str(key))  # noqa: E731
                      or (e["scope"] == "sku" and e["sku"] in skus))
    in_sample = [e for e in (evs or []) if start <= e["day"] < last and mine(e)]
    rules = events_for(in_sample, G, key, rules)
    if in_sample:
        warnings.append(f"Группа {key}: события журнала «Статистики Ozon» в дни образца: "
                        + "; ".join(f"{_dmy(e['day'])} {e['at'][11:16] if e['scope'] != 'shop' else ''} {e['title']}"
                                    .replace("  ", " ") for e in in_sample))

    days = [(s0 + timedelta(days=k)).isoformat() for k in range(D)]
    days = [d for d in days if d < today.isoformat()]
    by_day = {d: {} for d in days}
    for sku, d, _, price, qty, name, cancelled, *_ in G["orders"]:
        if d in by_day and not (cancelled and not rules["count_cancelled"]):
            by_day[d][str(sku)] = by_day[d].get(str(sku), 0.0) + float(qty or 0)
    # объём SKU — по названию из заказов, иначе по артикулу; карточка группы без продаж и без объёма — не в счёт
    offers = G.get("offers") or {}
    var = {s: variant(names.get(s)) or variant(offers.get(s)) or s for s in G["skus"]}
    idle = [s for s in G["skus"] if s not in names and var[s] == s]
    if idle:
        G = dict(G, skus=[s for s in G["skus"] if s not in idle])
        for s in idle:
            var.pop(s)
        warnings.append(f"Группа {key}: SKU {', '.join(idle)} — без продаж и без объёма в артикуле, не учитываются")
    noname = sorted({v for v in var.values() if not variant(v)})
    if noname:
        warnings.append(f"Группа {key}: у SKU {', '.join(noname)} нет объёма в названии — доля считается как "
                        f"у отдельного товара, в новую партию не переносится")
    vars_ = sorted(set(var.values()), key=vol_key)
    st = G["stock"]
    has_stock = any(st.get(s) for s in G["skus"])

    def in_stock(s, d):
        x = st.get(s, {})
        return x.get(d, 1) > 0 if x else True

    # кривая (размер): дни, задетые исключением с affects volume/both, — пропуск
    vex = {d: next((w for w in (excluded(rules, key, s, d, "volume") for s in G["skus"]) if w), None) for d in days}
    good = [d for d in days if not vex[d] and (not has_stock or any(in_stock(s, d) for s in G["skus"]))]
    tot = {d: sum(by_day[d].values()) for d in good}
    if not good or not sum(tot.values()):
        warnings.append(f"Группа {key}: нет продаж от старта ({start})")
        return None
    best = sorted(tot.values(), reverse=True)[:3]
    peak = sorted(best)[len(best) // 2]
    ramp = []
    for k in range(3):
        d = (s0 + timedelta(days=k)).isoformat()
        ramp.append(min(1.0, tot[d] / peak) if d in tot and peak else None)
    # доли объёмов
    sw = shares_window(G, rules, key, days, var, vars_, s0, warnings, nb[0] if nb else None)
    all_days = [(s0 + timedelta(days=k)).isoformat() for k in range(D)]
    raw = [tot.get(d) for d in all_days]
    young = sum(1 for d in all_days if d >= today.isoformat())
    # конец кривой: следующая партия, распродажа партии, исключение до конца образца («с 25.11 15:00»)
    stops = ([(nb[0], f"старт следующей партии {nb[1]}")] if nb else [])
    if sw["batch_sale"]:
        stops.append((sw["batch_sale"], "распродажа партии"))
    tail = None
    for d in reversed(days):
        if vex[d]:
            tail = d
        else:
            break
    if tail and tail > days[0]:
        stops.append((tail, f"исключение до конца образца: {vex[tail]}"))
    stop = min(stops) if stops else None
    nk_stop = (date.fromisoformat(stop[0]) - s0).days if stop else None
    nk = (date.fromisoformat(nb[0]) - s0).days if nb else None
    so = soldout_day(G, rules, all_days[:nk_stop] if nk_stop else all_days, today)
    if nk_stop and not so and nk_stop >= 1:
        so = (nk_stop, stop[1])
    # кончившиеся объёмы вместе занимают ≥ soldout_out_share % долей — образец распродан (продажи падают из-за конца
    # товара, а «продано > 80%» замечает это позже)
    outs = sorted((x["cut"], v) for v, x in sw["info"].items()
                  if x.get("cut") is not None and (x.get("cut_why") or "").startswith("кончился"))
    acc, gone = 0.0, []
    for i, (k, v) in enumerate(outs):
        acc += sw["shares"].get(v, 0.0)
        gone.append(v)
        if i + 1 < len(outs) and outs[i + 1][0] == k:      # объёмы, кончившиеся в один день, — вместе
            continue
        if acc >= float(rules["soldout_out_share"]) / 100 and k >= 1:
            if not so or k < so[0]:
                so = (k, f"кончились {', '.join(gone)} — {acc * 100:.0f}% долей образца")
            break
    if nb:
        warnings.append(f"Группа {key}: на д{nk} ({_dmy(nb[0])}) стартовала следующая партия {nb[1]} — дни после её "
                        f"старта не берутся ни в доли, ни в «распродано»; кривая дальше досчитана")
    filled = [v is None for v in raw]
    if so:
        k0, why = so
        head = fill_gaps(raw[:k0])
        tail_n = head[-3:]
        # не выше последнего полного дня: иначе досчитанный день выше реального и кривая скачет вверх
        level = min(head[-1], sum(tail_n) / len(tail_n))
        decay = float(rules["soldout_decay"])
        curve = head + [level * decay ** (j + 1) for j in range(D - k0)]
        filled = filled[:k0] + [True] * (D - k0)
        T = min(int(rules["target_days"]), D)
        if k0 < T:
            warnings.append(f"Группа {key}: продажи образца с д{k0} — не обычный спрос ({why}); дни д{k0}…д{T - 1} "
                            f"досчитаны: уровень {level:.0f} шт/день (меньшее из последнего полного дня и "
                            f"среднего трёх последних) × {decay:g} в день")
    else:
        curve = fill_gaps(raw)
    gaps = sum(filled[:D - young]) if not so else sum(filled)
    sold = sum(tot.values())
    first_p, start_p = {}, {}
    for sku, d, _, price, *_ in G["orders"]:
        if not price:
            continue
        v = var.get(str(sku))
        if sw["ref"].get(v, str(sku)) == str(sku):
            first_p.setdefault(v, price)
    start_p = {v: x["start_price"] for v, x in sw["info"].items() if x["start_price"]}
    return {"key": key, "name": rules["_gname"], "start": start, "start_how": how, "peak": round(peak, 1),
            "ramp": ramp, "days": len(good), "sold": round(sold), "shares": sw["shares"],
            "share_days": sw["share_days_n"], "window": sw["window"], "share_days_n": sw["share_days_n"], "first_out": sw["first_out"],
            "variants": sw["info"], "daily": sw["daily"], "log": sw["log"], "cut": sw["cut"],
            "cut_why": sw["cut_why"], "curve": curve, "filled": filled, "soldout": so[0] if so else None,
            "soldout_why": so[1] if so else None,
            "next_batch": {"key": nb[1], "start": nb[0], "day": nk} if nb else None, "gaps": gaps,
            "young": young, "prices": {"first": first_p, "start": start_p}, "rules": rules,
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
                    # последний снимок каждого товара: у GROUP BY с одним MAX SQLite берёт остальные колонки из той же
                    # строки. Подзапрос на каждую строку читал все снимки магазина заново — минута на базе за год.
                    for sku, price, _at in c.execute(
                            f"SELECT sku, COALESCE(marketing_seller_price, price), MAX(snapshot_at) FROM snap_price "
                            f"WHERE shop = ? AND sku IN ({','.join('?' * len(skus))}) GROUP BY sku",
                            (shop, *map(int, skus))):
                        if price:
                            new[str(sku)] = float(price)
            finally:
                c.close()
        except (DM.DemandError, sqlite3.Error):
            pass
    # две марки одного объёма — цена объёма по одной (основной) марке, как у образцов
    pv = {str(p["sku"]): p["variant"] for p in products if p["variant"]}
    main = ref_skus(pv, {str(p["sku"]): p.get("full_name") or p.get("name") for p in products}, {})
    vp = {}
    for p in products:
        if not p["variant"] or main.get(p["variant"]) != str(p["sku"]):
            continue
        try:
            x = float(p.get("price") or 0)       # цена на старте, вписанная в окне «Новая партия», — важнее карточки
        except (TypeError, ValueError):
            x = 0
        if x > 0:
            vp[p["variant"]] = x
        elif str(p["sku"]) in new:
            vp[p["variant"]] = new[str(p["sku"])]
    _check_prices(vp, profs, w, warnings)
    return vp


def _check_prices(vp, profs, w, warnings):
    if not vp:
        warnings.append("Цены новой партии неизвестны (карточек ещё нет в «Статистике Ozon») — впишите «Цену на старте» "
                        "в окне результата: образцы с теми же разницами цен между объёмами получат больший вес в долях")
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



def within_split(products, profs, w, vshare, warnings):
    """Доля каждого товара новой партии: доля его объёма; у нескольких товаров одного объёма (разные марки) — делится
    по продажам этих марок того же объёма в образцах (вес — свежесть образца); марки нет в образцах — поровну.
    → {sku: доля}."""
    out, by_v = {}, {}
    for p in products:
        by_v.setdefault(p["variant"], []).append(p)
    for v, ps in by_v.items():
        vs = vshare.get(v, 0)
        if len(ps) == 1 or not v:
            for p in ps:
                out[p["sku"]] = vs
            continue
        lines = {p["sku"]: line_of(p.get("full_name") or p.get("name")) for p in ps}
        got = {}
        for pr in profs:
            for sku, d, _, price, qty, name, cancelled, *_ in pr["cluster_orders"]:
                if variant(name) == v:
                    ln = line_of(name)
                    got[ln] = got.get(ln, 0.0) + float(qty or 0) * w[pr["key"]]
        k = {sku: got.get(ln, 0.0) for sku, ln in lines.items()}
        if len(set(lines.values())) < len(ps) or not all(k.values()):
            k = {sku: 1.0 for sku in lines}
            how = "поровну (марок нет в образцах)"
        else:
            how = "по продажам марок в образцах"
        tot = sum(k.values())
        for p in ps:
            out[p["sku"]] = vs * k[p["sku"]] / tot
        warnings.append(f"{v}: {len(ps)} товара одного объёма — доля объёма {vs * 100:.1f}% поделена {how}: "
                        + ", ".join(f"{p.get('offer_id') or p['sku']} {out[p['sku']] * 100:.1f}%" for p in ps))
    return out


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


def bind_group(variants, items):
    """Привязка SKU к черновику: объёмы черновика ["64 ГБ", …] ↔ карточки группы [{sku, variant, name}].
    Возвращает {"pick": {объём: sku}, "missing": [объёмы без карточки], "extra": [карточки без объёма в черновике]}."""
    pick, used = {}, set()
    for v in variants:
        k = variant(v) or v                           # «2048 ГБ» черновика = «2 ТБ» карточки
        xs = [x for x in items if (variant(x.get("variant")) or x.get("variant")) == k and x["sku"] not in used]
        if len(xs) == 1 or xs:
            pick[v] = xs[0]["sku"]
            used.add(xs[0]["sku"])
    return {"pick": pick, "missing": [v for v in variants if v not in pick],
            "extra": [x for x in items if x["sku"] not in used]}


def top_skus(profile, path=None, days=30, limit=40, today=None, skip_kinds=("card", "flash")):
    """Самые продаваемые SKU магазина за последние days дней (заказы FBO с отменами), без карт памяти и флешек —
    подсказка при вписывании SKU в шаг 1: [{sku, name, offer_id, units, last}]."""
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    today = today or date.today()
    since = (today - timedelta(days=days)).isoformat()
    c = DM.connect(path)
    try:
        has_name = "name" in DM._columns(c, "hist_posting_item")
        rows = c.execute(
            f"SELECT sku, SUM(quantity), MAX(date_msk){', MAX(name)' if has_name else ', NULL'} FROM hist_posting_item "
            "WHERE shop = ? AND scheme = 'FBO' AND date_msk >= ? GROUP BY sku ORDER BY 2 DESC", (shop, since)).fetchall()
        offers = dict(c.execute("SELECT sku, offer_id FROM sku_groups WHERE shop = ?", (shop,)).fetchall()) \
            if _has_table(c, "sku_groups") else {}
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    known = (profile or {}).get("products") or {}
    out = []
    for sku, q, last, name in rows:
        name = name or (known.get(str(sku)) or {}).get("name") or ""
        if kind_of(name) in skip_kinds:
            continue
        out.append({"sku": str(sku), "name": name, "offer_id": offers.get(sku) or offers.get(str(sku)) or "",
                    "units": round(q or 0), "last": last})
        if len(out) >= limit:
            break
    return {"days": days, "items": out}


def kind_of(name):
    """Вид товара по названию: «card» — карты памяти, «flash» — флешки, None — не понять.
    «Роутер с сим картой», «зарядка USB» — не карта и не флешка (4.4.0): нужно «карта памяти» / microSD / «флеш…»."""
    n = str(name or "").lower().replace("ё", "е")
    if re.search(r"флеш|flash|usb[-\s]?накопител|накопител\w* usb|\d\s*(юсб|usb)\b", n):
        return "flash"
    if re.search(r"карт\w* памяти|micro\s?sd|\bsd\b|sdxc|sdhc|\d\s*(микро|сд)\b", n):
        return "card"
    return None


KINDS = {"card": "карты памяти", "flash": "флешки"}


def _real_days(p):
    """Дни кривой образца с реальными продажами: от старта до «распродан» / конца окна (дни календаря — в счёт:
    это распродажа Озона, а не нехватка товара)."""
    D = len(p["curve"])
    return p["soldout"] if p["soldout"] is not None else D - p["young"]


def auto_refs(c, shop, products, rules, today, kind, evs):
    """Сам подбирает образцы: кандидаты — группы магазина того же вида товара, ≥ 4 общих объёма с новой партией,
    старт не раньше auto_ref_days дней назад, не сама новая партия. Доли — окно ≥ 3 дн. и ≥ 300 заказов, до
    auto_ref_max самых свежих; размер — ≥ auto_size_min_days реальных дней кривой, до 3 самых свежих, слабая партия
    (пик < auto_size_peak_pct % наибольшего) — только в доли, если она не самая свежая.
    Возвращает (профили {key: (p, warnings)}, ключи долей, ключи размера, отчёт [{key, name, start, shares, size, why}],
    предупреждения)."""
    new_vars = {p["variant"] for p in products if p.get("variant")}
    need_v = min(4, len(new_vars)) or 1
    own = {str(p["sku"]) for p in products}
    gl = groups({"client_id": None}, None, _conn=c, _shop=shop)["groups"]
    since = (today - timedelta(days=int(rules["auto_ref_days"]))).isoformat()
    report, profs, warns = [], {}, []
    for gi, g in enumerate(gl):
        PR.report(gi, len(gl), f"Подбираю образцы: партия {gi + 1} из {len(gl)} — {g['name']}")
        r = {"key": g["key"], "name": g["name"], "start": None, "shares": False, "size": False, "why": "",
             "peak": None, "days": None}
        report.append(r)
        kinds = {kind_of(n) for n in g["all_names"]} - {None}
        both = len(set(g["variants"]) & new_vars)
        if own & set(g["skus"]):
            r["why"] = "это сама новая партия"
        elif kind and (len(kinds) > 1 or (kinds and kinds != {kind})):
            r["why"] = "смешанные товары" if len(kinds) > 1 else "другой вид товара"
        elif both < need_v:
            r["why"] = f"общих объёмов {both} (нужно {need_v})"
        elif g["last"] < since:
            r["why"] = f"старше {rules['auto_ref_days']} дн."
        if r["why"]:
            continue
        G = _load_group(c, shop, g["key"])
        w = []
        p = profile_of(G, rules, g["key"], today, w, c, shop, evs) if G else None
        if not p:
            r["why"] = "нет продаж от старта"
            continue
        r["start"] = p["start"]
        if p["start"] < since:
            r["why"] = f"старше {rules['auto_ref_days']} дн. (старт {_dmy(p['start'])})"
            continue
        profs[g["key"]] = (p, w)
        n_q = sum(sum(x["q"] for x in d["v"].values() if not x["off"]) for d in p["daily"] if d["use"])
        r["days"], r["peak"] = _real_days(p), p["peak"]
        r["share_days"], r["orders"] = p["share_days_n"], round(n_q)
        running = f" (идёт сейчас, д{p['age']})" if p["young"] and p["soldout"] is None else ""
        r["share_ok"] = p["share_days_n"] >= 3 and n_q >= 300
        if not r["share_ok"]:
            r["why_sh"] = f"окно долей {p['share_days_n']} дн., {round(n_q)} заказов{running}"
        r["size_ok"] = r["days"] >= int(rules["auto_size_min_days"])
        if not r["size_ok"]:
            r["why_sz"] = f"в кривой {r['days']} реальных дн.{running}"
    cand = sorted((r for r in report if r["key"] in profs), key=lambda r: r["start"], reverse=True)
    sh = [r for r in cand if r["share_ok"]][:int(rules["auto_ref_max"])]
    for r in cand:
        if r["share_ok"] and r not in sh:
            r["why_sh"] = f"сверх {rules['auto_ref_max']} самых свежих"
    sz_ok = [r for r in cand if r["size_ok"]]
    top = max((r["peak"] for r in sz_ok), default=0)
    pk = float(rules["auto_size_peak_pct"]) / 100
    sz = []
    for i, r in enumerate(sz_ok):
        if r["peak"] < pk * top:
            pct = round(100 * r["peak"] / top)
            if i == 0:           # самая свежая — не отсекаем: спрос мог упасть в целом
                warns.append(f"Размер: самая свежая партия {r['key']} слабее прошлых (пик {r['peak']:.0f} — {pct}% "
                             f"от {top:.0f}) — возможно, спрос упал в целом; проверьте размер")
            else:
                r["why_sz"] = f"слабая партия: пик {r['peak']:.0f} — {pct}% от {top:.0f}, только в доли"
                continue
        sz.append(r)
    for r in sz[3:]:
        r["why_sz"] = "сверх 3 самых свежих"
    sz = sz[:3]
    if not sz and cand:
        best = max(cand, key=lambda r: (r["days"], r["start"]))
        sz = [best]
        best.pop("why_sz", None)
        warns.append(f"Размер по одному образцу ({best['key']}, {best['days']} реальных дн. кривой): у остальных "
                     f"меньше {rules['auto_size_min_days']} дней — проверьте размер")
    for r in report:
        r["shares"], r["size"] = r in sh, r in sz
        if r["key"] in profs and not r["why"]:
            r["why"] = "; ".join(x for x in (r.get("why_sh") if not r["shares"] else "",
                                             r.get("why_sz") if not r["size"] else "") if x)
        for k in ("why_sh", "why_sz", "share_ok", "size_ok"):
            r.pop(k, None)
    report.sort(key=lambda r: (not (r["shares"] or r["size"]), r["start"] is None, r["start"] or ""), reverse=False)
    report = [r for r in report if r["shares"] or r["size"]] + \
        sorted([r for r in report if not (r["shares"] or r["size"])], key=lambda r: r["start"] or "", reverse=True)
    return profs, [r["key"] for r in sh], [r["key"] for r in sz], report, warns


def plan(profile, products, clusters, refs, rules=None, today=None, path=None, skip=None, total=None,
         share_refs=None, size_refs=None, days=None, kind=None):
    """total — сколько закупить всего (раскладывается по долям объёмов); products: [{sku, qty, name, box_size, multiple,
    boxes, price}] — новая партия (qty 0 — посчитать; price — цена на старте, если карточек ещё нет);
    refs — ключи групп-образцов из ozon_data; share_refs / size_refs — какие из них брать в доли и в размер (None — все);
    refs пусто — образцы подбираются сами (auto_refs); days — «на сколько дней партия» (только для этого расчёта);
    kind — вид товара новой партии (card / flash), если по названиям товаров не понять."""
    with memo():                            # группы и профили образцов читаются из базы один раз
        return _plan(profile, products, clusters, refs, rules, today, path, skip, total, share_refs, size_refs, days,
                     kind)


def _plan(profile, products, clusters, refs, rules, today, path, skip, total, share_refs, size_refs, days, kind):
    raw_rules = rules if rules is not None else (profile or {}).get("calc_rules") or {}
    rules = DM.check_rules(raw_rules)
    if days:
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise DM.DemandError("На сколько дней партия — целое число дней")
        if not 1 <= days <= 120:
            raise DM.DemandError("На сколько дней партия — от 1 до 120")
        rules = dict(rules, target_days=days)
    # откуда взяты правила размера — видно в окне результата
    size_rules = {k: {"value": rules[k], "src": "настройка магазина" if k in raw_rules else "по умолчанию"}
                  for k in ("target_days", "sell_through", "soldout_decay")}
    if days:
        size_rules["target_days"]["src"] = "введено"
    today = today or date.today()
    path = path or DM.db_path(profile)
    shop, _ = DM.pick_shop(path, profile)
    clusters = [{"id": str(c["id"]), "name": c["name"]} for c in clusters if c.get("id")]
    skip = {str(x) for x in (skip or [])}
    if not clusters:
        raise DM.DemandError("Нет списка кластеров Озона — проверьте подключение к Озону")
    products = [dict(p) for p in products if p.get("sku")]
    if not products:
        raise DM.DemandError("Укажите товары новой партии (шаг 1)")
    for p in products:
        p["variant"] = variant(p.get("full_name") or p.get("name")) or variant(p.get("name"))
    if not kind:
        ks = {kind_of(p.get("full_name") or p.get("name")) for p in products} - {None}
        kind = ks.pop() if len(ks) == 1 else None
    blocked = DM.blocked_clusters(rules, clusters, today)
    skip = skip | set(blocked)
    warnings, profs = [], []
    c = DM.connect(path)
    try:
        if not _has_table(c, "sku_groups"):
            raise DM.DemandError("В базе «Статистики Ozon» нет групп SKU — обновите «Статистику Ozon»")
        PR.report(0, 1, "Читаю прошлые партии из «Статистики Ozon»")
        evs = journal_events(c, shop)
        auto = None
        if not refs:
            if not kind:
                warnings.append("Вид товара новой партии не понятен (карты памяти / флешки) — образцы подобраны "
                                "любого вида; укажите вид в черновике")
            with PR.part(0.02, 0.9):
                cache, share_refs, size_refs, report, aw = auto_refs(c, shop, products, rules, today, kind, evs)
            if not share_refs:
                raise DM.DemandError("Подходящих прошлых партий не нашлось (того же вида товара, с 4+ общими "
                                     "объёмами, за последние " + str(rules["auto_ref_days"]) + " дн.) — выберите "
                                     "образцы сами")
            refs = list(dict.fromkeys(share_refs + size_refs))
            for key in refs:
                p, w = cache[key]
                warnings.extend(w)
                profs.append(p)
            warnings.extend(aw)
            auto = {"report": report, "kind": kind}
        manual = [] if auto else list(refs)
        for ki, key in enumerate(manual):
            PR.report(0.02 + 0.88 * ki / len(manual), 1, f"Образец {ki + 1} из {len(manual)}: продажи по дням")
            G = _load_group(c, shop, key)
            if not G:
                warnings.append(f"Группа {key}: нет в базе")
                continue
            p = profile_of(G, rules, key, today, warnings, c, shop, evs)
            if p:
                profs.append(p)
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    if not profs:
        raise DM.DemandError("По выбранным партиям нет продаж — выберите другие")
    all_profs = profs
    sh_keys = set(refs if share_refs is None else share_refs)
    sz_keys = set(refs if size_refs is None else size_refs)
    for p in all_profs:
        p["use_shares"], p["use_size"] = p["key"] in sh_keys, p["key"] in sz_keys
    profs = [p for p in all_profs if p["use_shares"]]          # образцы для долей
    zprofs = [p for p in all_profs if p["use_size"]]           # образцы для размера (кривая, пик)
    if not profs:
        raise DM.DemandError("Отметьте «доли» хотя бы у одного образца (с продажами)")
    if not zprofs:
        raise DM.DemandError("Отметьте «размер» хотя бы у одного образца (с продажами)")
    PR.report(0.9, 1, "Считаю размер партии, доли объёмов и кластеры")
    hl = float(rules["ref_half_life_days"]) or 1e9
    w = {p["key"]: 0.5 ** (max(0, p["age"]) / hl) for p in all_profs}
    ws = sum(w[p["key"]] for p in profs)
    zs = sum(w[p["key"]] for p in zprofs)
    peak = sum(p["peak"] * w[p["key"]] for p in zprofs) / zs
    ramp = []
    for k in range(3):
        xs = [(p["ramp"][k], w[p["key"]]) for p in zprofs if p["ramp"][k] is not None]
        ramp.append(sum(a * b for a, b in xs) / sum(b for _, b in xs) if xs else 1.0)
    # доли объёмов по образцам (у каждого образца — свои объёмы)
    for p in products:
        p["variant"] = variant(p.get("full_name") or p.get("name")) or variant(p.get("name"))
    vp = price_check(products, profs, w, path, shop, warnings) or {}
    notes = {}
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
                notes.setdefault(p["key"], []).append(f"{v} {u} ₽ ({what} {round(ref)} ₽, {dev * 100:+.0f}%)")
    for k, xs in notes.items():          # одно предупреждение на образец
        warnings.append(f"Группа {k}: цены объёмов не как {'в новой партии' if vp else 'у других образцов'} — "
                        + "; ".join(xs) + " — доли этих объёмов в образце могут быть искажены ценой")
    shares = {}
    min_win = int(rules["share_min_days"])
    # разный состав образцов: у образца без какого-то объёма новой партии (нет 2 ТБ) его доли — из 100% без этого
    # объёма, т. е. завышены. Приводим к общему составу: × (1 − средняя доля недостающих объёмов в других образцах)
    nv = {variant(x.get("full_name") or x.get("name")) or variant(x.get("name")) for x in products}
    has = {}
    for p in profs:
        for v, x in p["shares"].items():
            if p["variants"][v].get("days"):
                has.setdefault(v, []).append((x, w[p["key"]]))
    avg_has = {v: sum(a * b for a, b in xs) / sum(b for _, b in xs) for v, xs in has.items()}
    for p in profs:
        miss = [v for v in avg_has if v in nv and v not in p["shares"]]
        p["mix_k"] = max(0.0, 1 - sum(avg_has[v] for v in miss))
        if miss:
            warnings.append(f"Группа {p['key']}: в образце не было {', '.join(miss)} — доли остальных объёмов "
                            f"× {p['mix_k']:.2f} (доля {', '.join(miss)} — по другим образцам)")
    gap_rub = float(rules["share_gap_rub"])
    vs_new = sorted(vp, key=vol_key)
    for p in profs:
        # окно долей короче share_min_days — доля ненадёжна, вес образца в долях меньше пропорционально
        short = min(1.0, p["share_days_n"] / min_win) if min_win else 1.0
        if len(vs_new) >= 2:
            # цены новой партии известны: доли решают разницы цен между соседними объёмами — штраф за каждую пару,
            # где разница у образца (на старте) отличается от новой партии больше чем на share_gap_rub ₽
            sp = {v: i["start_price"] for v, i in p["variants"].items() if i.get("start_price")}
            bad = []
            for a, b in zip(vs_new, vs_new[1:]):
                if a in sp and b in sp and abs((sp[b] - sp[a]) - (vp[b] - vp[a])) > gap_rub:
                    bad.append(f"{a}→{b}: {round(sp[b] - sp[a]):+} ₽, в новой {round(vp[b] - vp[a]):+} ₽")
            pk = max(0.4, 0.85 ** len(bad))
            p["gap_bad"] = bad
            pwhy = [f"разница цен соседних объёмов не как в новой партии: {'; '.join(bad)}"] if bad else []
        else:
            priced = any(i.get("price_note") for i in p["variants"].values())
            # цена не как у других: ×0,75; вместе с коротким окном — ×0,5 (оба признака — доли почти не о спросе)
            pk = (0.5 if short < 1 else 0.75) if priced else 1.0
            pwhy = ["цена объёмов не как у других образцов"] if priced else []
        p["share_k"] = short * pk
        why = ([f"окно всего {p['share_days_n']} дн. (меньше {min_win})"] if short < 1 else []) + pwhy
        p["share_why"] = "; ".join(why)
        if p["share_k"] < 1:
            warnings.append(f"Группа {p['key']}: доли объёмов ненадёжны ({p['share_why']}) — вес этого образца "
                            f"в долях уменьшен до {round(p['share_k'] * 100)}%")
        for v, x in p["shares"].items():
            if not p["variants"][v].get("days"):      # после отсечений дней не осталось — доля только из других
                continue
            uk = 0.5 if p["variants"][v].get("unreliable") else 1.0
            shares.setdefault(v, []).append((x * p["mix_k"], w[p["key"]] * p["share_k"] * uk))
    # объёмы новой партии
    for p in products:
        p["variant"] = variant(p.get("full_name") or p.get("name")) or variant(p.get("name"))
    new_vars = [p["variant"] for p in products]
    vshare, no_share = {}, set()
    for p in products:
        if not p["variant"]:
            warnings.append(f"«{p.get('full_name') or p.get('name') or p['sku']}»: объём не распознан по названию "
                            f"(нужно «64 ГБ», «1 ТБ», «1024 ГБ») — доля не посчитана, задайте количество вручную")
    for v in new_vars:
        xs = shares.get(v)
        if not xs and v and any(v in p["variants"] for p in profs):
            warnings.append(f"{v}: доля не посчитана — во всех образцах его дни отсечены (цены, распродажа). "
                            f"Задайте количество вручную")
            vshare[v] = 0.0
            no_share.add(v)
            continue
        if not xs:
            if v:
                warnings.append(f"Объёма {v} нет в образцах — его доля не посчитана, задайте количество вручную")
            vshare[v] = 0.0
            no_share.add(v)
            continue
        # среднее по образцам, где этот объём был; доли нормируются на объёмы новой партии
        vshare[v] = sum(a * b for a, b in xs) / sum(b for _, b in xs)
    sv = sum(vshare.values())
    if sv <= 0 and len(products) == 1:
        vshare = {new_vars[0]: 1.0}
        sv = 1.0
    if no_share and sv:
        # у части объёмов доли нет — остальные не раздуваем до 100% (иначе потеря незаметна: всё уходит в другие
        # объёмы), они получают свою долю образцов; недостающее — в предупреждении
        warnings.append(f"Не распределено {round((1 - sv) * 100)}% партии — доля у "
                        f"{', '.join(v or 'объёма без названия' for v in sorted(no_share, key=lambda x: vol_key(x)))} "
                        f"не посчитана; остальные объёмы — со своими долями образцов")
    elif sv:
        vshare = {k: v / sv for k, v in vshare.items()}
    # кривая новой партии: средние продажи образцов по дням от старта (вес — свежесть образца)
    T = int(rules["target_days"])
    D = max(len(p["curve"]) for p in zprofs)
    fw = float(rules["filled_curve_weight"])
    curve = []
    for k in range(D):
        xs = [(p["curve"][k], w[p["key"]], p["filled"][k]) for p in zprofs if k < len(p["curve"])]
        # досчитанный день образца весит меньше реального; реальных в этот день нет ни у кого — веса обычные
        real = any(not f for _, _, f in xs)
        xs = [(a, b * (fw if f and real else 1.0)) for a, b, f in xs]
        curve.append(sum(a * b for a, b in xs) / sum(b for _, b in xs))
    for p in zprofs:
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

    # несколько товаров одного объёма (две марки): доля объёма делится между ними — по продажам марок этого
    # объёма в образцах долей, марки нет в образцах — поровну
    pshare = within_split(products, profs, w, vshare, warnings)
    # по объёмам: размер × доля, кратно коробке (или purchase_step); заданное пользователем — как есть
    ps = int(rules["purchase_step"])
    rec = {}
    for p in products:
        p["step"] = DM.buy_step(p, rules)            # своя кратность закупки товара / коробка / purchase_step
        x = size * pshare[p["sku"]]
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
        split = split_total(max(0, rest), [(p["sku"], pshare[p["sku"]], p["step"]) for p in free])
        for p in free:
            p["qty"] = split[p["sku"]]
    total = sum(p["qty"] for p in products)
    if (any(p["given"] for p in products) or total_in) and total and abs(total - size) / size > 0.25:
        warnings.append(f"Указано {total} шт, а по образцам на {T} дн. нужно ≈ {round(size)} шт — "
                        f"партия продастся примерно за {day_of(rules['sell_through'], total)} дн.")
    # спрос по кластерам — по заказам всех образцов
    dem, src, canc = {}, {}, {}
    for pr in all_profs:
        for sku, d, _, price, qty, name, cancelled, to, frm in pr["cluster_orders"]:
            q = float(qty or 0)
            cc = canc.setdefault(to, [0.0, 0.0])
            cc[1] += q
            if cancelled:
                cc[0] += q
            if cancelled and not rules["count_cancelled"]:
                continue
            if excluded(pr["rules"], pr["key"], sku, d, "any"):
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
        vs = pshare[p["sku"]]
        rows = {}
        for k in set(sup) | set(send):
            d = sup.get(k, 0.0) * vs
            rows[k] = {"name": names[k], "demand": round(d, 3), "ozon": 0, "now": 0, "way": 0,
                       "send": send.get(k, 0), "days_after": round(send.get(k, 0) / d, 1) if d > 0 else None,
                       "skip": k in skip}
        out.append({"sku": p["sku"], "variant": p["variant"], "share": round(vs * 100, 1), "qty": p["qty"],
                    "no_share": p["variant"] in no_share,
                    "step": p["step"],
                    "given": p["given"], "recommended": rec[p["sku"]], "send": send, "layouts": layouts,
                    "rows": rows, "level_days": 0, "cancel_pct": {}, "stock_date": None})
    cancel = {to: round(100 * a / t, 1) for to, (a, t) in canc.items() if t >= 5}
    sw_sum = sum(w[p["key"]] * p["share_k"] for p in profs) or 1
    refs_out = [{k: p[k] for k in ("key", "start", "start_how", "peak", "ramp", "days", "sold", "share_days",
                                   "first_out", "gaps", "variants", "daily", "cut", "soldout", "filled", "soldout_why",
                                   "next_batch", "cut_why", "log", "name", "use_shares", "use_size", "window")}
                | {"share_k": round(p.get("share_k", 1.0), 2), "share_why": p.get("share_why", ""),
                   "gap_bad": p.get("gap_bad", []), "curve": [round(x, 1) for x in p["curve"]],
                   "shares": {v: round(x * 100, 1) for v, x in p["shares"].items()},
                   # вес в долях — свежесть × надёжность (окно, цены), в размере — свежесть
                   "weight": round(w[p["key"]] * p["share_k"] / sw_sum * 100) if p["use_shares"] else None,
                   "size_weight": round(w[p["key"]] / zs * 100) if p["use_size"] else None}
                for p in all_profs]
    return {"mode": "new", "shop": shop, "rules": rules, "products": out, "refs": refs_out, "skip": sorted(skip - set(blocked)),
            "blocked": blocked, "peak": round(peak, 1), "ramp": [round(x, 2) for x in ramp], "size": round(size),
            "shares_avg": {v: round(sum(a * b for a, b in xs) / sum(b for _, b in xs) * 100, 1)
                           for v, xs in sorted(shares.items(), key=lambda kv: vol_key(kv[0]))},
            "curve": [round(x, 1) for x in curve], "sold_target": round(sold_t), "total_in": total_in,
            "size_rules": size_rules, "size_refs": [p["key"] for p in zprofs],
            "share_refs": [p["key"] for p in profs], "auto": auto, "kind": kind,
            "prices_new": {v: round(x) for v, x in vp.items()},
            "purchase_step": ps,
            "total": total, "days80": day_of(0.8, total), "days90": day_of(0.9, total),
            "uplift": uplift, "cancel_pct": cancel, "warnings": list(dict.fromkeys(warnings))}
