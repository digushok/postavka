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
    assert abs(it["days_left"] - 14.6) < 0.2
    assert it["runout"] == "2026-12-24" and it["order_by"] == "2026-12-15"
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
    assert it["runout_all"] == "2027-01-13"                     # 24.12 + 1300 / 65 = 20 дн.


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


# --- заявки на поставку из «Статистики Ozon» (ozon_data ≥ 1.9) ---
MSK = "Москва, МО и Дальние регионы"


def add_supply_orders(path, orders):
    """orders: [(номер, создана, статус, кластер, таймслот, принята, шт)] — заявки ДЖ1."""
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE hist_supply_order (shop TEXT, supply_order_id INTEGER, order_number TEXT, created_at TEXT,
            state TEXT, state_updated_at TEXT, warehouse_id INTEGER, warehouse_name TEXT, cluster_id INTEGER,
            cluster_name TEXT, timeslot_from TEXT, timeslot_to TEXT, accepted_at TEXT);
        CREATE TABLE hist_supply_order_item (shop TEXT, supply_order_id INTEGER, sku INTEGER, offer_id TEXT,
            quantity INTEGER, accepted_qty INTEGER);
    """)
    for n, (num, created, state, cl, slot, acc, q) in enumerate(orders, 1):
        c.execute("INSERT INTO hist_supply_order VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("Discon", n, num, created + "T09:00:00Z", state, None, 1, "склад", int(DJ_CL[cl][0]), cl,
                   slot and slot + "T10:00:00+03:00", None, acc and acc + "T12:00:00Z"))
        c.execute("INSERT INTO hist_supply_order_item VALUES (?,?,?,?,?,?)",
                  ("Discon", n, SKU, "DJ1", q, q if acc else None))
    c.commit()
    c.close()


def test_supply_orders_lead_inbound_and_manual_in_ozon():
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T, transit={MSK: 300})
        add_supply_orders(path, [
            ("2001", "2026-11-01", "COMPLETED", MSK, "2026-11-08", "2026-11-10", 400),     # 9 дн.
            ("2002", "2026-11-10", "COMPLETED", MSK, "2026-11-17", "2026-11-18", 400),     # 8 дн.
            ("2003", "2026-11-20", "COMPLETED", MSK, "2026-11-27", "2026-11-30", 400),     # 10 дн.
            ("2004", "2026-11-25", "CANCELLED", MSK, "2026-12-02", None, 400),
            ("2005", "2026-12-05", "IN_TRANSIT", MSK, "2026-12-14", None, 200),            # едет
        ])
        r = PL.shop_plan(PROF, CLS, today=T, path=path,
                         manual={"s:%d" % SKU: {"date": "2026-12-15", "qty": 210, "cluster": "4039"}})
    assert r["supply_orders"]
    it = r["items"][0]
    cl = {x["name"]: x for x in it["clusters"]}
    assert cl[MSK]["lead"] == 9 and cl[MSK]["lead_src"] == "по заявкам"
    assert cl["Екатеринбург"]["lead"] == 7 and cl["Екатеринбург"]["lead_src"] == "настройка"
    assert it["lead"]["src"] == "по заявкам и настройке" and 7.5 < it["lead"]["days"] < 8.5
    # «отправить до» — по сроку товара (8 дн.): кончится − 8 − 2
    assert it["order_by"] == PL._add(it["runout"], -10)
    inb = it["inbound"]
    assert {"date": "2026-12-14", "qty": 200, "number": "2005"}.items() <= inb[0].items()
    assert any(x["date"] is None and x["qty"] == 100 for x in inb)         # в пути 300, по заявкам 200
    assert it["next"]["in_ozon"]["number"] == "2005" and it["gap"] is None   # ручная — уже заявка в Озоне


def test_no_supply_tables_hint_and_unknown_dates():
    T = date(2026, 12, 10)
    with tempfile.TemporaryDirectory() as d:
        path = build_dj(d, T, transit={MSK: 300})
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    assert r["supply_orders"] is False
    it = r["items"][0]
    assert it["lead"] == {"days": 7.0, "src": "настройка"}
    assert [x for x in it["inbound"] if x["src"] == "snapshot"][0]["date"] is None
