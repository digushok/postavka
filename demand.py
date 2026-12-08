"""Расчёт поставки по спросу: сколько штук каждого товара в какой кластер.

Данные — база программы «Статистика Ozon» (ozon_data, SQLite), только чтение:
  hist_posting_item + hist_posting — заказы FBO: дата, SKU, шт, статус, кластер доставки и отгрузки;
  snap_stock_cluster — остатки по кластерам на каждый день (доступно, в пути, в заявках…).

Ход расчёта (режим «пополнение», для каждого SKU отдельно):
  1. спрос по кластерам доставки, шт/день: заказы за demand_window_days, вес по давности
     (полураспад half_life_days), только дни, когда товар был в наличии, без дней из exclusions;
  2. кластеры доставки → кластеры отгрузки: cluster_map, иначе тот же кластер, иначе — откуда
     Озон фактически возил туда (cluster_from);
  3. поправки: local_uplift (кроме no_uplift), min_share;
  4. запас к приезду поставки = запас сейчас − спрос × lead_time_days (не меньше 0);
  5. «долив до уровня»: общий уровень L дней, каждому кластеру max(0, спрос × L − запас);
  6. округление по коробкам (кратность) методом наибольших остатков, неполная коробка — в dump-кластер.

Все правила — в DEFAULT_RULES, у магазина хранится своя копия (правится в «Настройках»).
"""
import json
import math
import os
import re
import sqlite3
import urllib.request
from datetime import date, timedelta

DEFAULT_DB = "/ozon_data/ozon.db"      # папка ozon_data подключается к контейнеру (server/compose.yml)

DEFAULT_RULES = {
    "demand_window_days": 60,
    "half_life_days": 14,
    "count_cancelled": True,
    "in_stock_only": True,
    "lead_time_days": 7,
    "stock_include_valid": True,
    "cluster_map": {
        "Новосибирск": {"Екатеринбург": 1},
        "Омск": {"Екатеринбург": 1},
        "Красноярск": {"Екатеринбург": 1},
        "Махачкала": {"Невинномысск": 1},
        "Дальний Восток": {"Екатеринбург": 0.5, "Уфа": 0.5},
    },
    "local_uplift": {"Самара": 1.25},
    "no_uplift": ["Беларусь"],
    "min_share": {"Калининград": 0.8},
    "min_units_per_cluster": 0,
    "small_cluster": "round",
    "rounding_dump_cluster": "Москва",
    "exclusions": [],
    # режим «Новая партия» (newbatch.py)
    "promo_drop_pct": 20,
    "launch_dates": {},
    "target_days": 14,
    "max_days": 21,
    "sell_through": 0.85,
    "ref_half_life_days": 90,
}

RULES_HELP = {
    "demand_window_days": "За сколько последних дней брать заказы",
    "half_life_days": "Через сколько дней вес заказа уменьшается вдвое (свежие заказы важнее)",
    "count_cancelled": "Считать отменённые заказы спросом (true) или нет (false)",
    "in_stock_only": "Учитывать только дни, когда товар был в наличии",
    "lead_time_days": "Сколько дней до прибытия поставки на склад — всё это время товар продаётся",
    "stock_include_valid": "Добавлять к запасу «готовится к продаже»",
    "cluster_map": "Кластер доставки → кластеры отгрузки с долями",
    "local_uplift": "Надбавка к спросу кластера (1.25 = +25%), например для нового кластера",
    "no_uplift": "Кластеры, к которым надбавка не применяется",
    "min_share": "Минимальная доля кластера в спросе, %",
    "min_units_per_cluster": "Меньше скольких штук в кластер не отправлять (0 — без ограничения)",
    "small_cluster": "Кластер, которому положено меньше коробки: round — решит округление, zero — 0, box — одна коробка",
    "rounding_dump_cluster": "Куда отправлять неполную коробку (остаток округления)",
    "exclusions": "Исключённые периоды: [{\"sku\": \"…\" или \"*\" (или \"group\": \"группа из «Статистики Ozon»\" — только для новой партии), \"from\": \"2026-11-01\", \"to\": \"2026-11-05\", \"reason\": \"…\"}]",
    "promo_drop_pct": "Новая партия: старт продаж — первый день, когда цена продавца ниже цены первой продажи на столько %",
    "launch_dates": "Новая партия: дата старта вручную, по группе: {\"2026-11-20\": \"2026-11-24\"}",
    "target_days": "Новая партия: за сколько дней от старта должна продаться партия",
    "max_days": "Новая партия: сколько дней от старта смотреть у партий-образцов",
    "sell_through": "Новая партия: какая доля партии должна продаться к target_days (0.85 = 85%)",
    "ref_half_life_days": "Новая партия: через сколько дней вес образца уменьшается вдвое (свежие партии важнее)",
}


