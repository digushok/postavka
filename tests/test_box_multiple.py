"""«Кратно» числом: коробка до 20, количество кратно 5 — грузоместа по 5, 10, 15 или 20 (6.12.0)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
import demand as DM  # noqa: E402
import planner as P  # noqa: E402

CL = [{"id": str(i), "name": f"Кластер {i}"} for i in range(1, 6)]
FEN = {"sku": "1", "qty": 130, "box_size": 20, "multiple": 5}


class BoxMultiple(unittest.TestCase):
    def test_unit(self):
        self.assertEqual(P.unit_of(FEN), 5)
        self.assertEqual(P.unit_of(dict(FEN, multiple=True)), 20)
        self.assertEqual(P.unit_of(dict(FEN, multiple=False)), 1)
        self.assertEqual(P.unit_of({"multiple": True}), 1)

    def test_shares(self):
        cities = [{"cluster_id": c["id"], "share": s} for c, s in zip(CL, (37, 23, 19, 12, 9))]
        m, _ = P.distribute([FEN], cities)
        self.assertEqual(sum(x["1"] for x in m.values()), 130)
        self.assertTrue(all(x["1"] % 5 == 0 for x in m.values()), m)
        boxes = P.build_boxes(m, [FEN], [c["id"] for c in CL])
        self.assertTrue({b["qty"] for bs in boxes.values() for b in bs} <= {5, 10, 15, 20})

    def test_by_demand(self):
        _, send, _ = DM.allocate(FEN, {"1": 1.6, "2": 1.0, "3": 0.7, "4": 0.5, "5": 0.3}, {"1": 8, "2": 1},
                                 DM.check_rules({}), CL)
        self.assertEqual(sum(send.values()), 130)
        self.assertTrue(all(q % 5 == 0 for q in send.values()), send)

    def test_buy_step(self):
        rules = dict(DM.check_rules({}), purchase_step=10)
        self.assertEqual(DM.buy_step(FEN, rules), 10)
        self.assertEqual(DM.buy_step(dict(FEN, buy_step=4), rules), 20)
        self.assertEqual(DM.buy_step(dict(FEN, multiple=True), rules), 20)

    def test_form_keeps_number(self):
        got = app._plan_products({"products": [FEN, dict(FEN, sku="2", multiple=True), dict(FEN, sku="3", multiple=None)]})
        self.assertEqual([x["multiple"] for x in got], [5, True, False])


if __name__ == "__main__":
    unittest.main()
