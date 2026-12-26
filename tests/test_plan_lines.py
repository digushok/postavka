"""«Планирование» 3.7.0: ровно 3 линейки (Микро, Юсб, ПБ) по шаблонам / выбору, товары — все вне линеек (6.8.0)."""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planning as PL                  # noqa: E402
import ozon_data_fixture as F          # noqa: E402

T = date(2026, 12, 11)
CL = [("4039", "Москва, МО и Дальние регионы"), ("4040", "Екатеринбург")]
CLS = [{"id": i, "name": n} for i, n in CL]
V6 = ["32 ГБ", "64 ГБ", "128 ГБ", "256 ГБ", "512 ГБ", "1 ТБ"]


def build(folder, shop, groups, cards=(), accepted=True):
    """groups: [{key, name, vars, offers?, start (дней назад), days (дней продаж), rate (шт/день на вариант),
    stock (шт на вариант в последнем снимке), way}]; cards: [(sku, name, шт/день, остаток)]."""
    path = os.path.join(folder, "ozon.db")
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
        CREATE TABLE batch_start (shop TEXT, group_key TEXT, start_date TEXT);
    """)
    n, sku = 0, 5000000000
    y = (T - timedelta(days=1)).isoformat()

    def sell(s, name, d, q, price=1000):
        nonlocal n
        for cid, cl in CL:
            n += 1
            c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", (shop, f"P{n}", "FBO", d, "delivered", cl, cl))
            c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (shop, "FBO", f"P{n}", s, d, "delivered", q / 2, price, name, d + "T10:00:00Z"))

    def snap(s, d, q, way=0):
        for cid, cl in CL:
            c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (shop, d, s, int(cid), 1, cl, q // 2, 0, way // 2, 0, 0, 0))
    for g in groups:
        st = T - timedelta(days=g["start"])
        c.execute("INSERT INTO batch_start VALUES (?,?,?)", (shop, g["key"], st.isoformat()))
        for i, v in enumerate(g["vars"]):
            sku += 1
            off = (g.get("offers") or [None] * len(g["vars"]))[i] or f"A{sku}"
            c.execute("INSERT INTO sku_groups VALUES (?,?,?,?,?,?)", (shop, sku, off, g["key"], "auto", ""))
            name = g["name"].format(v=v)
            for k in range(g.get("days", 0)):
                d = st + timedelta(days=k)
                if d >= T:
                    break
                sell(sku, name, d.isoformat(), g.get("rate", 20), 1000 + 100 * i)
            if g.get("stock") or g.get("way"):
                snap(sku, y, g.get("stock", 0), g.get("way", 0))
    for s, name, rate, stock in cards:
        for k in range(1, 40):
            sell(s, name, (T - timedelta(days=k)).isoformat(), rate)
        for k in range(1, 40):
            snap(s, (T - timedelta(days=k)).isoformat(), stock)
    c.commit()
    c.close()
    with open(os.path.join(folder, "shops.json"), "w", encoding="utf-8") as f:
        f.write('{"shops": [{"code": "%s", "name": "%s", "client_id": "1"}]}' % (shop, shop))
    if accepted:                                   # всё принято на склад 20 дней назад
        F.accept_all(path, (T - timedelta(days=20)).isoformat())
    return path


MICRO = "Карта памяти microSD Canver {v}"
USB = "Флешка DataTransferer {v}"
PB = "Внешний аккумулятор 20000 мАч {v}"


def discon(d):
    gs = [dict(key=f"{n}микро", name=MICRO, vars=V6, start=s, days=12, rate=30, stock=st)
          for n, s, st in ((9, 60, 0), (10, 40, 20), (11, 25, 30), (12, 9, 400))]
    gs += [dict(key=f"{n}юсб", name=USB, vars=V6, start=s, days=12, rate=20, stock=st)
           for n, s, st in ((8, 70, 0), (9, 50, 10), (10, 20, 15), (11, 6, 300))]
    gs += [dict(key="2026-05-08", name=PB, vars=["черный", "белый"], start=200, days=60, rate=5, stock=40),
           dict(key="пс56", name="Геймпад PS5 {v}", vars=["черный"], start=100, days=90, rate=3, stock=50),
           dict(key="серебро", name="Кольцо серебро {v}", vars=["17"], start=100, days=90, rate=2, stock=30)]
    cards = [(6168461449, "Геймпад ДЖ1", 60, 900)] + [(7000000000 + i, f"Товар {i}", 5 + i, 200) for i in range(19)]
    return build(d, "Discon", gs, cards)


PROF = {"id": "p1", "name": "Discon", "ozon_data_shop": "Discon", "calc_rules": {}, "products": {}}
def test_all_goods_outside_lines_except_cards_and_flash():
    """6.8.0: все товары вне линеек с остатком или продажами; карты памяти и флешки вне линеек не берутся (это
    партии), отмеченные «В планировании» — берутся; повербанк на одной карточке, регистратор с картой и геймпад — берутся."""
    with tempfile.TemporaryDirectory() as d:
        gs = [dict(key="12микро", name=MICRO, vars=V6, start=9, days=9, rate=30, stock=300),
              dict(key="2026-08-08", name=MICRO, vars=V6, start=20, days=19, rate=90, stock=100)]
        cards = [(8000000001, "Карта памяти microSD 64 ГБ", 99, 500), (8000000002, "USB флешка 32 ГБ", 98, 500),
                 (8000000003, "Внешний аккумулятор 10000 мАч", 97, 500),
                 (8000000004, "Видеорегистратор + карта памяти 64 ГБ", 50, 500), (8000000005, "Геймпад USB", 40, 500),
                 (8000000006, "Наушники", 1, 500)]
        path = build(d, "Discon", gs, cards)
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
        got = {it["key"] for it in r["items"] if it["kind"] == "card"}
        assert got == {"s:800000000%d" % n for n in (3, 4, 5, 6)}
        assert r["top"]["kinds"] == 8
        prof = dict(PROF, products={"8000000002": {"in_plan": True}})
        r = PL.shop_plan(prof, CLS, today=T, path=path)
    assert "s:8000000002" in {it["key"] for it in r["items"]}


def test_profit_for_30_days_and_missing_cost():
    with tempfile.TemporaryDirectory() as d:
        path = build(d, "Discon", [], [(8000000005, "Геймпад", 40, 500), (8000000006, "Наушники", 1, 500)])
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE mart_daily_sku (shop TEXT, date_msk TEXT, sku INTEGER, profit REAL, "
                  "cogs_missing_qty REAL)")
        for day, sku, profit, lost in ((1, 8000000005, 1000, 0), (30, 8000000005, 500, 0), (31, 8000000005, 9999, 0),
                                       (1, 8000000006, 700, 3)):
            c.execute("INSERT INTO mart_daily_sku VALUES (?,?,?,?,?)",
                      ("Discon", (T - timedelta(days=day)).isoformat(), sku, profit, lost))
        c.commit()
        c.close()
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    by = {it["key"]: it for it in r["items"]}
    assert by["s:8000000005"]["profit"] == 1500
    assert by["s:8000000006"]["profit"] is None and by["s:8000000006"]["profit_why"] == "no_cost"


def test_retired_top_settings_ignored():
    import demand as DM
    assert "plan_top_count" not in DM.check_rules({"plan_top_count": 3, "plan_top_days": 7, "plan_top_n": 0})


def test_discon_two_lines_nothing_else():
    with tempfile.TemporaryDirectory() as d:
        path = discon(d)
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    assert [x["key"] for x in r["lines"]] == ["micro", "usb"]
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] == "g:12микро" and li["usb"]["current"] == "g:11юсб"
    assert sorted(t["group"] for t in li["micro"]["tails"]) == ["10микро", "11микро"]     # 9микро распродан
    vis = [it["key"] for it in r["items"] if PL.visible(it)]
    assert sorted(k for k in vis if k.startswith("g:")) == ["g:11юсб", "g:12микро"]   # ни дат, ни «пс56»
    batch = [t for t in PL.todo([r], T) if t["key"].startswith("g:")]
    assert len(batch) <= 2 and all(t["title"].startswith(("Микро · ", "Юсб · ")) for t in batch)


def test_in_plan_card_block():
    with tempfile.TemporaryDirectory() as d:
        path = discon(d)
        prof = dict(PROF, products={"6168461449": {"in_plan": True, "short": "ДЖ1"}})
        r = PL.shop_plan(prof, CLS, today=T, path=path)
    card = next(it for it in r["items"] if it["key"] == "s:6168461449")
    assert card["title"] == "ДЖ1" and card["in_plan"]


def test_manual_line_choice_and_guess():
    """Группа-дата с картами — «угадано по товарам», в планирование не попадает, пока не выбрана; выбор — попадает.
    «—» у группы по шаблону убирает её из линейки."""
    with tempfile.TemporaryDirectory() as d:
        gs = [dict(key="12микро", name=MICRO, vars=V6, start=9, days=9, rate=30, stock=300),
              dict(key="2026-08-08", name=MICRO, vars=V6, start=3, days=3, rate=10, stock=100)]
        path = build(d, "Discon", gs)
        st = PL.line_settings(PROF, path)
        row = {g["key"]: g for g in st["groups"]}
        assert row["2026-08-08"]["line"] is None and row["2026-08-08"]["guess"] == "micro"
        assert row["12микро"]["line"] == "micro" and row["12микро"]["src"] == "rule"
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
        assert {it["group"] for it in r["items"]} == {"12микро"}
        prof = dict(PROF, plan_lines={"2026-08-08": "micro", "12микро": ""})
        r = PL.shop_plan(prof, CLS, today=T, path=path)
        assert {it["group"] for it in r["items"]} == {"2026-08-08"}
        assert PL.line_settings(prof, path)["groups"][0]["src"] == "manual"


def _birshop(d, pb_keys):
    gs = [dict(key=f"{n}сд", name="Карта памяти SD EVO {v}", vars=V6, start=s, days=10, rate=40, stock=st)
          for n, s, st in ((3, 40, 0), (4, 30, 0), (5, 19, 0), (6, 8, 600))]
    gs.append(dict(key="1юсб", name=USB, vars=V6, start=10, days=10, rate=15, stock=200))
    k15, k16, k17 = pb_keys
    gs.append(dict(key=k15, name="Внешний аккумулятор 20000 мАч", vars=["b", "w"], offers=["pb 15 b", "pb 15 w"],
                   start=40, days=10, rate=30, stock=0))
    gs.append(dict(key=k16, name="Внешний аккумулятор 20000 мАч", vars=["b", "w"], offers=["pb 16 b", "pb 16 w"],
                   start=20, days=12, rate=25, stock=30))
    gs.append(dict(key=k17, name="Внешний аккумулятор 20000 мАч {v}", vars=["черный", "белый"],
                   offers=["pb 17 b", "pb 17 w"], start=4, days=4, rate=30, stock=500))
    return build(d, "birshop", gs)


def test_birshop_three_lines_pb_colors():
    for keys in (("15пб", "16пб", "17пб"), ("pb 15", "pb 16", "pb 17")):
        with tempfile.TemporaryDirectory() as d:
            path = _birshop(d, keys)
            prof = dict(PROF, name="birshop", ozon_data_shop="birshop")
            r = PL.shop_plan(prof, CLS, today=T, path=path)
        li = {x["key"]: x for x in r["lines"]}
        assert [x["key"] for x in r["lines"]] == ["micro", "usb", "pb"]
        assert li["micro"]["current"] == "g:6сд" and li["usb"]["current"] == "g:1юсб"
        assert li["pb"]["current"] == "g:" + keys[2]
        assert [t["group"] for t in li["pb"]["tails"]] == [keys[1]]
        it = {x["key"]: x for x in r["items"]}["g:" + keys[2]]
        assert sorted(v["variant"] for v in it["volumes"]) == ["белый", "черный"]
        assert it["share_src"] == "прошлых партий ПБ" and set(it["refs"]) <= {keys[0], keys[1]} and it["refs"]
        assert it["suggest"] and it["suggest"]["qty"] > 0                    # размер следующей — по кривой / 0,85
        assert it["line_title"] == "ПБ"
        assert sorted(x["key"] for x in r["items"] if PL.visible(x)) == sorted(["g:6сд", "g:1юсб", "g:" + keys[2]])


def test_pb_without_past_batches_uses_7_days():
    with tempfile.TemporaryDirectory() as d:
        gs = [dict(key="17пб", name="Внешний аккумулятор 20000 мАч {v}", vars=["черный", "белый"],
                   start=9, days=9, rate=30, stock=400)]
        path = build(d, "birshop", gs)
        r = PL.shop_plan(dict(PROF, ozon_data_shop="birshop"), CLS, today=T, path=path)
    it = r["items"][0]
    assert it["share_src"] == "свои за 7 дней" and abs(it["sales"]["calc"] - 60 * 0.93) < 2
    assert any("7 дней" in w for w in it["warnings"])


def test_line_rules_patterns():
    r = PL.line_rules({})
    assert PL.line_by_rule("1микро128", r) == "micro" and PL.line_by_rule("6сд", r) == "micro"
    assert PL.line_by_rule("11юсб", r) == "usb" and PL.line_by_rule("pb 17 b/w", r) == "pb"
    assert PL.line_by_rule("16пб", r) == "pb" and PL.line_by_rule("2повер5000", r) is None
    for k in ("2026-05-08", "пс56", "серебро", "Карта памяти 20.11.2026", "поверлайт03.03"):
        assert PL.line_by_rule(k, r) is None
    assert PL.color_of("Аккумулятор черный") == "черный" and PL.color_of("Аккумулятор", "pb 15 w") == "белый"


def test_tails_without_order_by():
    with tempfile.TemporaryDirectory() as d:
        r = PL.shop_plan(PROF, CLS, today=T, path=discon(d))
    tails = [it for it in r["items"] if it.get("tail_of")]
    assert tails and all(it["order_by"] is None and it["suggest"] is None for it in tails)


def test_line_sold_out_says_which_batch():
    """3.14.1: в линейке нет партии с остатком — карточка называет последнюю партию и почему её нет."""
    gs = [dict(key=f"{n}микро", name=MICRO, vars=V6, start=s, days=s, rate=30, stock=0)
          for n, s in ((11, 25), (12, 9))]
    with tempfile.TemporaryDirectory() as d:
        path = build(d, "Discon", gs)
        r = PL.shop_plan(PROF, CLS, today=T, path=path)
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] is None
    lg = li["micro"]["last_gone"]
    assert lg["group"] == "12микро" and "0 шт" in lg["why"] and lg["last"] == (T - timedelta(days=1)).isoformat()
    assert lg["units"] > 0
