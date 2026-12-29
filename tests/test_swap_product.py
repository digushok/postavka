"""«Заменить или убрать товар» во всей партии (6.13.0): состав, коробки, форма партии. Целиком — tools/scenarios/swap_product.py."""
import unittest

import worker as W


class Swap(unittest.TestCase):
    def test_items(self):
        self.assertEqual(W.swap_items({"1": 48, "2": 20}, "1", "3"), {"3": 48, "2": 20})
        self.assertEqual(W.swap_items({"1": 48, "2": 20}, "1", "2"), {"2": 68})       # новый уже был — складываются
        self.assertEqual(W.swap_items({"1": 48, "2": 20}, "1", None), {"2": 20})
        self.assertEqual(W.swap_items({"1": 48}, "1", None), {})

    def test_boxes(self):
        boxes = [{"key": "a", "sku": "1", "qty": 24}, {"key": "b", "sku": "2", "qty": 10}]
        out = W.swap_boxes(boxes, "1", "3", "w1-")
        self.assertEqual([(b["sku"], b["qty"]) for b in out], [("3", 24), ("2", 10)])
        self.assertNotIn(out[0]["key"], ("a", "b"))
        self.assertEqual(out[1]["key"], "b")                                          # нетронутая — прежнее грузоместо
        self.assertEqual([b["sku"] for b in W.swap_boxes(boxes, "1", None, "w1-")], ["2"])
        self.assertEqual(boxes[0]["sku"], "1")                                        # исходные не меняются

    def test_keep_boxes(self):
        old = [{"key": "a", "sku": "1", "qty": 24}, {"key": "b", "sku": "1", "qty": 24}, {"key": "c", "sku": "2", "qty": 10}]
        new = [{"key": "n1", "sku": "1", "qty": 24}, {"key": "n2", "sku": "1", "qty": 12}, {"key": "n3", "sku": "2", "qty": 10},
               {"key": "n4", "sku": "2", "qty": 10}]
        self.assertEqual([b["key"] for b in W.keep_boxes(old, new)], ["a", "n2", "c", "n4"])

    def test_affects(self):
        s = {"cluster_id": 5, "items": {"2": 10}, "items_orig": {"1": 24, "2": 10}}
        self.assertTrue(W.swap_affects(s, "1"))                                       # Озон не принял — новый может
        self.assertFalse(W.swap_affects(dict(s, order_id=7), "1"))                    # в заявке его нет
        self.assertFalse(W.swap_affects(dict(s, cancelled=True), "2"))
        self.assertFalse(W.swap_affects(s, "2", ["6"]))
        self.assertTrue(W.swap_affects(s, "2", ["5"]))

    def test_source(self):
        src = lambda: {"products": [{"sku": "1", "name": "белый"}, {"sku": "2"}],      # noqa: E731
                       "rows": [{"fixed": {"1": 5, "2": 6}, "layout": {"1": [[1, 5]]}}, {"fixed": None}]}
        r = W.swap_source(src(), "1", "3", {"name": "чёрный"})
        self.assertEqual((r["products"][0]["sku"], r["products"][0]["name"]), ("3", "чёрный"))
        self.assertEqual(r["rows"][0], {"fixed": {"3": 5, "2": 6}, "layout": {"3": [[1, 5]]}})
        self.assertIsNone(W.swap_source(src(), "1", "2", {}))
        r = W.swap_source(src(), "1", None, {})
        self.assertEqual([p["sku"] for p in r["products"]], ["2"])
        self.assertEqual(r["rows"][0], {"fixed": {"2": 6}, "layout": {}})


if __name__ == "__main__":
    unittest.main()