class DemandError(ValueError):
    pass


def norm(name):
    return re.sub(r"[^0-9a-zа-я]+", "", str(name or "").lower().replace("ё", "е"))


def match_cluster(name, clusters):
    """Кластер отгрузки (из списка {id, name}) по названию: точное совпадение, затем вхождение."""
    n = norm(name)
    if not n:
        return None
    for c in clusters:
        if norm(c["name"]) == n:
            return c
    hits = [c for c in clusters if n in norm(c["name"]) or norm(c["name"]) in n]
    return min(hits, key=lambda c: len(c["name"])) if hits else None


def merged_rules(rules):
    out = json.loads(json.dumps(DEFAULT_RULES))
    for k, v in (rules or {}).items():
        if k in out:
            out[k] = v
    return out


def check_rules(rules):
    """Проверяет правила, присланные из «Настроек». Возвращает их в чистом виде или DemandError."""
    if not isinstance(rules, dict):
        raise DemandError("Правила — это объект {…}")
    bad = [k for k in rules if k not in DEFAULT_RULES]
    if bad:
        raise DemandError("Неизвестные правила: " + ", ".join(bad))
    r = merged_rules(rules)
    for k in ("demand_window_days", "half_life_days", "lead_time_days", "min_units_per_cluster", "promo_drop_pct",
              "target_days", "max_days", "sell_through", "ref_half_life_days"):
        if not isinstance(r[k], (int, float)) or r[k] < 0:
            raise DemandError(f"{k}: нужно число не меньше 0")
    if r["demand_window_days"] < 7:
        raise DemandError("demand_window_days: не меньше 7 дней")
    for k in ("cluster_map", "local_uplift", "min_share"):
        if not isinstance(r[k], dict):
            raise DemandError(f"{k}: нужен объект {{\"кластер\": …}}")
    for src, dst in r["cluster_map"].items():
        if not isinstance(dst, dict) or not dst or any(not isinstance(v, (int, float)) or v < 0 for v in dst.values()):
            raise DemandError(f"cluster_map «{src}»: нужны доли вида {{\"Екатеринбург\": 0.5, \"Уфа\": 0.5}}")
    for k in ("local_uplift", "min_share"):
        for c, v in r[k].items():
            if not isinstance(v, (int, float)) or v < 0:
                raise DemandError(f"{k} «{c}»: нужно число")
    if not 0 < r["sell_through"] <= 1:
        raise DemandError("sell_through: доля от 0 до 1, например 0.85")
    if not r["target_days"] >= 1 or not r["max_days"] >= 3:
        raise DemandError("target_days — не меньше 1, max_days — не меньше 3")
    if not isinstance(r["launch_dates"], dict):
        raise DemandError("launch_dates: нужен объект {\"группа\": \"ГГГГ-ММ-ДД\"}")
    if r["small_cluster"] not in ("round", "zero", "box"):
        raise DemandError("small_cluster: round, zero или box")
    if not isinstance(r["no_uplift"], list) or not isinstance(r["exclusions"], list):
        raise DemandError("no_uplift и exclusions — списки […]")
    for e in r["exclusions"]:
        if not isinstance(e, dict) or not e.get("from") or not e.get("to"):
            raise DemandError("exclusions: у каждого периода нужны from и to (ГГГГ-ММ-ДД)")
    return r


# ------------------------------------------------------------------ база ozon_data
def db_path(profile=None):
    return ((profile or {}).get("ozon_data_db") or os.environ.get("OZON_DATA_DB") or DEFAULT_DB).strip()


def connect(path):
    if not os.path.isfile(path):
        raise DemandError(f"Не найдена база «Статистики Ozon»: {path}. На сервере папку ozon_data нужно "
                          f"подключить к контейнеру postavka (server/compose.yml), затем Pull и Up")
    uri = "file:" + urllib.request.pathname2url(os.path.abspath(path)) + "?mode=ro"
    c = sqlite3.connect(uri, uri=True, timeout=15)
    c.execute("PRAGMA query_only=1")
    return c


