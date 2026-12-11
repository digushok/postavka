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


def build(folder, sku=1000000064, shop="M1", client_id="123", today=None, days=60, seed=1, stock=None, gap=None,
          cluster_gap=None, returns=None, cancel_to=None, snap_days=None):
    """Создаёт folder/ozon.db и folder/shops.json. gap=(с, по) — дни без наличия (заказов нет, остаток 0).
    cluster_gap=(кластер, (с, по)) — в этом кластере остаток 0, заказов оттуда втрое меньше;
    returns={кластер: шт} — «возвращаются от покупателей»; cancel_to — кластер доставки, где отменяют всё;
    snap_days — снимки остатков только за последние столько дней (раньше «Статистика Ozon» их не собирала)."""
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
            requested INTEGER, replenishment INTEGER, ads_cluster REAL, returns_in INTEGER);
    """)
    rnd = random.Random(seed)
    n = 0
    stock = stock if stock is not None else {"Москва, МО и Дальние регионы": 100, "Екатеринбург": 10}
    for sku in (sku if isinstance(sku, (list, tuple)) else [sku]):
        n = _fill(c, rnd, n, shop, sku, today, days, stock, gap, cluster_gap, returns or {}, cancel_to, snap_days)
    c.commit()
    c.close()
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": "Тестовый", "client_id": client_id}]}, f, ensure_ascii=False)
    return path


def _fill(c, rnd, n, shop, sku, today, days, stock, gap, cluster_gap=None, returns=None, cancel_to=None,
          snap_days=None):
    for i in range(1, days + 1):
        d = (today - timedelta(days=i)).isoformat()
        out = gap and gap[0] <= i <= gap[1]
        cg = cluster_gap[0] if cluster_gap and cluster_gap[1][0] <= i <= cluster_gap[1][1] else None
        for cl_id, name in (CLUSTERS if snap_days is None or i <= snap_days else []):
            c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (shop, d, sku, int(cl_id), 1, name, 0 if out or name == cg else stock.get(name, 0), 0, 0, 0, 0,
                       DEMAND.get(name, (0,))[0], (returns or {}).get(name, 0) if i == 1 else 0))
        if out:
            continue
        for to, (per_day, frm) in DEMAND.items():
            if frm == cg:
                per_day /= 3
            k = int(per_day) + (1 if rnd.random() < per_day - int(per_day) else 0)
            for _ in range(k):
                n += 1
                st = "cancelled" if n % 20 == 0 or to == cancel_to else "delivered"
                c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", (shop, f"P{n}", "FBO", d, st, frm, to))
                c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?)", (shop, "FBO", f"P{n}", sku, d, st, 1))
    return n


def build_groups(folder, today, groups, shop="M1", client_id="123", seed=2, with_stock=True, events=None):
    """База с партиями для режима «Новая партия». groups: [{key, start: date, variants: {"64 ГБ": шт/день},
    out: {"64 ГБ": день от старта, когда кончился}, price: 1000}] — до старта 3 дня продаж по полной цене.
    Ещё: stock_from — снимки остатков только с этого дня; leftover — доля продаж объёма после «кончился»;
    sale: {"32 ГБ": (день, цена к первой, множитель продаж)} — распродажа хвоста; early_price: {"64 ГБ": (дней, ×цена)};
    price_from: {"64 ГБ": (день, ×цена)} — цена изменилась с этого дня."""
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
    """)
    rnd = random.Random(seed)
    n, sku = 0, 2000000000
    weights = {to: per for to, (per, frm) in DEMAND.items()}
    wsum = sum(weights.values())
    for g in groups:
        for v, rate in g["variants"].items():
            sku += 1
            c.execute("INSERT INTO sku_groups VALUES (?,?,?,?,?,?)", (shop, sku, f"A{sku}", g["key"], "auto", ""))
            price = g.get("price", 1000) * (1 + 0.3 * list(g["variants"]).index(v))
            out = (g.get("out") or {}).get(v)
            for k in range(-3, g.get("days", 30)):
                d = g["start"] + timedelta(days=k)
                if d >= today:
                    break
                gone = out is not None and k >= out
                thin = (g.get("thin") or {}).get(v)
                for j, (cl_id, name) in enumerate(CLUSTERS):
                    left = 0 if gone else g.get("thin_left", 0) if (thin is not None and k >= thin and j > 0) else 50
                    c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                              (shop, d.isoformat(), sku, int(cl_id), 1, name, left, 0, 0, 0, 0, 0)) \
                        if with_stock and k >= g.get("stock_from", -99) else None
                if gone and not g.get("leftover"):
                    continue
                cur = g.get("curve")
                f = (cur[k] if k < len(cur) else cur[-1]) if cur else (0.5 + 0.25 * k if k < 2 else 1)
                if gone:
                    f *= g["leftover"]          # кончился в большинстве кластеров, остатки ещё продаются
                pf = 0.7                         # цена на старте акции — 70% первой
                sale = (g.get("sale") or {}).get(v)
                if sale and k >= sale[0]:
                    pf, f = sale[1], f * sale[2]
                early = (g.get("early_price") or {}).get(v)
                if early and 0 <= k < early[0]:
                    pf *= early[1]
                later = (g.get("price_from") or {}).get(v)
                if later and k >= later[0]:
                    pf *= later[1]
                q = 1 if k < 0 else int(rate * f + rnd.random())
                for _ in range(q):
                    n += 1
                    r = rnd.random() * wsum
                    for to, per in weights.items():
                        r -= per
                        if r <= 0:
                            break
                    frm = DEMAND[to][1]
                    c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)",
                              (shop, f"N{n}", "FBO", d.isoformat(), "delivered", frm, to))
                    c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (shop, "FBO", f"N{n}", sku, d.isoformat(), "delivered", 1,
                               price if k < 0 else price * pf, f"Флешка Тест {v}", d.isoformat() + "T10:00:00Z"))
    if events is not None:          # журнал событий «Статистики Ozon»: [(scope, sku|None, group|None, type, "ГГГГ-ММ-ДД ЧЧ:ММ", title)]
        c.execute("CREATE TABLE events (shop TEXT, event_key TEXT, at TEXT, at_msk TEXT, date_msk TEXT, scope TEXT, "
                  "sku INTEGER, group_key TEXT, type TEXT, title TEXT, source TEXT)")
        for i, (scope, sk, grp, typ, at, title) in enumerate(events):
            c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (shop, f"m:{i}", at, at, at[:10], scope, sk, grp, typ, title, "manual"))
    c.commit()
    c.close()
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": "Тестовый", "client_id": client_id}]}, f, ensure_ascii=False)
    return path


