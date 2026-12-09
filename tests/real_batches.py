"""Образцы «Новой партии» по выгрузке заказов Озона (посчитано пользователем): заказы штук в день (с отменами)
и медиана цены продавца за день по объёмам. День 0 = дата старта партии. Для тестов правил долей и размера."""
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
