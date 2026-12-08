"""Маленькая база в формате «Статистики Ozon» (ozon_data) для тестов и демо расчёта по спросу."""
import json
import os
import random
import sqlite3
from datetime import date, timedelta

CLUSTERS = [("4039", "Москва, МО и Дальние регионы"), ("4040", "Екатеринбург"), ("4002", "Санкт-Петербург и СЗО"),
            ("4007", "Ростов"), ("4042", "Казань"), ("4053", "Самара"), ("4060", "Калининград"),
            ("4026", "Краснодар"), ("4073", "Уфа")]

# кластер доставки → (заказов в день, откуда возят)
DEMAND = {"Москва, МО и Дальние регионы": (10, "Москва, МО и Дальние регионы"),
          "Екатеринбург": (4, "Екатеринбург"), "Новосибирск": (2, "Екатеринбург"),
          "Санкт-Петербург и СЗО": (4, "Санкт-Петербург и СЗО"), "Ростов": (3, "Ростов"),
          "Казань": (2, "Казань"), "Самара": (1, "Москва, МО и Дальние регионы"),
          "Калининград": (0, "Москва, МО и Дальние регионы"), "Беларусь": (0.5, "Москва, МО и Дальние регионы")}


def build(folder, sku=1000000064, shop="M1", client_id="123", today=None, days=60, seed=1, stock=None, gap=None):
    """Создаёт folder/ozon.db и folder/shops.json. gap=(с, по) — дни без наличия (заказов нет, остаток 0)."""
    today = today or date.today()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "ozon.db")
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE hist_posting (shop TEXT, posting_number TEXT, scheme TEXT, date_msk TEXT, status TEXT,
                                   cluster_from TEXT, cluster_to TEXT);
        CREATE TABLE hist_posting_item (shop TEXT, scheme TEXT, posting_number TEXT, sku INTEGER, date_msk TEXT,
                                        status TEXT, quantity REAL);
        CREATE TABLE snap_stock_cluster (shop TEXT, date_msk TEXT, sku INTEGER, cluster_id INTEGER,
            warehouse_id INTEGER, cluster_name TEXT, available INTEGER, valid INTEGER, transit INTEGER,
            requested INTEGER, replenishment INTEGER, ads_cluster REAL);
    """)
    rnd = random.Random(seed)
    n = 0
    stock = stock if stock is not None else {"Москва, МО и Дальние регионы": 100, "Екатеринбург": 10}
    for sku in (sku if isinstance(sku, (list, tuple)) else [sku]):
        n = _fill(c, rnd, n, shop, sku, today, days, stock, gap)
    c.commit()
    c.close()
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": "Тестовый", "client_id": client_id}]}, f, ensure_ascii=False)
    return path


def _fill(c, rnd, n, shop, sku, today, days, stock, gap):
    for i in range(1, days + 1):
        d = (today - timedelta(days=i)).isoformat()
        out = gap and gap[0] <= i <= gap[1]
        for cl_id, name in CLUSTERS:
            c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (shop, d, sku, int(cl_id), 1, name, 0 if out else stock.get(name, 0), 0, 0, 0, 0,
                       DEMAND.get(name, (0,))[0]))
        if out:
            continue
        for to, (per_day, frm) in DEMAND.items():
            k = int(per_day) + (1 if rnd.random() < per_day - int(per_day) else 0)
            for _ in range(k):
                n += 1
                st = "cancelled" if n % 20 == 0 else "delivered"
                c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", (shop, f"P{n}", "FBO", d, st, frm, to))
                c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?)", (shop, "FBO", f"P{n}", sku, d, st, 1))
    return n
