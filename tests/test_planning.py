"""«Планирование»: примеры пользователя (синтетика по реальным цифрам)."""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planning as PL                  # noqa: E402
import real_batches as RB              # noqa: E402

# кластер: (id, спрос шт/день, остаток в последнем снимке)
DJ_CL = {"Москва, МО и Дальние регионы": ("4039", 30, 380), "Екатеринбург": ("4040", 8, 20),
         "Санкт-Петербург и СЗО": ("4002", 8, 130), "Казань": ("4042", 6, 70), "Ростов": ("4007", 5, 25),
         "Краснодар": ("4026", 5, 25), "Тверь": ("4081", 1, 100), "Пермь": ("4082", 1, 100),
         "Оренбург": ("4083", 1, 100)}
CLS = [{"id": i, "name": n} for n, (i, _, _) in DJ_CL.items()]
SKU = 6168461449


def _schema(c):
    c.executescript("""
        CREATE TABLE hist_posting (shop TEXT, posting_number TEXT, scheme TEXT, date_msk TEXT, status TEXT,
                                   cluster_from TEXT, cluster_to TEXT);
        CREATE TABLE hist_posting_item (shop TEXT, scheme TEXT, posting_number TEXT, sku INTEGER, date_msk TEXT,
                                        status TEXT, quantity REAL, price REAL, name TEXT, customer_price REAL);
        CREATE TABLE snap_stock_cluster (shop TEXT, date_msk TEXT, sku INTEGER, cluster_id INTEGER,
            warehouse_id INTEGER, cluster_name TEXT, available INTEGER, valid INTEGER, transit INTEGER,
            requested INTEGER, replenishment INTEGER, ads_cluster REAL, returns_in INTEGER);
    """)


