"""Вкладка «Цены» (6.0.0): контрольный пример ТЗ (7сд, 22.12.2026 13:48), ограничения, сдвиг дат, данные из базы."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import newbatch as NB                  # noqa: E402
import pricing as P                    # noqa: E402
import real_batches as RB              # noqa: E402
import storage as ST                   # noqa: E402

NOW, START, END = datetime(2026, 12, 22, 13, 48), datetime(2026, 12, 14, 13), datetime(2026, 12, 25, 8)
V = [d[0] for d in P.DEMO]


def bats(o):
    """Только партии: с 6.9.0 в списке есть и другие товары."""
    return [b for b in o["batches"] if b["line"] != "goods"]


def rows(**over):
    out = []
    for v, stock, price, n, prior in P.DEMO:
        out.append({**dict(id=v, stock=stock, price=price, rate=P.estimate_rate(n, .2082, prior)), **over.get(v, {})})
    return out


def run(end=END, **over):
    return P.plan(rows(**{k.replace("_", " "): x for k, x in over.items()}), NOW, START, end, leftover=200)


def hour(t):
    return t.strftime("%d.%m %H")


# конец, особые объёмы → новые цены, нужный темп, прогноз, час окончания
TABLES = [
    (END, {}, [1699, 2599, 3299, 4249, 2799, 2799, 2449], [47, 65, 121, 66, 51, 37, 39], [49, 64, 123, 67, 44, 28, 38],
     ["25.12 00", "25.12 10", "25.12 06", "25.12 06", "25.12 16", "26.12 00", "25.12 10"]),
    (END + timedelta(days=1), {}, [1899, 2749, 3449, 4299, 3049, 2899, 2749], [35, 48, 88, 48, 37, 27, 29],
     [38, 59, 118, 72, 36, 28, 28],
     ["25.12 20", "25.12 14", "25.12 10", "24.12 21", "26.12 10", "26.12 01", "26.12 09"]),
    (END, {"512_ГБ": {"end": datetime(2026, 12, 28, 8)}, "1_ТБ": {"offset_h": 72}},
     [1749, 2649, 3399, 4299, 3399, 3299, 2549], [47, 65, 121, 66, 24, 18, 39], [49, 65, 121, 70, 24, 17, 36],
     ["25.12 00", "25.12 08", "25.12 07", "24.12 22", "28.12 03", "28.12 11", "25.12 12"])]


class Calc(unittest.TestCase):
    def test_profile_sums_to_one(self):
        assert abs(sum(P.PROFILE) - 1) < 1e-9
        assert abs(P.effective_days(NOW, NOW + timedelta(days=1), datetime(2026, 12, 1)) - 1) < 1e-9

    def test_reference_tables(self):
        """Раздел 12 ТЗ: три таблицы — цены, нужный темп, прогноз и час окончания."""
        for end, over, new, need, fc, fin in TABLES:
            it = run(end, **over)
            assert [i["new"] for i in it] == new
            assert [round(i["need"]) for i in it] == need
            assert [round(i["forecast"]) for i in it] == fc
            assert [hour(i["finish"]) for i in it] == fin

    def test_equal_rates_keep_prices(self):
        r = [dict(id=v, stock=1000, price=2499, rate=0) for v in V]
        t = P.effective_days(NOW, END, START)
        for x in r:
            x["rate"] = 1000 / t
        assert all(i["new"] == 2499 for i in P.plan(r, NOW, START, END))

    def test_unlimited_solution_hits_need(self):
        it = [dict(id=v, rate=10 + 7 * k, need=60 - 5 * k, lo=1e-3, hi=1e3) for k, v in enumerate(V)]
        f = P.forecast(it, P.solve(it))
        assert all(abs(f[i["id"]] - i["need"]) < 1e-4 for i in it)

    def test_later_end_not_cheaper(self):
        sums = [sum(i["new"] for i in run(END + timedelta(days=d))) for d in range(4)]
        assert sums == sorted(sums)

    def test_fixed_min_max_and_day_caps(self):
        it = {i["id"]: i for i in run(**{"512_ГБ": {"fixed": True}, "1_ТБ": {"pmin": 3200}, "256_ГБ": {"pmax": 4000},
                                         "2_ТБ": {"price24": 2549 / .76}})}
        assert it["512 ГБ"]["new"] == 3299
        assert it["1 ТБ"]["new"] >= 3200
        assert it["256 ГБ"]["new"] <= 4000
        assert it["2 ТБ"]["new"] >= 2499                      # за сутки уже −24% — ещё не больше 1%


    def test_unreachable_date_offers_nearest_and_options(self):
        rows_ = [dict(r, end=None) for r in rows()]
        rules = DM.merged_rules(None)
        o = P.compute(rows_, NOW, START, NOW + timedelta(hours=8), rules, 200, 0, True)
        m = o["missed"]
        assert m and m["reach"] and m["reach"] > m["end"] and m["left"] > 200
        fast = o["options"][-1]
        assert [v["key"] for v in o["options"]] == ["keep", "reach", "fast"]
        assert sum(i["new"] for i in o["items"]) > sum(fast["prices"].values())     # не самые низкие
        assert fast["cost"] > 0 and fast["faster_h"] > 0
        far = P.compute(rows_, NOW, START, NOW + timedelta(days=6), rules, 200, 0, True)
        assert far["missed"] is None and far["options"][1]["key"] == "plan"

    def test_day_limit_wait_and_reason(self):
        day = {"1_ТБ": {"price24": 3549, "price": 2799}}
        it = {i["id"]: i for i in run(**day)}
        x = it["1 ТБ"]
        assert x["lo_why"] == "day" and x["new"] >= 2649 and "суточный предел" in P._reason(x)
        it = {i["id"]: i for i in run(**{"1_ТБ": dict(day["1_ТБ"], noday=True)})}
        assert it["1 ТБ"]["lo_why"] == "step" and it["1 ТБ"]["new"] < 2649
        it = {i["id"]: i for i in run(**{"1_ТБ": {"wait": {"h": 1, "n": 12}}})}
        assert it["1 ТБ"]["new"] >= it["1 ТБ"]["price"] and "ждём результата" in P._reason(it["1 ТБ"])

# ---------------------------------------------------------------- из базы «Статистики Ozon»
PROF = {"id": "p1", "name": "birshop", "client_id": "123", "ozon_data_shop": "birshop", "calc_rules": {}, "products": {}}
CLOCK = datetime(2026, 12, 19, 16, 45)


def sku(o, v):
    return next(i for i in o["plan"]["items"] if i["variant"] == v)


class FromBase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base, _ = RB.build_sd7(os.path.join(d.name, "db"))
        for p in (mock.patch.object(ST, "DATA", os.path.join(d.name, "app")),
                  mock.patch.dict(os.environ, {"OZON_DATA_DB": self.base})):
            p.start()
            self.addCleanup(p.stop)

    def test_overview_from_base(self):
        o = P.overview(PROF, clock=CLOCK)
        p = o["plan"]
        assert o["key"] == "7сд" and "error" not in p
        assert [i["variant"] for i in p["items"]] == RB.V7
        assert p["orders_at"] == "2026-12-19 16:38" and p["day"] == 6
        left = sum(RB.SD7_REAL["left"].values())
        assert abs(p["total"]["stock"] - left) <= .03 * left
        # фактический темп последних суток ~500 шт/сутки
        assert 380 <= p["total"]["rate"] <= 620
        assert sku(o, "1 ТБ")["rate"] < sku(o, "128 ГБ")["rate"]
        assert p["check"]                                      # есть с чем сравнить прогноз

    def test_cancelled_bulk_and_one_ruble_not_demand(self):
        before = P.overview(PROF, clock=CLOCK)
        c = sqlite3.connect(self.base)
        s, pr = int(sku(before, "2 ТБ")["id"]), sku(before, "2 ТБ")["price"]
        for k in range(12):
            ts = f"2026-12-19T12:{k:02d}:00Z"
            for no, qty, price, st in ((f"77-{k:04d}-1", 1, pr, "cancelled"), (f"88-{k:04d}-1", 1, 1, "delivered"),
                                       (f"99-{k // 3:04d}-{k}", 1, pr, "delivered")):      # 99-…: по 3 шт в заказе
                c.execute("INSERT INTO hist_posting_item (shop, scheme, posting_number, sku, date_msk, status, quantity, "
                          "price, name, created_at) VALUES ('birshop','FBO',?,?,'2026-12-19',?,?,?,'x',?)",
                          (no, s, st, qty, price, ts))
        c.commit()
        c.close()
        after = P.overview(PROF, clock=CLOCK)
        a, b = sku(before, "2 ТБ"), sku(after, "2 ТБ")
        assert abs(a["rate"] - b["rate"]) < 1
        assert b["opt"] > a["opt"] + 1.5

    def test_same_data_same_result(self):
        assert P.overview(PROF, clock=CLOCK) == P.overview(PROF, clock=CLOCK)

    def test_settings_change_plan(self):
        o = P.overview(PROF, clock=CLOCK)
        s = sku(o, "128 ГБ")["id"]
        P.save_set("p1", "7сд", {"end": "2026-12-27T08:00", "leftover": 0, "g": 60, "min_profit": 100,
                                 "items": {s: {"mode": "fixed"}, sku(o, "1 ТБ")["id"]: {"cost": 5000}}}, CLOCK)
        o2 = P.overview(PROF, clock=CLOCK)
        assert o2["plan"]["end"] == "2026-12-27 08:00" and not o2["plan"]["end_default"]
        x = sku(o2, "128 ГБ")
        assert x["new"] == x["price"] and "закреплена" in x["why"]
        y = sku(o2, "1 ТБ")
        assert y["pmin"] == 8500 and y["new"] >= 8500           # (5000 + 100) / 0,6

    def fees(self, qty, cost, tax=lambda k: .06):
        """Начисления: выручка 1000 ₽ за шт, на счёт — 70%, налог — доля выручки по дням; себестоимость всем одна."""
        o = P.overview(PROF, clock=CLOCK)
        c = sqlite3.connect(self.base)
        c.executescript("DROP TABLE IF EXISTS mart_daily_sku; DROP TABLE IF EXISTS dim_cost;"
                        "CREATE TABLE mart_daily_sku (shop TEXT, sku INTEGER, date_msk TEXT, fin_revenue REAL, fin_qty "
                        "REAL, fin_payout REAL, vat REAL, tax REAL); CREATE TABLE dim_cost (shop TEXT, sku INTEGER, cost REAL);")
        for i in o["plan"]["items"]:
            c.execute("INSERT INTO dim_cost VALUES ('birshop', ?, ?)", (int(i["id"]), cost))
            for k in (1, 2):
                r = 1000.0 * qty
                c.execute("INSERT INTO mart_daily_sku VALUES ('birshop', ?, ?, ?, ?, ?, 0, ?)",
                          (int(i["id"]), f"2026-12-1{6 + k}", r, qty, .7 * r, tax(k) * r))
        c.commit()
        c.close()
        return o["plan"], P.overview(PROF, clock=CLOCK)["plan"]

    def test_fees_from_accruals(self):
        before, p = self.fees(10, 100)
        assert before["g_auto"] is None and before["variants"][0]["profit"] is None
        assert p["g_auto"] == 64 and p["g"] is None and "партии" in p["g_src"]      # 70% − налог 6% с выручки
        assert not p["no_cost"] and all(v["profit"] for v in p["variants"])
        assert [i["new"] for i in p["items"]] == [i["new"] for i in before["items"]]      # предел далеко — совет прежний
        P.save_set("p1", "7сд", {"g": 50}, CLOCK)
        assert P.overview(PROF, clock=CLOCK)["plan"]["g"] == 50

    def test_fees_profit_tax_and_few_sales(self):
        assert self.fees(10, 100, lambda k: .02 * k)[1]["g_auto"] == 70            # налог на прибыль не вычитается
        assert self.fees(1, 100)[1]["g_auto"] is None                              # 14 шт — мало

    def test_cost_by_supply_prices(self):
        """Цены поставок из «Статистики» главнее вписанной там же себестоимости."""
        _b, p = self.fees(10, 100)
        first = int(p["items"][0]["id"])
        c = sqlite3.connect(self.base)
        c.execute("CREATE TABLE dim_cost_lot (shop TEXT, sku INTEGER, cost REAL)")
        c.execute("INSERT INTO dim_cost_lot VALUES ('birshop', ?, 250)", (first,))
        c.commit()
        c.close()
        got = {i["id"]: (i["cost"], i["cost_src"]) for i in P.overview(PROF, clock=CLOCK)["plan"]["items"]}
        assert got.pop(str(first)) == (250, "цены поставок")
        assert set(got.values()) == {(100, "«Статистика Ozon»")}

    def test_under_cost_not_lowered_not_raised(self):
        _b, p = self.fees(10, 50000)
        assert all(i["new"] >= i["price"] for i in p["items"])
        assert all(i["new"] <= i["price"] * 1.12 for i in p["items"])
        assert any("ниже себестоимости" in w for w in p["warnings"])
        x = p["items"][0]
        P.save_set("p1", "7сд", {"items": {x["id"]: {"pmin": 100}}}, CLOCK)         # своя минимальная цена важнее
        assert P.overview(PROF, clock=CLOCK)["plan"]["items"][0]["pmin"] == 100

    def test_stock_one_number_and_preliminary(self):
        o = P.overview(PROF, clock=CLOCK)
        assert o["batches"][0]["stock"] == o["plan"]["total"]["stock"] and not o["plan"]["stale"]
        late = P.overview(PROF, clock=CLOCK + timedelta(hours=5))["plan"]
        assert late["stale"] and any("предварительный" in w for w in late["warnings"])

    def test_action_limit(self):
        o = P.overview(PROF, clock=CLOCK)
        x = sku(o, "64 ГБ")
        c = sqlite3.connect(self.base)
        c.executescript("CREATE TABLE snap_action (shop TEXT, date_msk TEXT, action_id INTEGER, title TEXT);"
                        "CREATE TABLE snap_action_product (shop TEXT, date_msk TEXT, action_id INTEGER, sku INTEGER, "
                        "max_action_price REAL);")
        c.execute("INSERT INTO snap_action VALUES ('birshop','2026-12-19',5,'Эластичный бустинг')")
        c.execute("INSERT INTO snap_action_product VALUES ('birshop','2026-12-19',5,?,?)", (int(x["id"]), x["price"]))
        c.commit()
        c.close()
        P.save_set("p1", "7сд", {"end": "2027-01-10T08:00"}, CLOCK)       # времени много — цены хочется поднять
        y = sku(P.overview(PROF, clock=CLOCK), "64 ГБ")
        assert y["new"] <= x["price"] and "Эластичный бустинг" in y["why"]

    def test_bad_settings_rejected_and_not_saved(self):
        for bad in ({"end": "2026-12-19T18:00"}, {"end": "чепуха"}, {"g": 0}, {"g": 140}, {"leftover": -1},
                    {"items": {"1": {"mode": "own"}}}, {"items": {"1": {"mode": "x"}}},
                    {"items": {"1": {"pmin": 10, "pmax": 5}}}):
            with self.assertRaises(DM.DemandError):
                P.save_set("p1", "7сд", bad, CLOCK)
        assert P.load_set("p1", "7сд") == {}

    def test_stale_data_warns(self):
        p = P.overview(PROF, clock=CLOCK + timedelta(hours=5))["plan"]
        assert any("больше часа назад" in w for w in p["warnings"])
        assert p["orders_at"] == "2026-12-19 16:38"

    def test_price_change_found_once(self):
        t = datetime(2026, 12, 20)
        o = [dict(sku="1", t=t + timedelta(hours=h), price=p) for h, p in
             ((1, 1000), (2, 1000), (3, 950), (4, 1000), (6, 1200), (7, 1200))]       # 950 — одиночный, не изменение
        s = {"1": [(t + timedelta(hours=h), p) for h, p in ((0, 1010), (3, 1010), (6.5, 1210), (9, 1210))]}
        ch = P.price_changes(o, s, ["1"])["1"]
        assert len(ch) == 1 and ch[0][0] == t + timedelta(hours=6)

    def test_ask_fresh(self):
        calls = []
        answers = iter([{"ready": False, "pct": 0}, {"ready": False, "pct": 66}, {"ready": True, "errors": []}])
        with mock.patch.object(P, "_stat", lambda path, body, timeout=15: calls.append((path, body)) or next(answers)):
            assert P.ask_fresh(PROF, pause=0) is None
        assert [c[0] for c in calls] == ["/api/fresh", "/api/fresh/status", "/api/fresh/status"]
        bad = {"ready": True, "errors": [{"what": "stocks_cluster", "error": "429"}]}
        with mock.patch.object(P, "_stat", lambda *a, **k: bad):
            assert "остатки" in P.ask_fresh(PROF, pause=0)

    def test_report_is_not_awaited(self):
        """Отчёт с оплатой покупателя ещё готовится: расчёт идёт, а страница узнаёт, что его надо дождаться."""
        info, sent = {}, []
        st = {"ready": True, "errors": [], "report": {"at": "2026-12-19T03:31:00Z", "running": True, "error": None}}
        with mock.patch.object(P, "_stat", lambda path, body, timeout=15: sent.append(body) or st):
            assert P.ask_fresh(PROF, info=info) is None
            assert P.report_state(PROF)["running"]
        assert sent[0]["report"] == 1
        assert info["report"] == {"at": "2026-12-19 06:31", "running": True, "error": None}
        with mock.patch.object(P, "_stat", lambda *a, **k: {"ready": True}):       # «Статистика» до 2.5.0
            P.ask_fresh(PROF, info=info)
            assert info["report"] is None

    def test_no_connection_is_explained(self):
        with mock.patch.dict(os.environ, {"OZON_STAT_URL": "http://127.0.0.1:9"}):
            assert "нет связи" in P.ask_fresh(PROF)

    def test_demo(self):
        o = P.overview({"id": "d", "demo": True})
        assert [i["new"] for i in o["plan"]["items"]] == [1699, 2599, 3299, 4249, 2799, 2799, 2449]


class Guessed(unittest.TestCase):
    """Группа с именем не по шаблону («Карта памяти 14.12.2026») — партия по категории или названию товаров."""
    setUp = FromBase.setUp

    def base_sql(self, *qs):
        c = sqlite3.connect(self.base)
        for q in qs:
            c.execute(q)
        c.commit()
        c.close()

    def rename(self, name="Карта памяти 14.12.2026"):
        self.base_sql(*[f"UPDATE {t} SET group_key = '{name}'" for t in ("sku_groups", "batch_start")])

    def cat(self, name):
        self.base_sql("CREATE TABLE dim_product (shop TEXT, sku INTEGER, name TEXT, type_id INTEGER)",
                      "CREATE TABLE dim_category (type_id INTEGER, type_name TEXT)",
                      "INSERT INTO dim_product SELECT shop, sku, 'x', 7 FROM sku_groups",
                      f"INSERT INTO dim_category VALUES (7, '{name}')")

    def test_by_category_same_result(self):
        a = P.overview(PROF, clock=CLOCK)["plan"]
        self.rename()
        self.cat("Карта памяти")
        o = P.overview(PROF, clock=CLOCK)
        assert o["batches"][0]["guessed"] and o["batches"][0]["line"] == "micro"
        assert [i["new"] for i in o["plan"]["items"]] == [i["new"] for i in a["items"]]
        assert bats(P.overview(dict(PROF, plan_lines={o["key"]: ""}), clock=CLOCK)) == []

    def test_other_category_is_not_batch(self):
        self.rename("Геймпад 14.12.2026")
        self.cat("Геймпад")
        assert bats(P.overview(PROF, clock=CLOCK)) == []

    def test_by_name_and_mixed(self):
        self.rename()
        self.base_sql("UPDATE hist_posting_item SET name = 'Карта памяти 64 ГБ'")
        assert bats(P.overview(PROF, clock=CLOCK))
        self.base_sql("UPDATE hist_posting_item SET name = 'Кабель' WHERE sku = (SELECT MIN(sku) FROM sku_groups)")
        assert bats(P.overview(PROF, clock=CLOCK)) == []



class JustChanged(unittest.TestCase):
    """Цены только что поменяли: те же цены ещё раз не советуем, пока не увидим продажи."""
    setUp, base_sql = FromBase.setUp, Guessed.base_sql

    def plan(self, clock=CLOCK):
        return P.overview(PROF, clock=clock)["plan"]

    def snap(self, at_utc, prices):
        c = sqlite3.connect(self.base)
        c.execute("CREATE TABLE IF NOT EXISTS snap_price (shop, sku, date_msk, snapshot_at, price, marketing_seller_price)")
        c.executemany("INSERT INTO snap_price VALUES ('birshop',?,?,?,?,?)",
                      [(int(s), at_utc[:10], at_utc, p, p) for s, p in prices.items()])
        c.commit()
        c.close()

    def test_applied_known_without_snapshot(self):
        a = self.plan()
        assert a["hold"] is None and any(i["new"] != i["price"] for i in a["items"])
        P.save_applied(PROF["id"], "7сд", [{"sku": i["id"], "from": i["price"], "to": i["new"], "status": "ok"}
                                           for i in a["items"]], CLOCK)
        b = self.plan()
        assert b["hold"] and not b["options"] and b["missed"] is None
        for x, y in zip(a["items"], b["items"]):
            assert y["price"] == y["new"] == x["new"]               # новая цена — уже нынешняя, менять нечего
            assert abs(y["rate"] - x["model"]) <= .12 * x["model"] + 1      # темп — прогноз по новой цене

    def test_failed_not_remembered(self):
        i = self.plan()["items"][0]
        P.save_applied(PROF["id"], "7сд", [{"sku": i["id"], "from": i["price"], "to": 1, "status": "failed"}], CLOCK)
        assert self.plan()["hold"] is None

    def test_changed_in_cabinet_seen_by_snapshot_of_same_moment(self):
        """Снимок цен того же сбора, что и заказы: изменение не теряется, темп пересчитан на новую цену."""
        a = self.plan()
        old = {i["id"]: i["price"] for i in a["items"]}
        self.snap("2026-12-19T10:00:00Z", old)
        i = max(a["items"], key=lambda x: x["rate"])
        self.snap("2026-12-19T13:38:00Z", {**old, i["id"]: round(i["price"] * .85)})
        b = next(x for x in self.plan()["items"] if x["id"] == i["id"])
        assert b["price"] == b["new"] == round(i["price"] * .85)
        assert b["rate"] > 1.2 * i["rate"]

    def test_released_by_time_and_orders_or_by_hand(self):
        now = datetime(2026, 12, 19, 16, 38)
        ch = lambda h: {"1": [(now - timedelta(hours=h), 100, 90)]}         # noqa: E731
        many = [{"t": now - timedelta(minutes=5), "qty": 50, "bulk": False, "cancelled": False}]
        assert P.hold_of(ch(2), {}, many, now, None)["h"] == 2
        assert P.hold_of(ch(4), {}, [], now, None)["n"] == 0
        assert P.hold_of(ch(4), {}, many, now, None) is None
        assert P.hold_of(ch(2), {}, [], now, "2026-12-19 16:00") is None    # «Посчитать сейчас» после изменения
        assert P.hold_of(ch(2), {}, [], now, "2026-12-19 12:00")            # до изменения — не считается

    def test_button_and_new_date_lift_hold(self):
        a = self.plan()
        done = [{"sku": i["id"], "from": i["price"], "to": i["new"], "status": "ok"} for i in a["items"]]
        P.save_applied(PROF["id"], "7сд", done, CLOCK - timedelta(minutes=20))
        assert self.plan()["hold"]
        P.save_set(PROF["id"], "7сд", {"nowait": True}, CLOCK)
        assert self.plan()["hold"] is None
        P.save_applied(PROF["id"], "7сд", done, CLOCK + timedelta(minutes=1))
        assert self.plan()["hold"]
        P.save_set(PROF["id"], "7сд", {"leftover": 100}, CLOCK + timedelta(minutes=2))
        assert self.plan()["hold"]
        P.save_set(PROF["id"], "7сд", {"end": "2026-12-26T08:00"}, CLOCK + timedelta(minutes=2))
        assert self.plan()["hold"] is None


class EndDate(unittest.TestCase):
    """Дата окончания без своей: одна на всю партию, сама не отодвигается (6.6.0)."""
    setUp = FromBase.setUp

    def test_same_every_day(self):
        s = datetime(2026, 12, 14)
        assert {P.auto_end("p1", "7сд", s, 12) for _ in range(3)} == {datetime(2026, 12, 26, 8)}
        assert P.auto_end("p1", "7сд", s + timedelta(days=1), 12) == datetime(2026, 12, 26, 8)     # старт уточнился — дата та же
        assert P.auto_end("p1", "7сд", s, 10) == datetime(2026, 12, 24, 8)                         # сменили правило
        P.save_set("p1", "7сд", {"leftover": 100}, CLOCK)
        assert P.load_set("p1", "7сд")["end_auto"]["days"] == 10

    def plan(self, days, **st):
        return P.overview(dict(PROF, calc_rules={"price_days": days, **st}), clock=CLOCK)["plan"]

    def test_soon_and_past(self):
        a = self.plan(12)
        assert (a["end"], a["end_ask"], a["end_default"]) == ("2026-12-26 08:00", None, True)
        assert self.plan(6)["end_ask"] == "soon"
        b = self.plan(5)
        assert b["end"] == "2026-12-19 08:00" and b["end_ask"] == "past"
        assert b["calc_end"] > "2026-12-19 22:00" and b["total"]["keep_at"] <= b["calc_end"]

    def test_own_date_passed(self):
        P.save_set(PROF["id"], "7сд", {"end": "2026-12-19T12:00"}, CLOCK - timedelta(days=1))
        p = self.plan(12)
        assert p["end_ask"] == "past" and p["end"] == "2026-12-19 12:00" and not p["end_default"]


class Returns(unittest.TestCase):
    """Приток в остаток по журналу stock_log: заданный приток находится, поставка и перемещение — не приток."""
    setUp, base_sql = FromBase.setUp, Guessed.base_sql

    def log(self, back=60, hours=48, valid=0, came=0, orders=True):
        """Три ответа об остатках за hours часов: остаток = прошлый − заказы + приток + поставка + из «готовится»."""
        now = datetime(2026, 12, 19, 16, 38)
        c = sqlite3.connect(self.base)
        c.execute("CREATE TABLE stock_log (shop, sku, at, available, valid, transit, replenishment)")
        c.execute("CREATE TABLE hist_supply_order (shop, order_id, supply_id, accepted_at)")
        c.execute("CREATE TABLE hist_supply_order_item (shop, order_id, supply_id, sku, qty_accepted, qty_declared)")
        skus = [r[0] for r in c.execute("SELECT DISTINCT sku FROM sku_groups WHERE group_key='7сд'")]
        iso = lambda t: (t - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")       # noqa: E731
        t0 = now - timedelta(hours=hours)
        for n, s in enumerate(skus):
            for k in (0, .5, 1):
                t = t0 + timedelta(hours=hours * k)
                sold = c.execute("SELECT COALESCE(SUM(quantity),0) FROM hist_posting_item WHERE sku=? AND status<>'cancelled' "
                                 "AND created_at>? AND created_at<=?", (s, iso(t0), iso(t))).fetchone()[0]
                add = back * hours / 24 * k / len(skus) + (came + valid) * k / len(skus)
                c.execute("INSERT INTO stock_log VALUES ('birshop',?,?,?,?,0,0)",
                          (s, iso(t), 1000 - sold + add, 500 - valid * k / len(skus)))
            c.execute("INSERT INTO hist_supply_order VALUES ('birshop',?,1,?)", (n, iso(t0 + timedelta(hours=5))))
            c.execute("INSERT INTO hist_supply_order_item VALUES ('birshop',?,1,?,?,?)", (n, s, came / len(skus), came / len(skus)))
        c.commit()
        c.close()

    def plan(self, on=0):
        return P.overview(dict(PROF, calc_rules={"price_returns": on}), clock=CLOCK)["plan"]

    def test_known_inflow(self):
        a = self.plan()
        assert a["back"]["total"] == 0 and "days" not in a["back"]
        self.log(60, valid=40, came=100)
        b = self.plan()
        assert abs(b["back"]["total"] - 60) <= 1 and abs(b["back"]["moved"] - 40) <= 1
        assert [i["new"] for i in b["items"]] == [i["new"] for i in a["items"]]        # выключено — расчёт прежний
        assert b["total"]["keep_at_back"] > b["total"]["keep_at"]
        d = self.plan(1)
        assert abs(sum(i["back"] for i in d["items"]) - 60) <= 1
        assert d["total"]["need"] > b["total"]["need"] + 50
        assert sum(i["new"] for i in d["items"]) <= sum(i["new"] for i in b["items"])

    def test_short_log_and_cap(self):
        self.log(60, hours=20)
        assert "days" not in self.plan(1)["back"]
        self.base_sql("DROP TABLE stock_log", "DROP TABLE hist_supply_order", "DROP TABLE hist_supply_order_item")
        self.log(2000)
        b = self.plan(1)["back"]
        assert b["capped"] and b["total"] <= .5 * b["sold"] / b["days"] + 1

    def test_own_number_and_off(self):
        P.save_set(PROF["id"], "7сд", {"back": 70, "use_back": True}, CLOCK)
        assert abs(sum(i["back"] for i in self.plan()["items"]) - 70) < 1
        P.save_set(PROF["id"], "7сд", {"use_back": False}, CLOCK)
        assert sum(i["back"] for i in self.plan(1)["items"]) == 0

    def test_no_end_when_all_comes_back(self):
        assert P.finish_date(NOW, None, 100, 50, back=60) is None
        assert P.finish_date(NOW, None, 100, 50) < P.finish_date(NOW, None, 100, 50, back=20)


class Tried(unittest.TestCase):
    """Цена, которая уже стояла: факт при ней примешивается к прогнозу, но не больше половины."""
    def test_blend(self):
        a = {i["id"]: i for i in run()}["64 ГБ"]
        t = [{"price": a["new"], "n": 60, "rate": 30.0, "at": "20.12 10:00"}]
        b = {i["id"]: i for i in run(**{"64_ГБ": {"tried": t}})}["64 ГБ"]
        assert b["new"] == a["new"] and b["was"]["n"] == 60
        assert abs(b["forecast"] - (30 + a["forecast"]) / 2) < .01
        far = [dict(t[0], price=a["new"] * 1.05)]
        assert {i["id"]: i for i in run(**{"64_ГБ": {"tried": far}})}["64 ГБ"]["forecast"] == a["forecast"]

    def test_periods(self):
        now, t0 = datetime(2026, 12, 20, 12), datetime(2026, 12, 18, 12)
        ch = [(datetime(2026, 12, 19, 12), 2649, 2449)]
        o = [{"sku": "1", "t": t0 + timedelta(hours=h), "qty": 2, "bulk": False, "cancelled": False} for h in range(24)]
        r = P.tried_prices(o, ch, "1", 2449, t0, now)
        assert [x["price"] for x in r] == [2649] and r[0]["n"] == 48 and abs(r[0]["rate"] - 48) < 1
        assert P.tried_prices(o[:3], ch, "1", 2449, t0, now) == []


class LastPrice(unittest.TestCase):
    """Цены новых карточек («Планирование», «Новая партия») — из последнего снимка каждого товара."""

    def test_latest_snapshot_of_each_sku(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ozon.db")
            c = sqlite3.connect(path)
            c.execute("CREATE TABLE snap_price (shop, sku, snapshot_at, marketing_seller_price, price)")
            c.executemany("INSERT INTO snap_price VALUES (?,?,?,?,?)", [
                ("A", 1, "2026-12-02T00:00:00Z", 900, 1000), ("A", 1, "2026-12-01T00:00:00Z", 700, 1000),
                ("A", 2, "2026-12-01T00:00:00Z", 500, 600), ("A", 2, "2026-12-03T00:00:00Z", None, 650),
                ("B", 1, "2026-12-05T00:00:00Z", 100, 100)])
            c.commit()
            c.close()
            products = [{"sku": "1", "variant": "32 ГБ", "name": "Карта 32 ГБ"}, {"sku": "2", "variant": "64 ГБ", "name": "Карта 64 ГБ"}]
            assert NB.price_check(products, [], {}, path, "A", []) == {"32 ГБ": 900.0, "64 ГБ": 650.0}


if __name__ == "__main__":
    unittest.main()
