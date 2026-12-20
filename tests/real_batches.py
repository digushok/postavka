"""Образцы «Новой партии» по выгрузке заказов Озона (посчитано пользователем): заказы штук в день (с отменами)
и медиана цены продавца за день по объёмам. День 0 = дата старта партии. Для тестов правил долей и размера."""
import math
import os
import random
import sqlite3
from datetime import date, datetime, timedelta

from ozon_data_fixture import DEMAND, CLUSTERS

V6 = ["32 ГБ", "64 ГБ", "128 ГБ", "256 ГБ", "512 ГБ", "1 ТБ"]
V7 = V6 + ["2 ТБ"]

MICRO11 = {"key": "11микро", "shop": "Discon", "name": "Карта памяти microSD Discon", "start": date(2026, 11, 17),
           "vars": V6, "rows": [
    ((21, 35, 37, 31, 6, 6), (1399, 1649, 1999, 1999, 2199, 2399)),
    ((25, 70, 92, 44, 27, 23), (1359, 1649, 1959, 1999, 2159, 2349)),
    ((41, 105, 131, 70, 44, 13), (1359, 1629, 1959, 1999, 2159, 2349)),
    ((113, 110, 153, 74, 29, 27), (1319, 1629, 1929, 1999, 2139, 2349)),
    ((65, 137, 153, 66, 29, 24), (1449, 1629, 1929, 1999, 2139, 2349)),
    ((84, 157, 234, 86, 54, 28), (1549, 1629, 1839, 1999, 2139, 2349)),
    ((146, 194, 194, 92, 27, 24), (1549, 1629, 1839, 1999, 2139, 2349)),
    ((131, 92, 219, 187, 34, 57), (1549, 1950, 1829, 1999, 2039, 2089)),
    ((81, 67, 212, 56, 19, 26), (1549, 2300, 1829, 2300, 2039, 2089)),
    ((84, 46, 154, 36, 25, 26), (1549, 2300, 1829, 2300, 2039, 2089)),
    ((84, 11, 136, 34, 31, 36), (1450, 1650, 2100, 2300, 1900, 1900)),
    ((43, 14, 73, 36, 32, 18), (1350, 1650, 2100, 2300, 1900, 1900)),
    ((70, 33, 85, 40, 41, 33), (1000, 777, 777, 777, 1900, 1200)),
    ((110, 22, 29, 30, 45, 43), (1000, 777, 777, 777, 1200, 1200)),
]}

MICRO10 = {"key": "10микро", "shop": "Discon", "name": "Карта памяти microSD Discon", "start": date(2026, 11, 8),
           "vars": V6, "rows": [
    ((2, 3, 5, 16, 5, 3), (1389, 1499, 1999, 1999, 2199, 2399)),
    ((15, 54, 86, 54, 18, 12), (1389, 1499, 1999, 1999, 2199, 2399)),
    ((58, 109, 78, 59, 28, 17), (1389, 1499, 1999, 1999, 2199, 2399)),
    ((83, 247, 154, 89, 62, 44), (1389, 1499, 2157, 2199, 2199, 2399)),      # 11.11
    ((63, 108, 94, 51, 37, 25), (1599, 1799, 2157, 2199, 2199, 2399)),
    ((43, 50, 121, 55, 52, 26), (1599, 1799, 2157, 2199, 2199, 2399)),
    ((51, 23, 150, 64, 43, 40), (1599, 1799, 2157, 2199, 2199, 2399)),
    ((61, 24, 176, 40, 33, 25), (1599, 1799, 2157, 2199, 2199, 2399)),
    ((51, 5, 120, 21, 18, 3), (1599, 1799, 2157, 2199, 2199, 2399)),
]}

SD5 = {"key": "5сд", "shop": "birshop", "name": "Карта памяти SD birshop", "start": date(2026, 11, 22), "vars": V7,
       "rows": [
    ((16, 16, 70, 50, 50, 24, 27), (2099, 2499, 2699, 3099, 3149, 3499, 3999)),
    ((54, 43, 141, 112, 59, 29, 20), (2099, 2199, 2699, 3099, 3149, 3499, 3999)),
    ((63, 109, 166, 141, 95, 45, 25), (2099, 2199, 2699, 3299, 3449, 3499, 3999)),
    ((47, 86, 161, 71, 64, 31, 18), (2099, 2199, 2699, 3599, 3449, 3899, 4099)),
    ((73, 141, 233, 82, 57, 32, 26), (1099, 1299, 1599, 2199, 2299, 2249, 2899)),
]}