def shops_of(path):
    """Магазины в базе ozon_data: [{code, name, client_id}] (имена и Client-Id — из её shops.json)."""
    info = {}
    try:
        with open(os.path.join(os.path.dirname(path), "shops.json"), encoding="utf-8") as f:
            for s in json.load(f).get("shops") or []:
                info[s.get("code")] = {"name": s.get("name") or s.get("code"), "client_id": str(s.get("client_id") or "")}
    except (OSError, ValueError):
        pass
    c = connect(path)
    try:
        codes = [r[0] for r in c.execute("SELECT DISTINCT shop FROM hist_posting_item WHERE scheme='FBO'")]
    except sqlite3.Error as e:
        raise DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    return [dict(code=x, **info.get(x, {"name": x, "client_id": ""})) for x in sorted(set(codes) | set(info))]


def pick_shop(path, profile):
    """Магазин ozon_data для магазина «Поставок»: выбранный в настройках, иначе по Client-Id."""
    want = (profile or {}).get("ozon_data_shop")
    shops = shops_of(path)
    if want and any(s["code"] == want for s in shops):
        return want, shops
    cid = str((profile or {}).get("client_id") or "")
    hit = [s for s in shops if cid and s.get("client_id") == cid]
    if hit:
        return hit[0]["code"], shops
    if len(shops) == 1:
        return shops[0]["code"], shops
    raise DemandError("Не понятно, какой магазин «Статистики Ozon» брать — выберите его в «Настройках» → «Расчёт по спросу»")


def load_sku(c, shop, sku, since, until):
    """Заказы по дням и кластерам и остатки SKU из базы ozon_data."""
    orders = c.execute(
        "SELECT i.date_msk, COALESCE(p.cluster_to, ''), COALESCE(p.cluster_from, ''), "
        "       (i.status = 'cancelled' OR p.status = 'cancelled'), SUM(i.quantity) "
        "FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND p.posting_number = i.posting_number "
        "WHERE i.shop = ? AND i.sku = ? AND i.scheme = 'FBO' AND i.date_msk >= ? AND i.date_msk <= ? "
        "GROUP BY 1, 2, 3, 4", (shop, int(sku), since, until)).fetchall()
    daily_stock = dict(c.execute(
        "SELECT date_msk, SUM(available) FROM snap_stock_cluster WHERE shop = ? AND sku = ? AND date_msk >= ? "
        "GROUP BY date_msk", (shop, int(sku), since)).fetchall())
    last = c.execute("SELECT MAX(date_msk) FROM snap_stock_cluster WHERE shop = ? AND sku = ?",
                     (shop, int(sku))).fetchone()[0]
    stock = []
    if last:
        stock = c.execute(
            "SELECT cluster_name, SUM(available), SUM(valid), SUM(requested), SUM(transit), SUM(replenishment), "
            "       MAX(ads_cluster) FROM snap_stock_cluster WHERE shop = ? AND sku = ? AND date_msk = ? "
            "GROUP BY cluster_name", (shop, int(sku), last)).fetchall()
    return orders, daily_stock, last, stock


# ------------------------------------------------------------------ расчёт
def excluded(rules, sku, day):
    for e in rules["exclusions"]:
        if e.get("group") is not None:          # по группе — только в режиме «Новая партия»
            continue
        if str(e.get("sku") or "*") in ("*", str(sku)) and str(e["from"]) <= day <= str(e["to"]):
            return True
    return False


def demand_by_cluster(orders, daily_stock, rules, sku, today):
    """Спрос по кластерам доставки, шт/день (взвешенно по давности), доля отмен, откуда возили.
    Возвращает (спрос {кластер_доставки: шт/день}, отмены {кластер: (отменено, всего)},
    откуда {кластер_доставки: {кластер_отгрузки: шт}}, дней в расчёте, дней без наличия)."""
    W = int(rules["demand_window_days"])
    hl = float(rules["half_life_days"]) or 1e9
    days = [(today - timedelta(days=i)).isoformat() for i in range(1, W + 1)]
    known = bool(daily_stock)
    use, no_stock = {}, 0
    for i, d in enumerate(days, 1):
        if excluded(rules, sku, d):
            continue
        if rules["in_stock_only"] and known and d in daily_stock and not (daily_stock[d] or 0) > 0:
            no_stock += 1
            continue
        use[d] = 0.5 ** (i / hl)
    wsum = sum(use.values())
    dem, canc, src = {}, {}, {}
    for d, to, frm, cancelled, q in orders:
        q = float(q or 0)
        c = canc.setdefault(to, [0.0, 0.0])
        c[1] += q
        if cancelled:
            c[0] += q
        if d not in use or (cancelled and not rules["count_cancelled"]):
            continue
        dem[to] = dem.get(to, 0.0) + use[d] * q
        if frm:
            src.setdefault(to, {})
            src[to][frm] = src[to].get(frm, 0.0) + q
    if wsum > 0:
        dem = {k: v / wsum for k, v in dem.items()}
    return dem, canc, src, len(use), no_stock