def build_dj(folder, today, snap_until=None, transit=None):
    """ДЖ1 (Discon): 60 дней по спросу DJ_CL, свой товар в каждом кластере; снимки остатков — до snap_until
    (по умолчанию — вчера), в последнем — остаток DJ_CL (950 шт)."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "ozon.db")
    c = sqlite3.connect(path)
    _schema(c)
    snap_until = snap_until or today - timedelta(days=1)
    n = 0
    for i in range(60, 0, -1):
        d = today - timedelta(days=i)
        for cl, (cid, per, last) in DJ_CL.items():
            for _ in range(per):
                n += 1
                c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)",
                          ("Discon", f"P{n}", "FBO", d.isoformat(), "delivered", cl, cl))
                c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                          ("Discon", "FBO", f"P{n}", SKU, d.isoformat(), "delivered", 1, 2500, "Геймпад ДЖ1", 2300))
            if d <= snap_until:
                v = last if d == snap_until else last + 100
                tr = (transit or {}).get(cl, 0) if d == snap_until else 0
                c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          ("Discon", d.isoformat(), SKU, int(cid), 1, cl, v, 0, tr, 0, 0, per, 0))
    c.commit()
    c.close()
    return path


PROF = {"id": "p1", "name": "Discon", "client_id": "123", "ozon_data_shop": "Discon", "calc_rules": {}, "products": {}}


def test_card_dj1_runout_order_by_and_clusters():
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T)
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    it = r["items"][0]
    assert it["kind"] == "card" and it["stock"]["total"] == 950
    assert abs(it["rate"] - 65) < 0.5
    assert abs(it["days_all"] - 14.6) < 0.2                       # весь остаток — для справки
    assert abs(it["days_left"] - 12.7) < 0.2                      # кластеры с 40% спроса без товара
    assert it["runout"] == "2026-12-22" and it["order_by"] == "2026-12-13"
    assert it["status"] == "yellow"
    cl = {x["name"]: x for x in it["clusters"]}
    assert 2 <= cl["Екатеринбург"]["days"] <= 3                   # 20 шт при 8 шт/день
    assert it["first"]["what"] == "Екатеринбург"
    assert cl["Тверь"]["status"] == "frozen" and cl["Пермь"]["status"] == "frozen"
    assert any("Заморожено" in w and "Тверь" in w for w in it["warnings"])
    assert it["suggest"]["qty"] > 0


def test_card_manual_next_in_time_is_green():
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T)
        r = PL.shop_plan(PROF, CLS, today=T, path=path, manual={"s:%d" % SKU: {"date": "2026-12-20", "qty": 1300}})
    it = r["items"][0]
    assert it["gap"] is None and it["status"] == "green"
    assert it["runout_all"] == "2027-01-11"                     # 22.12 + 1300 / 65 = 20 дн.


def test_stale_snapshot_minus_sales_after():
    """Пример 4: снимков нет 2 дня — предупреждение и остаток = последний снимок − продажи после него."""
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T, snap_until=T - timedelta(days=3))     # последний снимок 07.12
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    assert r["stale"] and any("Остатки устарели" in w and "07.12.2026" in w for w in r["warnings"])
    it = r["items"][0]
    # заказы 08.12 и 09.12 (2 × 65) вычтены из 950 — в кластерах, где хватало
    assert 950 - 130 - 10 <= it["stock"]["total"] <= 950 - 110
    assert any("минус" in w for w in it["warnings"])


SD6_STOCK = dict(zip(RB.V7, (158, 195, 317, 448, 155, 140, 69)))


def _add_snaps(path, shop, key, stock, days, returns=0, cl=("4039", "Москва, МО и Дальние регионы")):
    c = sqlite3.connect(path)
    if "returns_in" not in {r[1] for r in c.execute("PRAGMA table_info(snap_stock_cluster)")}:
        c.execute("ALTER TABLE snap_stock_cluster ADD COLUMN returns_in INTEGER")
    skus = [s for (s,) in c.execute("SELECT sku FROM sku_groups WHERE shop = ? AND group_key = ? ORDER BY sku",
                                    (shop, key))]
    vars_ = list(stock)
    for n, day in enumerate(days):
        last = n == len(days) - 1
        for s, v in zip(skus, vars_):
            q = stock[v] if last else stock[v] * 4
            r = round(returns * stock[v] / sum(stock.values())) if last else 0
            c.execute("INSERT INTO snap_stock_cluster (shop, date_msk, sku, cluster_id, warehouse_id, cluster_name, "
                      "available, valid, transit, requested, replenishment, ads_cluster, returns_in) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (shop, day, s, int(cl[0]), 1, cl[1], q, 0, 0, 0, 0, 0, r))
    c.commit()
    c.close()


def test_batch_sd6_runs_out_64_first_gap_to_7sd():
    """Пример 2: birshop 6сд (старт 03.12), остаток на 08.12 ≈ 1 480 шт + ~180 возвращается; 7сд приедет 15.12."""
    T = date(2026, 12, 9)
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.SD3, RB.SD4, RB.SD5, RB.SD6], today=T)
        _add_snaps(path, "birshop", "6сд", SD6_STOCK, [f"2026-12-0{i}" for i in range(3, 9)], returns=180)
        prof = dict(PROF, name="birshop", ozon_data_shop="birshop")
        r = PL.shop_plan(prof, RB.CL, today=T, path=path,
                         manual={"g:6сд": {"date": "2026-12-15", "qty": 5000, "note": "7сд"}})
    items = {it["key"]: it for it in r["items"]}
    assert set(items) == {"g:6сд"}                               # распроданные 3–5сд — не в списке
    it = items["g:6сд"]
    assert it["kind"] == "batch" and it["day"] == 6 and it["start"] == "2026-12-03"
    assert it["stock"]["total"] == round(1482 + 180 * 0.45)
    assert 450 <= it["sales"]["calc"] <= 600                      # ~540 шт/день и падает
    assert it["runout"] in ("2026-12-11", "2026-12-12")
    assert it["first"]["what"] == "64 ГБ" and it["first"]["date"] <= "2026-12-11"
    assert it["status"] == "red" and 2 <= it["gap"] <= 4
    assert any("Растянуть" in h and "64 ГБ" in h for h in it["hints"])
    assert it["lost"]["units"] > 0
    assert it["sold_pct"] > 60 and it["pct_dates"][90]
    assert it["pct_dates"][75] == "2026-12-09" and it["order_by"] == "2026-11-30"   # от 75%, не от конца
    assert set(it["refs"]) <= {"3сд", "4сд", "5сд"}
    todo = PL.todo([r], T)
    assert todo[0]["status"] == "red" and "разрыв" in todo[0]["text"]


def test_batch_two_volumes_below_200_sink():
    """Пример 3: партия Discon — два объёма меньше 200 шт на всех складах → «проседает в поиске»."""
    T = date(2026, 11, 26)
    stock = dict(zip(RB.V6, (150, 120, 600, 500, 400, 300)))
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.MICRO10, RB.MICRO11], today=T)
        _add_snaps(path, "Discon", "11микро", stock, ["2026-11-24", "2026-11-25"])
        r = PL.shop_plan(PROF, RB.CL, today=T, path=path)
    it = {x["key"]: x for x in r["items"]}["g:11микро"]
    sinks = [v["variant"] for v in it["volumes"] if v["sinks"]]
    assert sinks == ["32 ГБ", "64 ГБ"]
    assert any("проседает в поиске" in w and "32 ГБ" in w and "64 ГБ" in w for w in it["warnings"])


# --- заявки на поставку из «Статистики Ozon» 1.9.0: схема — ozondata/db.py (TABLES), столбцы как там ---
MSK = "Москва, МО и Дальние регионы"
SUPPLY_DDL = """
    CREATE TABLE hist_supply_order (shop TEXT, order_id INTEGER, supply_id INTEGER, order_number TEXT,
        created_at TEXT, created_date_msk TEXT, state TEXT, state_updated_at TEXT, supply_state TEXT,
        state_history TEXT, dropoff_warehouse_id INTEGER, dropoff_warehouse_name TEXT, storage_warehouse_id INTEGER,
        storage_warehouse_name TEXT, cluster_id INTEGER, cluster_name TEXT, bundle_id TEXT, timeslot_from TEXT,
        timeslot_to TEXT, timeslot_tz_offset INTEGER, eta_date TEXT, arrival_date TEXT, accepted_at TEXT,
        accepted_date TEXT, accepted_source TEXT, items_count INTEGER, qty_declared INTEGER, qty_accepted INTEGER,
        is_closed INTEGER, first_seen_at TEXT, collected_at TEXT, PRIMARY KEY (shop, order_id, supply_id));
    CREATE TABLE hist_supply_order_item (shop TEXT, order_id INTEGER, supply_id INTEGER, sku INTEGER, offer_id TEXT,
        product_id INTEGER, qty_declared INTEGER, qty_accepted INTEGER, collected_at TEXT,
        PRIMARY KEY (shop, order_id, supply_id, sku));
    CREATE TABLE mart_supply_eta (shop TEXT, sku INTEGER, offer_id TEXT, cluster_id INTEGER, cluster_name TEXT,
        eta_date TEXT, stage TEXT, qty INTEGER, orders INTEGER, order_ids TEXT, computed_at TEXT,
        PRIMARY KEY (shop, sku, cluster_id, eta_date, stage));
    CREATE TABLE supply_lead_time (shop TEXT, cluster_id INTEGER, cluster_name TEXT, orders INTEGER,
        median_days REAL, p25_days REAL, p75_days REAL, min_days REAL, max_days REAL, window_from TEXT,
        window_to TEXT, computed_at TEXT, PRIMARY KEY (shop, cluster_id));