SD3 = {"key": "3сд", "shop": "birshop", "name": "Карта памяти SD birshop", "start": date(2026, 11, 2), "vars": V6,
       "rows": [
    ((3, 5, 26, 19, 17, 10), (1249, 1649, 2099, 2299, 2399, 2599)),
    ((29, 80, 150, 52, 47, 37), (1249, 1649, 2295, 2399, 2599, 2699)),
    ((67, 107, 162, 176, 68, 63), (1249, 1849, 2395, 2449, 2549, 2699)),
    ((145, 103, 158, 92, 51, 48), (1129, 1999, 2399, 2499, 2599, 2699)),
    ((172, 99, 124, 88, 48, 36), (1249, 1999, 2399, 2499, 2599, 2699)),
    ((140, 83, 159, 105, 61, 62), (1249, 1999, 2399, 2499, 2599, 2699)),
    ((75, 92, 182, 57, 37, 67), (1449, 1999, 2399, 2499, 2599, 2699)),
    ((49, 27, 119, 10, 16, 36), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((12, 13, 24, 45, 7, 8), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((27, 33, 77, 17, 5, 25), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((17, 13, 22, 11, 8, 6), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((12, 4, 21, 12, 5, 11), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((4, 8, 14, 6, 7, 9), (1449, 1999, 2099, 2499, 2599, 2699)),
    ((7, 7, 15, 7, 5, 4), (1449, 1999, 2099, 2499, 2599, 2699)),
]}

SD4 = {"key": "4сд", "shop": "birshop", "name": "Карта памяти SD birshop", "start": date(2026, 11, 10), "vars": V7,
       "rows": [
    ((36, 19, 27, 22, 24, 20, 11), (1349, 1999, 2399, 2499, 2599, 2899, 3199)),
    ((49, 48, 120, 80, 54, 37, 13), (1549, 1999, 2399, 2499, 2599, 2899, 3199)),
    ((53, 77, 146, 110, 38, 28, 30), (1549, 1999, 2399, 2499, 2599, 2899, 3049)),
    ((89, 171, 111, 143, 53, 36, 34), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((113, 178, 12, 153, 65, 39, 26), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((133, 111, 14, 109, 86, 59, 54), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((27, 15, 11, 31, 19, 47, 32), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((11, 21, 11, 13, 13, 60, 8), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((18, 18, 15, 14, 11, 15, 8), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((26, 35, 17, 39, 26, 19, 12), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((10, 7, 12, 5, 11, 9, 2), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((7, 11, 5, 14, 8, 7, 3), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((8, 16, 6, 5, 2, 6, 0), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
    ((5, 7, 5, 14, 6, 4, 3), (1549, 1999, 2549, 2699, 2749, 2899, 3049)),
]}

SD6 = {"key": "6сд", "shop": "birshop", "name": "Карта памяти SD birshop", "start": date(2026, 12, 3), "vars": V7,
       "rows": [
    ((36, 25, 142, 23, 26, 28, 14), (1899, 2199, 2351, 3399, 3599, 3649, 3899)),
    ((12, 36, 146, 37, 18, 22, 21), (1899, 2199, 2499, 3399, 3599, 3649, 3899)),
    ((44, 54, 136, 65, 49, 27, 33), (1899, 2199, 2599, 3399, 3599, 3649, 3899)),
    ((105, 142, 243, 86, 72, 48, 38), (1799, 2099, 2599, 3399, 3599, 3649, 4099)),
    ((92, 141, 186, 82, 67, 32, 25), (1899, 2099, 2599, 3399, 3599, 3649, 4099)),
    ((70, 177, 140, 98, 52, 31, 19), (1899, 2099, 3199, 3399, 3599, 3649, 4099)),
]}


def build(folder, groups, today=date(2026, 12, 9), events=None, seed=7):
    """ozon.db в формате «Статистики Ozon»: на каждую штуку — заказ, время заказов равномерно по суткам (МСК,
    в базе — UTC). За 2 дня до старта — по заказу по цене создания карточки (6 500–9 500): это не распродажа."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "ozon.db")
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE hist_posting (shop TEXT, posting_number TEXT, scheme TEXT, date_msk TEXT, status TEXT,
                                   cluster_from TEXT, cluster_to TEXT);
        CREATE TABLE hist_posting_item (shop TEXT, scheme TEXT, posting_number TEXT, sku INTEGER, date_msk TEXT,
                                        status TEXT, quantity REAL, price REAL, name TEXT, created_at TEXT);
        CREATE TABLE snap_stock_cluster (shop TEXT, date_msk TEXT, sku INTEGER, cluster_id INTEGER,
            warehouse_id INTEGER, cluster_name TEXT, available INTEGER, valid INTEGER, transit INTEGER,
            requested INTEGER, replenishment INTEGER, ads_cluster REAL);
        CREATE TABLE sku_groups (shop TEXT, sku INTEGER, offer_id TEXT, group_key TEXT, source TEXT, collected_at TEXT);
        CREATE TABLE events (shop TEXT, event_key TEXT, at TEXT, at_msk TEXT, date_msk TEXT, scope TEXT,
            sku INTEGER, group_key TEXT, type TEXT, title TEXT, source TEXT);
    """)
    rnd = random.Random(seed)
    weights = {to: per for to, (per, frm) in DEMAND.items()}
    wsum = sum(weights.values())
    n, sku = 0, 3000000000
    shop = groups[0]["shop"]
    for g in groups:
        for j, v in enumerate(g["vars"]):
            sku += 1
            c.execute("INSERT INTO sku_groups VALUES (?,?,?,?,?,?)", (shop, sku, f"A{sku}", g["key"], "auto", ""))
            days = [(-2, 1, 6500 + 1000 * j), (-1, 1, 6500 + 1000 * j)] + \
                [(k, row[0][j], row[1][j]) for k, row in enumerate(g["rows"])]
            for k, qty, price in days:
                d = g["start"] + timedelta(days=k)
                if d >= today:
                    break
                for m in range(qty):
                    n += 1
                    msk = datetime(d.year, d.month, d.day) + timedelta(minutes=int((m + 0.5) * 1440 / qty))
                    utc = msk - timedelta(hours=3)
                    r = rnd.random() * wsum
                    for to, per in weights.items():
                        r -= per
                        if r <= 0:
                            break
                    c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)",
                              (shop, f"R{n}", "FBO", d.isoformat(), "delivered", DEMAND[to][1], to))
                    c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (shop, "FBO", f"R{n}", sku, d.isoformat(), "delivered", 1, price,
                               f"{g['name']} {v}", utc.strftime("%Y-%m-%dT%H:%M:%SZ")))
    for i, (scope, grp, typ, at, title) in enumerate(events or []):
        c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (shop, f"m:{i}", at, at, at[:10], scope, None, grp, typ, title, "manual"))
    c.commit()
    c.close()
    import json
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": shop, "client_id": "123"}]}, f, ensure_ascii=False)
    return path


CL = [{"id": i, "name": n} for i, n in CLUSTERS]


# ---------------------------------------------------------------- birshop 7сд (Планирование, 5.1.0)
# Восстановлено по выгрузкам заказов пользователя (см. «Проверка Планирования 7сд», 20.12.2026): заказы по дням
# без отмен (опт включён), опт по дням, остатки на 19.12 16:38, цены продавца 128 ГБ и смены 19.12, доля «платит».
# Состав по объёмам по дням пользователь не давал — восстановлен: до 18.12 10:00 — «ранняя» смесь, после — смесь по
# темпам «сколько дней хватит» (32 — 4,5 дн., 128 — 4,3, 256 — 4,9, 512 — 3,7, 1 ТБ — 8,8, 2 ТБ — 4,9; 64 — ~5 с оптом).
SD7_REAL = {
    "key": "7сд", "shop": "birshop", "name": "Карта памяти SD birshop", "start": date(2026, 12, 14),
    "vars": V7,
    "batch": dict(zip(V7, (550, 800, 1400, 1000, 550, 400, 300))),           # 5 000 шт
    "left": dict(zip(V7, (232, 376, 698, 398, 305, 226, 190))),              # остаток на 19.12 16:38 = 2 425
    "until": datetime(2026, 12, 19, 16, 38),                                 # данные загружены по это время (МСК)
    # штук без отмен за день (с оптом), опт за день: {объём: шт}, часы с какого и по какое (дробное — 16:38)
    "days": [
        (date(2026, 12, 14), 103, {}, 13, 24),
        (date(2026, 12, 15), 376, {"128 ГБ": 30}, 0, 24),
        (date(2026, 12, 16), 667, {}, 0, 24),
        (date(2026, 12, 17), 625, {"64 ГБ": 20, "128 ГБ": 20, "256 ГБ": 15}, 0, 24),
        (date(2026, 12, 18), 535, {"64 ГБ": 25, "256 ГБ": 20}, 0, 24),
        (date(2026, 12, 19), 269, {"64 ГБ": 16, "128 ГБ": 15}, 0, 16 + 38 / 60),
    ],
    "bulk_hour": 12,                                   # опт — заказами по 5 шт в 12–13 ч
    "late_from": datetime(2026, 12, 18, 10, 0),        # с этого часа — смесь «по темпам»
    "late_rate": dict(zip(V7, (51.6, 60.0, 162.0, 81.0, 82.0, 25.7, 38.8))),  # шт/сутки без опта
    # заказы по часам суток (МСК): днём ~21–24 в час, вечером ~30–40, ночью ~3–10
    "hours": [8, 5, 4, 3, 3, 4, 6, 10, 15, 18, 21, 22, 22, 22, 22, 22, 23, 26, 32, 36, 38, 38, 30, 18],
    "cancel_pct": 7,                                   # отмен ~5–10% — сверх заказов без отмен
    # цена продавца 128 ГБ: (с какого времени, цена)
    "price128": [(datetime(2026, 12, 14, 0), 3199), (datetime(2026, 12, 15, 0), 3349),
                 (datetime(2026, 12, 15, 14), 3749), (datetime(2026, 12, 16, 0), 3999),
                 (datetime(2026, 12, 17, 0), 4299), (datetime(2026, 12, 17, 14), 4449),
                 (datetime(2026, 12, 18, 0), 4699), (datetime(2026, 12, 18, 14), 4949),
                 (datetime(2026, 12, 19, 0), 4349), (datetime(2026, 12, 19, 12), 4449)],
    "price_k": {"32 ГБ": 0.55, "64 ГБ": 0.75, "128 ГБ": 1.0, "256 ГБ": 1.05,
                "512 ГБ": 4799 / 4949, "1 ТБ": 4899 / 4949, "2 ТБ": 4749 / 4949},
    # смены цен 19.12 (уравнять сроки): объём → [(с какого времени, цена)]
    "price_19": {"512 ГБ": [(datetime(2026, 12, 19, 0), 4799), (datetime(2026, 12, 19, 9), 4399),
                            (datetime(2026, 12, 19, 13), 4499)],
                 "1 ТБ": [(datetime(2026, 12, 19, 0), 4899), (datetime(2026, 12, 19, 11), 4449)],
                 "2 ТБ": [(datetime(2026, 12, 19, 0), 4749), (datetime(2026, 12, 19, 9), 4499),
                          (datetime(2026, 12, 19, 13), 4299)]},
    # доля, которую платит покупатель: (с какого времени, доля)
    "paid": [(datetime(2026, 12, 14, 0), 0.47), (datetime(2026, 12, 16, 11), 0.32), (datetime(2026, 12, 17, 0), 0.35),
             (datetime(2026, 12, 18, 10), 0.375), (datetime(2026, 12, 19, 10), 0.415)],
}


def _at(steps, t):
    v = steps[0][1]
    for since, x in steps:
        if t >= since:
            v = x
    return v


def sd7_price(B, v, t):
    """Цена продавца объёма на момент t и сколько платит покупатель."""
    if t.date() == date(2026, 12, 19) and v in B["price_19"]:
        p = _at(B["price_19"][v], t)
    else:
        p = round(_at(B["price128"], t) * B["price_k"][v])
    return p, round(p * _at(B["paid"], t))


def build_sd7(folder, B=SD7_REAL, stable_prices=False, extra=None):
    """ozon.db «Статистики Ozon» с партией 7сд по SD7_REAL: заказы по часам (каждый — отправление), опт — заказами
    по 5 шт, отмены сверх (каждый ~14-й), снимок остатков 19.12 в 16:40, старт в batch_start, сбор заказов
    в run_methods. stable_prices — цены не менялись (для проверки кривой затухания). extra — [(время, объём, шт)]
    доп. заказы. → (путь, {объём: продано без отмен})."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "ozon.db")
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE hist_posting (shop TEXT, posting_number TEXT, scheme TEXT, date_msk TEXT, status TEXT,
                                   cluster_from TEXT, cluster_to TEXT);
        CREATE TABLE hist_posting_item (shop TEXT, scheme TEXT, posting_number TEXT, sku INTEGER, date_msk TEXT,
                                        status TEXT, quantity REAL, price REAL, name TEXT, created_at TEXT,
                                        customer_price REAL);
        CREATE TABLE snap_stock_cluster (shop TEXT, date_msk TEXT, snapshot_at TEXT, sku INTEGER, cluster_id INTEGER,
            warehouse_id INTEGER, cluster_name TEXT, available INTEGER, valid INTEGER, transit INTEGER,
            requested INTEGER, replenishment INTEGER, ads_cluster REAL, returns_in INTEGER);
        CREATE TABLE sku_groups (shop TEXT, sku INTEGER, offer_id TEXT, group_key TEXT, source TEXT, collected_at TEXT);
        CREATE TABLE batch_start (shop TEXT, group_key TEXT, start_date TEXT);
        CREATE TABLE run_methods (run_id INTEGER, shop TEXT, collector TEXT, status TEXT, started_at TEXT);
    """)
    shop, V = B["shop"], B["vars"]
    sku = {v: 3100000001 + i for i, v in enumerate(V)}
    for v in V:
        c.execute("INSERT INTO sku_groups VALUES (?,?,?,?,?,?)", (shop, sku[v], f"7SD-{v}", B["key"], "auto", ""))
    c.execute("INSERT INTO batch_start VALUES (?,?,?)", (shop, B["key"], B["start"].isoformat()))
    c.execute("INSERT INTO run_methods VALUES (1, ?, 'postings', 'ok', ?)",
              (shop, (B["until"] - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    hw = B["hours"]
    # сколько продано (без опта) по объёмам: партия − остаток − опт
    bulk_v = {v: 0 for v in V}
    for _d, _n, bulk, _a, _b in B["days"]:
        for v, q in bulk.items():
            bulk_v[v] += q
    retail = {v: B["batch"][v] - B["left"][v] - bulk_v[v] for v in V}
    # часы с весами и смесью: поздняя смесь — по темпам, ранняя — остаток
    slots = []
    for d, n, bulk, a, b in B["days"]:
        r_day = n - sum(bulk.values())
        hs = [(h, hw[h] * min(1.0, b - h)) for h in range(int(a), int(math.ceil(b)))]
        tw = sum(w for _, w in hs)
        for h, w in hs:
            slots.append((datetime(d.year, d.month, d.day, h), r_day * w / tw, min(1.0, b - h)))
    lr = B["late_rate"]
    late_tot = sum(q for t, q, _ in slots if t >= B["late_from"])
    late = {v: late_tot * lr[v] / sum(lr.values()) for v in V}
    early_tot = sum(q for t, q, _ in slots if t < B["late_from"])
    early = {v: (retail[v] - late[v]) / early_tot for v in V}
    assert all(x >= 0 for x in early.values()), early
    n = 0
    acc = {v: 0.0 for v in V}
    done = {v: 0 for v in V}
    sold = {v: 0 for v in V}
    rows = []
    for t, q, part in slots:
        for v in V:
            acc[v] += q * (late[v] / late_tot if t >= B["late_from"] else early[v])
            k = int(round(acc[v])) - done[v]
            done[v] += k
            for m in range(k):
                rows.append((t + timedelta(minutes=int((m + 0.5) * 60 * part / k)), v, 1))
    for d, _n, bulk, _a, _b in B["days"]:
        for v, q in bulk.items():
            for m in range(q // 5):
                rows.append((datetime(d.year, d.month, d.day, B["bulk_hour"], 10 + m), v, 5))
    rows.sort()
    rows = [(t, v, q, False) for t, v, q in rows] + [(t, v, q, True) for t, v, q in extra or []]
    cancel_every = round(100 / B["cancel_pct"])
    for t, v, q, ext in rows:
        for canc in ((False, True) if not ext and (n + 1) % (cancel_every - 1) == 0 else (False,)):
            n += 1
            p, paid = sd7_price(B, v, t if not stable_prices else datetime(2026, 12, 19, 12))
            if stable_prices:
                paid = round(p * 0.415)
            st = "cancelled" if canc else "delivered"
            c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)",
                      (shop, f"S7-{n}", "FBO", t.date().isoformat(), st, CLUSTERS[0][1], CLUSTERS[0][1]))
            c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (shop, "FBO", f"S7-{n}", sku[v], t.date().isoformat(), st, q, p, f"{B['name']} {v}",
                       (t - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"), paid))
            if not canc:
                sold[v] += q
    snap = (B["until"] + timedelta(minutes=2) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for v in V:
        c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (shop, B["until"].date().isoformat(), snap, sku[v], int(CLUSTERS[0][0]), 1, CLUSTERS[0][1],
                   B["batch"][v] - sold[v], 0, 0, 0, 0, 0, 0))
    c.commit()
    c.close()
    import json
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": shop, "client_id": "123"}]}, f, ensure_ascii=False)
    return path, sold