def build_rows(folder, orders, snaps=(), shop="M1", client_id="123", name="Тест"):
    """База из готовых строк. orders: [(дата, кластер доставки, кластер отгрузки, шт, «платит» ₽ или None)],
    snaps: [(дата, кластер, доступно)]."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "ozon.db")
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE hist_posting (shop TEXT, posting_number TEXT, scheme TEXT, date_msk TEXT, status TEXT,
                                   cluster_from TEXT, cluster_to TEXT);
        CREATE TABLE hist_posting_item (shop TEXT, scheme TEXT, posting_number TEXT, sku INTEGER, date_msk TEXT,
                                        status TEXT, quantity REAL, name TEXT, customer_price REAL);
        CREATE TABLE snap_stock_cluster (shop TEXT, date_msk TEXT, sku INTEGER, cluster_id INTEGER,
            warehouse_id INTEGER, cluster_name TEXT, available INTEGER, valid INTEGER, transit INTEGER,
            requested INTEGER, replenishment INTEGER, ads_cluster REAL, returns_in INTEGER);
    """)
    ids = dict((n, i) for i, n in CLUSTERS)
    for n, (d, to, frm, q, cp) in enumerate(orders):
        c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", (shop, f"P{n}", "FBO", d, "delivered", frm, to))
        c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?)",
                  (shop, "FBO", f"P{n}", 1000000064, d, "delivered", q, name, cp))
    for d, cl, v in snaps:
        c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (shop, d, 1000000064, int(ids.get(cl, 0)), 1, cl, v, 0, 0, 0, 0, 0, 0))
    c.commit()
    c.close()
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        json.dump({"shops": [{"code": shop, "name": "Тестовый", "client_id": client_id}]}, f, ensure_ascii=False)
    return path


SUPPLY_MIN_DDL = """
    CREATE TABLE IF NOT EXISTS hist_supply_order (shop TEXT, order_id INTEGER, supply_id INTEGER, order_number TEXT,
        created_at TEXT, created_date_msk TEXT, state TEXT, state_updated_at TEXT, supply_state TEXT,
        state_history TEXT, dropoff_warehouse_id INTEGER, dropoff_warehouse_name TEXT, storage_warehouse_id INTEGER,
        storage_warehouse_name TEXT, cluster_id INTEGER, cluster_name TEXT, bundle_id TEXT, timeslot_from TEXT,
        timeslot_to TEXT, timeslot_tz_offset INTEGER, eta_date TEXT, arrival_date TEXT, accepted_at TEXT,
        accepted_date TEXT, accepted_source TEXT, items_count INTEGER, qty_declared INTEGER, qty_accepted INTEGER,
        is_closed INTEGER, first_seen_at TEXT, collected_at TEXT, PRIMARY KEY (shop, order_id, supply_id));
    CREATE TABLE IF NOT EXISTS hist_supply_order_item (shop TEXT, order_id INTEGER, supply_id INTEGER, sku INTEGER,
        offer_id TEXT, product_id INTEGER, qty_declared INTEGER, qty_accepted INTEGER, collected_at TEXT,
        PRIMARY KEY (shop, order_id, supply_id, sku));
"""
_ACC_ID = [900000]


def accept(path, shop, sku, day, state="COMPLETED", qty_accepted=100, offer_id=None):
    """Принятая поставка SKU в день day (как «Статистика Ozon» 1.9+: hist_supply_order + состав). Без даты создания
    и таймслота — на срок поставки и «что едет» не влияет."""
    c = sqlite3.connect(path)
    c.executescript(SUPPLY_MIN_DDL)
    _ACC_ID[0] += 1
    oid = _ACC_ID[0]
    c.execute("INSERT INTO hist_supply_order (shop, order_id, supply_id, order_number, state, supply_state, "
              "accepted_at, accepted_date, qty_declared, qty_accepted, is_closed) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
              (shop, oid, oid, f"T{oid}", state, state, day and day + "T09:00:00Z", day, 100, qty_accepted))
    c.execute("INSERT INTO hist_supply_order_item (shop, order_id, supply_id, sku, offer_id, qty_declared, "
              "qty_accepted) VALUES (?,?,?,?,?,?,?)", (shop, oid, oid, int(sku), offer_id, 100, qty_accepted))
    c.commit()
    c.close()


def accept_all(path, day):
    """Всем SKU базы (продажи, снимки, группы) — принятая поставка в день day: «Планирование» берёт только
    принятое за 2 последних месяца."""
    c = sqlite3.connect(path)
    have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    pairs = set()
    for t in ("hist_posting_item", "snap_stock_cluster", "sku_groups"):
        if t in have:
            pairs |= set(c.execute(f"SELECT DISTINCT shop, sku FROM {t}"))
    c.close()
    for shop, sku in sorted(pairs):
        accept(path, shop, sku, day)