def to_supply(dem, src, rules, clusters, warnings):
    """Спрос по кластерам доставки → по кластерам отгрузки {cluster_id: шт/день}."""
    out = {}
    cmap = {norm(k): v for k, v in rules["cluster_map"].items()}

    def add(cl, v):
        out[cl["id"]] = out.get(cl["id"], 0.0) + v

    for to, v in dem.items():
        if v <= 0:
            continue
        m = cmap.get(norm(to))
        if m:
            tot = sum(m.values()) or 1
            for name, part in m.items():
                cl = match_cluster(name, clusters)
                if cl:
                    add(cl, v * part / tot)
                else:
                    warnings.append(f"Правило cluster_map: кластер «{name}» не найден среди кластеров Озона")
            continue
        cl = match_cluster(to, clusters) if to else None
        if cl:
            add(cl, v)
            continue
        frm = {}
        for name, q in (src.get(to) or {}).items():
            hit = match_cluster(name, clusters)
            if hit:
                frm[hit["id"]] = frm.get(hit["id"], 0.0) + q
        if frm:
            tot = sum(frm.values())
            for cid, q in frm.items():
                out[cid] = out.get(cid, 0.0) + v * q / tot
            warnings.append(f"Кластер доставки «{to or 'не указан'}» — нет в правилах, спрос отдан туда, "
                            f"откуда Озон возил: {', '.join(next(c['name'] for c in clusters if c['id'] == k) for k in frm)}")
        else:
            warnings.append(f"Кластер доставки «{to or 'не указан'}» ({v:.2f} шт/день) — не понятно, откуда его "
                            f"возить; добавьте его в cluster_map")
    return out


def apply_rules(sup, rules, clusters):
    """Надбавки local_uplift (кроме no_uplift) и минимальные доли min_share."""
    names = {c["id"]: c["name"] for c in clusters}
    no = [norm(x) for x in rules["no_uplift"]]
    up = {}
    for name, k in rules["local_uplift"].items():
        cl = match_cluster(name, clusters)
        if cl and not any(n and (n in norm(cl["name"]) or norm(cl["name"]) in n) for n in no):
            up[cl["id"]] = float(k)
    out = {cid: v * up.get(cid, 1.0) for cid, v in sup.items()}
    total = sum(out.values())
    for name, pct in rules["min_share"].items():
        cl = match_cluster(name, clusters)
        if cl and total > 0:
            out[cl["id"]] = max(out.get(cl["id"], 0.0), total * float(pct) / 100)
    return out, {names[k]: v for k, v in up.items()}


def fill_level(demand, stock, qty):
    """Уровень L дней: Σ max(0, спрос × L − запас) = qty. Возвращает (L, {кластер: идеальное шт})."""
    ids = [k for k, v in demand.items() if v > 0]
    if not ids or qty <= 0:
        return 0.0, {}
    f = lambda L: sum(max(0.0, demand[k] * L - stock.get(k, 0)) for k in ids)  # noqa: E731
    hi = 1.0
    while f(hi) < qty:
        hi *= 2
    lo = 0.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if f(mid) < qty:
            lo = mid
        else:
            hi = mid
    ideal = {k: max(0.0, demand[k] * hi - stock.get(k, 0)) for k in ids}
    s = sum(ideal.values())
    if s > 0:
        ideal = {k: v * qty / s for k, v in ideal.items()}
    return hi, ideal


def round_boxes(ideal, qty, step, order, dump=None):
    """Штуки по кластерам кратно step (наибольшие остатки); неполная коробка — в dump.
    order — порядок кластеров для равных остатков."""
    step = max(1, int(step or 1))
    qty = int(qty)
    n = qty // step
    rest = qty - n * step
    units = {k: v / step for k, v in ideal.items()}
    base = {k: int(math.floor(v + 1e-9)) for k, v in units.items()}
    left = n - sum(base.values())
    rank = sorted(units, key=lambda k: (-(units[k] - base[k]), -units[k], order.index(k) if k in order else 999))
    for k in rank[:max(0, left)]:
        base[k] += 1
    out = {k: v * step for k, v in base.items() if v > 0}
    if rest:
        tgt = dump if dump in ideal or dump in out else None
        if tgt is None:
            tgt = max(ideal, key=lambda k: ideal[k]) if ideal else dump
        out[tgt] = out.get(tgt, 0) + rest
    return out


