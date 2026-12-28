"""Кластеры, которым выходит меньше порога: убираются по одному, а не все сразу (фены, 28.12.2026)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import demand as DM  # noqa: E402

CL = [{"id": str(i), "name": f"Кластер {i}"} for i in range(1, 8)]


def allocate(qty, demand, stock, **rules):
    return DM.allocate({"sku": "1", "qty": qty}, demand, stock, dict(DM.check_rules({}), **rules), CL)


class SmallClusters(unittest.TestCase):
    # белый фен: 1 и 2 — остатка на 100 дней, 3–7 пустые; на каждый пустой выходит меньше 5 шт
    DEMAND = {"1": 0.12, "2": 0.14, "3": 0.24, "4": 0.23, "5": 0.24, "6": 0.18, "7": 0.17}
    STOCK = {"1": 14.0, "2": 12.0}

    def test_goes_to_empty_clusters_not_to_full_ones(self):
        _, send, _ = allocate(20, self.DEMAND, self.STOCK)
        self.assertEqual(sum(send.values()), 20)
        self.assertNotIn("1", send)
        self.assertNotIn("2", send)
        self.assertTrue({"3", "5"} <= set(send), send)
        self.assertGreaterEqual(min(send.values()), 5)

    def test_level_is_not_inflated(self):
        level, _, _ = allocate(20, self.DEMAND, self.STOCK)
        self.assertLess(level, 40)

    def test_qty_below_threshold_goes_to_one_cluster(self):
        _, send, _ = allocate(3, self.DEMAND, self.STOCK)
        self.assertEqual(sum(send.values()), 3)
        self.assertEqual(len(send), 1)
        self.assertNotIn(next(iter(send)), ("1", "2"))


if __name__ == "__main__":
    unittest.main()