"""
# (order_id, supply_id, номер, создана МСК, статус, кластер, eta, принята МСК, закрыта, шт)
SUPPLIES = [
    (101, 1001, "N1", "2026-12-05", "IN_TRANSIT", "Екатеринбург", "2026-12-14", None, 0, 200),
    (102, 1021, "N2", "2026-12-06", "READY_TO_SUPPLY", "Казань", "2026-12-16", None, 0, 100),
    (102, 1022, "N2", "2026-12-06", "READY_TO_SUPPLY", "Ростов", "2026-12-16", None, 0, 150),
    (90, 901, "A1", "2026-11-01", "COMPLETED", "Екатеринбург", "2026-11-06", "2026-11-07", 1, 300),   # 6 дн.
    (91, 911, "A2", "2026-11-10", "COMPLETED", "Екатеринбург", "2026-11-17", "2026-11-18", 1, 300),   # 8 дн.
    (92, 921, "A3", "2026-11-20", "COMPLETED", "Екатеринбург", "2026-11-28", "2026-11-29", 1, 300),   # 9 дн.
    (93, 931, "A4", "2026-12-01", "CANCELLED", MSK, "2026-12-12", None, 1, 400),
]


def add_supply_orders(path, marts=True):
    c = sqlite3.connect(path)
    c.executescript(SUPPLY_DDL)
    for oid, sid, num, created, st, cl, eta, acc, closed, q in SUPPLIES:
        cid = int(DJ_CL[cl][0])
        c.execute("INSERT INTO hist_supply_order (shop, order_id, supply_id, order_number, created_at, "
                  "created_date_msk, state, supply_state, storage_warehouse_name, cluster_id, cluster_name, "
                  "timeslot_from, eta_date, accepted_at, accepted_date, qty_declared, qty_accepted, is_closed) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("Discon", oid, sid, num, created + "T21:30:00Z", created, st, st, "склад", cid, cl,
                   eta + "T10:00:00", eta, acc and acc + "T22:00:00Z", acc, q, q if acc else None, closed))
        c.execute("INSERT INTO hist_supply_order_item (shop, order_id, supply_id, sku, offer_id, qty_declared, "
                  "qty_accepted) VALUES (?,?,?,?,?,?,?)", ("Discon", oid, sid, SKU, "DJ1", q, q if acc else None))
    if not marts:
        c.executescript("DROP TABLE mart_supply_eta; DROP TABLE supply_lead_time;")
    else:
        for cl, eta, stage, q, oid in (("Екатеринбург", "2026-12-14", "в пути", 200, "101"),
                                       ("Казань", "2026-12-16", "в заявке", 100, "102"),
                                       ("Ростов", "2026-12-16", "в заявке", 150, "102")):
            c.execute("INSERT INTO mart_supply_eta (shop, sku, cluster_id, cluster_name, eta_date, stage, qty, "
                      "orders, order_ids) VALUES (?,?,?,?,?,?,?,?,?)",
                      ("Discon", SKU, int(DJ_CL[cl][0]), cl, eta, stage, q, 1, oid))
        c.execute("INSERT INTO supply_lead_time (shop, cluster_id, cluster_name, orders, median_days) "
                  "VALUES ('Discon', 4040, 'Екатеринбург', 3, 8)")
    c.commit()
    c.close()


def _supply_plan(marts):
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T, transit={"Екатеринбург": 200, "Казань": 100, "Ростов": 150, MSK: 100})
        add_supply_orders(path, marts)
        return PL.shop_plan(PROF, CLS, today=T, path=path,
                            manual={"s:%d" % SKU: {"date": "2026-12-15", "qty": 210, "cluster": "4040"}})


def test_supply_orders_real_schema_eta_lead_and_manual_in_ozon():
    """N1 — одна поставка (Екб 200, 14.12), N2 — две (Казань 100, Ростов 150, 16.12): поставка = (order_id, supply_id).
    Срок: 3 принятые заявки в Екб (6, 8, 9 дн.) → 8 дн. «по заявкам». Витрины и сырые таблицы дают одно и то же."""
    for marts in (True, False):
        r = _supply_plan(marts)
        assert r["supply_orders"]
        it = r["items"][0]
        oz = sorted((x["what"], x["date"], x["qty"]) for x in it["inbound"] if x["src"] == "ozon")
        assert oz == [("Екатеринбург", "2026-12-14", 200), ("Казань", "2026-12-16", 100),
                      ("Ростов", "2026-12-16", 150)], (marts, oz)
        assert {x["number"] for x in it["inbound"] if x["src"] == "ozon"} == {"N1", "N2"}
        unk = [x for x in it["inbound"] if x["date"] is None]                 # в пути по снимку без заявки
        assert [(x["what"], x["qty"]) for x in unk] == [(MSK, 100)]
        cl = {x["name"]: x for x in it["clusters"]}
        assert cl["Екатеринбург"]["lead"] == 8 and cl["Екатеринбург"]["lead_src"] == "по заявкам"
        assert cl[MSK]["lead"] == 7 and cl[MSK]["lead_src"] == "настройка"
        assert it["next"]["in_ozon"]["number"] == "N1"                      # ручная 210 шт 15.12 — это N1
        assert r["lead_all"][0] == 8


def test_no_supply_tables_hint_and_unknown_dates():
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T, transit={MSK: 300})
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    assert r["supply_orders"] is False
    it = r["items"][0]
    assert it["lead"] == {"days": 7.0, "src": "настройка"}
    assert [x for x in it["inbound"] if x["src"] == "snapshot"][0]["date"] is None


# --- исправления после проверки (3.0.0) ---
def test_batch_order_by_from_75_pct_on_day2():
    """Партия на д2: «отправить до» — от даты 75% проданного, раньше, чем от конца партии."""
    T = date(2026, 12, 5)
    sh = dict(zip(RB.V7, (8.2, 10.4, 49.1, 10.2, 7.5, 8.5, 6.0)))
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.SD3, RB.SD4, RB.SD5, RB.SD6], today=T)
        _add_snaps(path, "birshop", "6сд", {v: round(4500 * sh[v] / 100) for v in RB.V7},
                   ["2026-12-03", "2026-12-04"])
        it = PL.shop_plan(dict(PROF, name="birshop", ozon_data_shop="birshop"), RB.CL, today=T, path=path)["items"][0]
    assert it["day"] == 2
    p75 = it["pct_dates"][75]
    assert p75 < it["runout"] and it["order_by"] == PL._add(p75, -9)
    assert 2 <= PL._days_between(it["order_by"], PL._add(it["runout"], -9)) <= 4
    assert "75%" in it["pct_note"]


def test_batch_sold_without_cancelled():
    """Отменённые штуки вернулись в остаток — в «продано» их нет (иначе партия считается дважды)."""
    T = date(2026, 11, 26)
    stock = dict(zip(RB.V6, (150, 120, 600, 500, 400, 300)))
    res = {}
    with tempfile.TemporaryDirectory() as d:
        for cancel in (False, True):
            path = RB.build(d, [RB.MICRO10, RB.MICRO11], today=T)
            _add_snaps(path, "Discon", "11микро", stock, ["2026-11-24", "2026-11-25"])
            c = sqlite3.connect(path)
            skus = [s for (s,) in c.execute("SELECT sku FROM sku_groups WHERE group_key = '11микро'")]
            if cancel:                                   # каждый 10-й заказ партии отменён
                c.execute(f"UPDATE hist_posting_item SET status = 'cancelled' WHERE rowid % 10 = 0 AND sku IN "
                          f"({','.join('?' * len(skus))})", skus)
                c.execute("UPDATE hist_posting SET status = 'cancelled' WHERE posting_number IN (SELECT "
                          "posting_number FROM hist_posting_item WHERE status = 'cancelled')")
                c.commit()
            c.close()
            res[cancel] = {x["key"]: x for x in PL.shop_plan(PROF, RB.CL, today=T, path=path)["items"]}["g:11микро"]
    a, b = res[False], res[True]
    total = a["stock"]["total"]
    assert b["sold"] < a["sold"] * 0.95
    assert b["sold_pct"] == round(b["sold"] / (b["sold"] + total) * 100, 1)
    assert abs(b["sales"]["calc"] - a["sales"]["calc"]) < 1        # скорость — с отменами, как была


def test_sold_pct_example_600_60_460():
    """Партия 1 000 шт: заказано 600, из них 60 отменено (вернулись), остаток 460 → продано 54%."""
    sold, total = 600 - 60, 460
    assert round(sold / (sold + total) * 100, 1) == 54.0


ONE_CL = [{"id": "4039", "name": MSK}]
M1 = {"id": "p2", "name": "M1", "client_id": "123", "ozon_data_shop": "M1", "calc_rules": {}, "products": {}}


def _one_card(d, rows, stock, T, empty_last=0):
    import ozon_data_fixture as F
    orders = [(dt, MSK, MSK, q, p) for dt, q, p in rows]
    snaps = [((T - timedelta(days=i)).isoformat(), MSK, 0 if i <= empty_last else stock) for i in range(1, 40)]
    path = F.build_rows(d, orders, snaps, shop="M1", name="Видеорегистратор")
    return PL.shop_plan(M1, ONE_CL, today=T, path=path)["items"][0]


def test_slow_card_no_date_frozen():
    """Камера 0,2 шт/день, остаток 700 — «больше 180 дн.»: без даты и «отправить до», 🟢 «заморожено»."""
    T = date(2026, 12, 10)
    rows = [((T - timedelta(days=i)).isoformat(), 1, 3000) for i in range(5, 60, 5)]
    with tempfile.TemporaryDirectory() as d:
        it = _one_card(d, rows, 700, T)
    assert it["days_left"] > 180 and it["slow"]
    assert it["runout"] is None and it["order_by"] is None and it["status"] == "green"
    assert "почти не продаётся" in it["why"] and "700" in it["why"]


def test_no_stock_order_now():
    T = date(2026, 12, 10)
    rows = [((T - timedelta(days=i)).isoformat(), 10, 3000) for i in range(1, 40)]
    with tempfile.TemporaryDirectory() as d:
        it = _one_card(d, rows, 500, T, empty_last=2)              # кончился позавчера
    assert it["order_now"] and it["order_by"] == "2026-12-10" and it["status"] == "red"


def test_reg1_price_changed_fact_date():
    """Регистратор1: цена поднята ~1 640 → 1 935 ₽; расчёт 97 шт/д, по факту 3 дн. — 78 → пометка и вторая дата."""
    import test_demand as TD
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        it = _one_card(d, TD.REG1, 3000, T)
    f = it["fact"]
    assert f and round(f["rate"]) == 78 and f["runout"] > it["runout"]
    assert any("После смены цены" in w and "78 шт/д" in w for w in it["warnings"])


def test_line_of_and_batch_no():
    assert PL.line_of("13микро") == "микро" and PL.line_of("1микро128") == "микро"
    assert PL.line_of("6сд") == "сд" and PL.line_of("Карта памяти 20.11.2026") == "карта памяти"
    assert PL.batch_no("13микро") == 13 and PL.batch_no("микро") is None


def test_line_current_batch_tail_and_created_next():
    """Линейка «сд»: видна только текущая 6сд; хвост 5сд — скрыт; созданная 7сд (без продаж, в пути) —
    «следующая создана», её приезд — следующая партия в прогнозе."""
    T = date(2026, 12, 9)
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.SD3, RB.SD4, RB.SD5, RB.SD6], today=T)
        _add_snaps(path, "birshop", "6сд", SD6_STOCK, [f"2026-12-0{i}" for i in range(3, 9)], returns=180)
        _add_snaps(path, "birshop", "5сд", dict(zip(RB.V7, (30,) * 7)), ["2026-12-08"])
        c = sqlite3.connect(path)
        c.executescript(SUPPLY_DDL)
        for i in range(3):
            s = 3900000001 + i
            c.execute("INSERT INTO sku_groups VALUES ('birshop', ?, ?, '7сд', 'auto', '')", (s, f"A{s}"))
            c.execute("INSERT INTO snap_stock_cluster (shop, date_msk, sku, cluster_id, warehouse_id, cluster_name, "
                      "available, valid, transit, requested, replenishment, ads_cluster) VALUES "
                      "('birshop', '2026-12-08', ?, 4039, 1, ?, 0, 0, 1000, 0, 0, 0)", (s, MSK))
            c.execute("INSERT INTO mart_supply_eta (shop, sku, cluster_id, cluster_name, eta_date, stage, qty, "
                      "orders, order_ids) VALUES ('birshop', ?, 4039, ?, '2026-12-14', 'в пути', 1000, 1, '7')",
                      (s, MSK))
        c.commit()
        c.close()
        prof = dict(PROF, name="birshop", ozon_data_shop="birshop")
        r = PL.shop_plan(prof, RB.CL, today=T, path=path)
    items = {it["key"]: it for it in r["items"]}
    assert items["g:5сд"]["tail_of"] == "l:сд" and not PL.visible(items["g:5сд"])
    it = items["g:6сд"]
    assert PL.visible(it) and it["line"] == "сд"
    assert [x["group"] for x in it["tails"]] == ["5сд"]
    assert it["created_next"]["group"] == "7сд" and it["created_next"]["way"] == 3000
    assert it["created_next"]["date"] == "2026-12-14"
    assert it["next"]["src"] == "created" and it["next"]["date"] == "2026-12-14" and it["next"]["qty"] == 3000
    assert it["arrive"] is not None
    assert all(t["key"] != "g:5сд" for t in PL.todo([r], T))


def test_top_n_cards():
    """Топ-N: обычные товары по продажам за plan_top_days; за пределами N — top_rank None, в «Что сделать» нет."""
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T)
        c = sqlite3.connect(path)
        for i in range(1, 40):                      # второй товар: 2 шт/день, без остатка (🔴 «товара нет»)
            dd = (T - timedelta(days=i)).isoformat()
            for k in range(2):
                c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", ("Discon", f"Q{i}-{k}", "FBO", dd,
                                                                            "delivered", MSK, MSK))
                c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                          ("Discon", "FBO", f"Q{i}-{k}", 777, dd, "delivered", 1, 900, "Кабель", 850))
        c.commit()
        c.close()
        prof = dict(PROF, calc_rules={"plan_top_n": 1})
        r = PL.shop_plan(prof, CLS, today=T, path=path)
        r_all = PL.shop_plan(dict(PROF, calc_rules={"plan_top_n": 0}), CLS, today=T, path=path)
    items = {it["key"]: it for it in r["items"]}
    assert items["s:%d" % SKU]["top_rank"] == 1 and items["s:%d" % SKU]["top_units"] == 65 * 30
    assert items["s:777"]["top_rank"] is None and items["s:777"]["status"] == "red"
    assert all(t["key"] != "s:777" for t in PL.todo([r], T))
    assert {it["key"]: it["top_rank"] for it in r_all["items"]}["s:777"] == 2


def test_plan_schedule_slots():
    os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
    import app as A
    from datetime import datetime
    assert A._plan_last_slot(datetime(2026, 12, 11, 6, 59)) == "2026-12-10 19:00"
    assert A._plan_last_slot(datetime(2026, 12, 11, 7, 0)) == "2026-12-11 07:00"
    assert A._plan_last_slot(datetime(2026, 12, 11, 23, 0)) == "2026-12-11 19:00"


def test_plan_job_saves_result_and_progress():
    """Фоновый расчёт: результат в DATA/plan/<id>.json, прогресс до 100%, по расписанию — только устаревшие."""
    import time as _t
    os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
    import app as A
    import storage as ST
    T = date.today()
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T)
        p = ST.new_profile("План")
        p.update(ozon_data_db=path, ozon_data_shop="Discon")
        ST.save_profile(p)
        seen = []
        assert A.start_plan_job([p["id"]], "тест")
        assert not A.start_plan_job([p["id"]], "второй раз")          # уже идёт
        for _ in range(200):
            seen.append(A.PLAN_JOB["done"])
            if not A.PLAN_JOB["running"]:
                break
            _t.sleep(0.05)
        res = A._plan_cached(p["id"])
        assert res and res["why"] == "тест" and res["shops"][0]["items"][0]["kind"] == "card"
        assert A._plan_status()["done"] == 100 and not A.PLAN_JOB["running"]
        assert res["same"] is False and res["sig"]
        assert A.start_plan_job([p["id"]], "ещё раз")                   # ничего не менялось — берётся прошлый
        for _ in range(200):
            if not A.PLAN_JOB["running"]:
                break
            _t.sleep(0.05)
        res2 = A._plan_cached(p["id"])
        assert res2["same"] is True and res2["shops"] == res["shops"]
        p["plan_manual"] = {"s:%d" % SKU: {"date": T.isoformat(), "qty": 10}}  # ручная запись — считать заново
        assert A._plan_sig(p, A._msk_now().date()) != res["sig"]
        ov = A.api_plan_overview({}) if ST.get_profile()["id"] == p["id"] else None
        assert ov is None or ov["plan"]["computed_at"] == res["computed_at"]
        # по расписанию: свежий расчёт не пересчитывается
        started = []
        orig = A.start_plan_job
        A.start_plan_job = lambda pids, why: started.append(pids)
        try:
            res["computed_at"] = "2999-01-01 00:00"
            ST._write(A._plan_file(p["id"]), res)
            A.plan_tick()
            assert all(p["id"] not in x for x in started)
            res["computed_at"] = "2000-01-01 00:00"
            ST._write(A._plan_file(p["id"]), res)
            A.plan_tick()
            assert any(p["id"] in x for x in started)
        finally:
            A.start_plan_job = orig