def assign_boxes(ideal, boxes, order):
    """Целые коробки закупки (список размеров) по кластерам: каждая — туда, где сейчас больше всего
    не хватает до идеала. Возвращает ({id: шт}, {id: [[коробок, шт], …]})."""
    ideal = {k: v for k, v in ideal.items() if v > 0} or ideal
    got = {k: 0 for k in ideal}
    lay = {}
    pos = {k: i for i, k in enumerate(order)}
    for q in sorted(boxes, reverse=True):
        k = max(ideal, key=lambda c: (ideal[c] - got[c], -pos.get(c, 0)))
        got[k] += q
        lay.setdefault(k, []).append(q)
    out = {k: v for k, v in got.items() if v}
    lays = {}
    for k, qs in lay.items():
        cnt = {}
        for q in qs:
            cnt[q] = cnt.get(q, 0) + 1
        lays[k] = [[n, q] for q, n in sorted(cnt.items(), reverse=True)]
    return out, lays


def allocate(prod, sup, at_arrival, rules, clusters, skip=()):
    """«Долив до уровня» и округление: штуки товара по кластерам отгрузки.
    sup — спрос {cluster_id: шт/день}, at_arrival — запас к приезду. Возвращает (L, send, layouts)."""
    qty = int(prod.get("qty") or 0)
    step = int(prod.get("box_size") or 1) if prod.get("multiple") else 1
    thr = float(rules["min_units_per_cluster"] or 0)
    if rules["small_cluster"] == "zero":
        thr = max(thr, step)
    dmd = {k: v for k, v in sup.items() if k not in skip}
    L, ideal = fill_level(dmd, at_arrival, qty)
    for _ in range(len(dmd)):
        small = [k for k, v in ideal.items() if 0 < v < thr]
        if not small:
            break
        for k in small:
            dmd.pop(k, None)
        L, ideal = fill_level(dmd, at_arrival, qty)
    if rules["small_cluster"] == "box" and step > 1:
        for k, v in list(ideal.items()):
            if 0 < v < step:
                ideal[k] = step
        s = sum(ideal.values())
        big = [k for k, v in ideal.items() if v > step]
        over = s - qty
        if over > 0 and big:
            bs = sum(ideal[k] - step for k in big)
            for k in big:
                ideal[k] -= over * (ideal[k] - step) / bs
    order = [c["id"] for c in clusters]
    dump = match_cluster(rules["rounding_dump_cluster"], clusters)
    boxes = [int(q) for n, q in (prod.get("boxes") or []) for _ in range(int(n)) if int(q) > 0]
    layouts = {}
    if boxes and sum(boxes) == qty and ideal:
        send, layouts = assign_boxes(ideal, boxes, order)
    else:
        send = round_boxes(ideal, qty, step, order, dump["id"] if dump else None) if ideal else {}
    return L, send, layouts


