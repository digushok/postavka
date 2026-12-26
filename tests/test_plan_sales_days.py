import unittest
from datetime import date

from planning import card_sales_days, fact_rate


class PlanSalesDaysTest(unittest.TestCase):
    def test_sales_days(self):
        today = date(2026, 12, 26)
        rows = [("2026-12-" + str(day), "", "", cancelled, qty)
                for day, cancelled, qty in [(10, False, 100), (23, False, 2), (23, False, 3),
                                            (25, True, 1), (25, False, 4), (26, False, 100)]]
        for cancelled in (True, False):
            rules = dict(demand_window_days=30, count_cancelled=cancelled)
            days = card_sales_days(rows, today, rules)
            self.assertEqual(days, [0] * 11 + [5, 0, 4 + int(cancelled)])
            for n in (3, 7):
                self.assertEqual(sum(days[-n:]) / n, fact_rate(rows, today, n, rules))
        self.assertEqual(card_sales_days([], today, dict(demand_window_days=5)), [0] * 5)
