"""«Заменить кластер»: рекомендованный кластер по спросу (app.replace_options, 3.12.0)."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
import app as A  # noqa: E402

CL = [{"id": "1", "name": "Москва"}, {"id": "2", "name": "Ростов"}, {"id": "3", "name": "Калининград"},
      {"id": "4", "name": "Казань"}, {"id": "5", "name": "Самара"}]


def batch():
    return {"products": [{"sku": "11", "short": "64", "box_size": 10}],
            "shipments": [{"cluster_id": "1", "name": "Москва", "items": {"11": 50}, "order_id": 7, "status": "done"},
                          {"cluster_id": "2", "name": "Ростов", "items": {"11": 20}, "order_id": 8, "status": "done"},
                          {"cluster_id": "5", "name": "Самара", "items": {"11": 10}, "status": "error"},
                          {"cluster_id": "3", "name": "Калининград", "items": {"11": 20}, "status": "error"}]}


class ReplaceOptions(unittest.TestCase):
    def test_most_missing_wins(self):
        seen = {}

        def plan(products, clusters, skip):
            seen.update(products=products, skip=skip)
            return {"blocked": {}, "products": [{"sku": "11", "send": {"1": 55, "2": 35, "4": 10}}]}

        out = A.replace_options(batch(), "3", CL, plan)
        self.assertEqual(seen["products"][0]["qty"], 100)          # все штуки товара в партии
        self.assertEqual(set(seen["skip"]), {"3", "5"})            # этот и другой непринятый кластер
        self.assertEqual(out[0]["name"], "Ростов")                 # 35 − 20 = 15 > Казань 10 > Москва 5
        self.assertEqual([x["need"] for x in out], [15, 10, 5])
        self.assertTrue(out[0]["in_batch"])

    def test_blocked_and_nothing_missing(self):
        out = A.replace_options(batch(), "3", CL, lambda p, c, s: {
            "blocked": {"4": "не возим"}, "products": [{"sku": "11", "send": {"1": 50, "2": 20, "4": 30}}]})
        self.assertEqual(out, [])


if __name__ == "__main__":
    unittest.main()
