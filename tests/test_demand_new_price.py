"""Новый товар с недавней сменой цены (фен чёрный, birshop, 28.12.2026): цена-заглушка до старта, мало дней с новой
ценой, заказы за 1 ₽ (6.11.3)."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
import demand as DM  # noqa: E402
import ozon_data_fixture as F  # noqa: E402
import planning as PL  # noqa: E402

MSK = "Москва, МО и Дальние регионы"
CL = [{"id": i, "name": n} for i, n in F.CLUSTERS] + [{"id": "4001", "name": "Беларусь"}]
TODAY = date(2026, 12, 28)
SKU = 1000000064
# (день декабря, заказов, «платит» ₽)
FEN = [(20, 2, 2810), (23, 2, 2516), (24, 4, 1965), (25, 1, 2237), (26, 19, 1888), (27, 13, 2115)]
SELLER = {**{d: 14500 for d in range(11, 19)}, **{d: 5999 for d in range(19, 23)},
          23: 4199, 24: 4199, 25: 4399, 26: 4999, 27: 4999}
ONE = {"min_share": {}, "local_uplift": {}}


def _day(d):
    return f"2026-12-{d:02d}"


def _db(folder, rows=FEN, seller=SELLER, to=MSK):
    path = F.build_rows(folder, [(_day(d), to, MSK, q, p) for d, q, p in rows],
                        [(_day(d), MSK, 500) for d in range(14, 29)], name="Фен стайлер")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE mart_daily_sku (shop TEXT, date_msk TEXT, sku INTEGER, price_eod REAL)")
    c.executemany("INSERT INTO mart_daily_sku VALUES ('M1',?,?,?)", [(_day(d), SKU, p) for d, p in seller.items()])
    c.commit()
    c.close()
    return path


def _plan(path):
    return DM.plan({"client_id": "123"}, [{"sku": str(SKU), "days": 30}], CL, rules=ONE, today=TODAY,
                   path=path)["products"][0]


class NewPrice(unittest.TestCase):
    def test_stub_price_days_are_not_zero_demand(self):
        with tempfile.TemporaryDirectory() as d:
            p = _plan(_db(d))
        self.assertEqual(p["start"], _day(19))
        self.assertTrue(any("14 500" in w for w in p["warnings"]))

    def test_short_history_weighted_by_new_price(self):
        with tempfile.TemporaryDirectory() as d:
            p = _plan(_db(d))
            old = _plan(_db(d, seller={}))
        self.assertTrue(p["price"]["applied"] and p["price"]["short"])
        self.assertEqual((p["price"]["in_band"], p["price"]["off"]), (4, 2))
        self.assertTrue(7 < p["demand_total"] < 8.5, p["demand_total"])
        self.assertLess(old["demand_total"], p["demand_total"])     # без цен продавца дни с заглушкой — нули

    def test_long_old_history_stays_unweighted(self):
        rows = [(d, 5, 2800) for d in range(14, 24)] + [(d, 9, 2000) for d in range(24, 28)]
        with tempfile.TemporaryDirectory() as d:
            p = _plan(_db(d, rows, {}))
        self.assertIs(p["price"]["applied"], False)

    def test_one_rouble_order_is_not_a_price(self):
        with tempfile.TemporaryDirectory() as d:
            c = DM.connect(_db(d, [(20, 1, 1), (20, 1, 2680), (21, 1, 1)], {}))
            try:
                self.assertEqual(DM.load_prices(c, "M1", SKU, _day(1), _day(27)), {_day(20): 2680})
            finally:
                c.close()

    def test_real_start_keeps_normal_price(self):
        R = DM.merged_rules({})
        self.assertEqual(DM.real_start("2026-12-14", "2026-12-20", {"2026-12-14": 6500, "2026-12-20": 5999}, R),
                         ("2026-12-14", None))

    def test_planning_does_not_buy_for_skipped_cluster(self):
        with tempfile.TemporaryDirectory() as d:
            c = DM.connect(_db(d, to="Беларусь"))
            try:
                it = PL.plan_card(c, "M1", SKU, "Фен стайлер", {}, CL, DM.merged_rules(ONE), TODAY, _day(28), False, [])
            finally:
                c.close()
        self.assertGreater(it["rate"], 0)
        self.assertEqual(it["suggest"]["qty"], 0)


if __name__ == "__main__":
    unittest.main()