def plan_sku(prod, clusters, rules, orders, daily_stock, stock_rows, today, warnings, skip=()):
    """Расчёт одного товара. prod: {sku, qty, box_size, multiple, name}. skip — id кластеров, куда не везём."""
    sku, qty = str(prod["sku"]), int(prod.get("qty") or 0)
    label = prod.get("name") or sku
    dem, canc, src, ndays, no_stock = demand_by_cluster(orders, daily_stock, rules, sku, today)
    if not orders:
        warnings.append(f"{label}: в «Статистике Ozon» нет заказов FBO за {rules['demand_window_days']} дней")
    if no_stock:
        warnings.append(f"{label}: {no_stock} дн. товара не было в наличии — эти дни не учитывались")
    sup = to_supply(dem, src, rules, clusters, warnings)
    sup, uplift = apply_rules(sup, rules, clusters)
    names = {c["id"]: c["name"] for c in clusters}
    stock, ozon = {}, {}
    unk_stock = []
    for name, avail, valid, req, tr, repl, ads in stock_rows:
        cl = match_cluster(name, clusters)
        s = (avail or 0) + (valid or 0 if rules["stock_include_valid"] else 0) + (req or 0) + (tr or 0) + (repl or 0)
        if not cl:
            if s:
                unk_stock.append(f"{name} ({s} шт)")
            continue
        st = stock.setdefault(cl["id"], {"now": 0, "way": 0})
        st["now"] += (avail or 0) + ((valid or 0) if rules["stock_include_valid"] else 0)
        st["way"] += (req or 0) + (tr or 0) + (repl or 0)
        if ads:
            ozon[cl["id"]] = ozon.get(cl["id"], 0) + float(ads)
    if unk_stock:
        warnings.append(f"{label}: остатки в кластерах, которых нет в списке Озона для поставок: {', '.join(unk_stock)}")
    if not stock_rows:
        warnings.append(f"{label}: нет данных об остатках — запас считается нулевым")
    lead = float(rules["lead_time_days"])
    at_arrival = {k: max(0.0, v["now"] + v["way"] - sup.get(k, 0) * lead) for k, v in stock.items()}
    total_dem = sum(sup.values())
    ozon_total = sum(ozon.values())
    if total_dem and ozon_total and abs(total_dem - ozon_total) / max(total_dem, ozon_total) > 0.3:
        warnings.append(f"{label}: спрос по заказам {total_dem:.1f} шт/день, а по данным Озона "
                        f"(среднесуточные за 28 дней) {ozon_total:.1f} — расходятся больше чем на 30%")
    L, send, layouts = allocate(prod, sup, at_arrival, rules, clusters, skip)
    if qty and not send:
        warnings.append(f"{label}: спроса нет ни в одном кластере — распределить {qty} шт не из чего")
    if qty and send and sum(send.values()) != qty:
        warnings.append(f"{label}: распределено {sum(send.values())} шт из {qty}")
    rows = {}
    for k in set(sup) | set(stock) | set(send):
        d = sup.get(k, 0.0)
        st = stock.get(k, {"now": 0, "way": 0})
        after = at_arrival.get(k, 0.0) + send.get(k, 0)
        rows[k] = {"cluster_id": k, "name": names[k], "demand": round(d, 3), "ozon": round(ozon.get(k, 0.0), 3),
                   "now": st["now"], "way": st["way"], "send": send.get(k, 0),
                   "days_after": round(after / d, 1) if d > 0 else None, "skip": k in skip}
    cancel = {to: round(100 * c / t, 1) for to, (c, t) in canc.items() if t >= 5}
    return {"sku": sku, "send": send, "layouts": layouts, "rows": rows, "level_days": round(L, 1), "days_used": ndays,
            "uplift": uplift, "cancel_pct": cancel, "demand_total": round(total_dem, 2),
            "ozon_total": round(ozon_total, 2)}


def plan(profile, products, clusters, rules=None, today=None, path=None, skip=None):
    """Расчёт для формы «Новая поставка». products: [{sku, qty, box_size, multiple, name}],
    clusters: [{id, name}] — кластеры Озона для поставок; skip — id кластеров, убранных из расчёта."""
    rules = check_rules(rules if rules is not None else (profile or {}).get("calc_rules") or {})
    today = today or date.today()
    path = path or db_path(profile)
    shop, _ = pick_shop(path, profile)
    clusters = [{"id": str(c["id"]), "name": c["name"]} for c in clusters if c.get("id")]
    skip = {str(x) for x in (skip or [])}
    if not clusters:
        raise DemandError("Нет списка кластеров Озона — проверьте подключение к Озону")
    since = (today - timedelta(days=int(rules["demand_window_days"]))).isoformat()
    until = (today - timedelta(days=1)).isoformat()
    warnings, out = [], []
    c = connect(path)
    try:
        for p in products:
            if not p.get("sku") or not int(p.get("qty") or 0) or not str(p["sku"]).isdigit():
                continue
            orders, daily, last, stock = load_sku(c, shop, p["sku"], since, until)
            w = []
            res = plan_sku(p, clusters, rules, orders, daily, stock, today, w, skip)
            res["stock_date"] = last
            res["warnings"] = w
            warnings += w
            out.append(res)
    except sqlite3.Error as e:
        raise DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()
    if not out:
        raise DemandError("Укажите товары и сколько штук отправить (шаг 1)")
    return {"shop": shop, "window": [since, until], "rules": rules, "products": out, "skip": sorted(skip),
            "warnings": list(dict.fromkeys(warnings))}
