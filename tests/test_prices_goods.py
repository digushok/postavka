"""«Цены» для других товаров (6.9.0): не партии — без даты цены не меняются, с датой считаются к ней."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import pricing as P                    # noqa: E402
import real_batches as RB              # noqa: E402
import storage as ST                   # noqa: E402
from test_pricing import CLOCK, PROF   # noqa: E402

PAD, CAM = 5500000001, 5500000002      # группа из двух цветов и камера без группы
G = "Геймпад X"


class Goods(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base, _ = RB.build_sd7(os.path.join(d.name, "db"))
        for p in (mock.patch.object(ST, "DATA", os.path.join(d.name, "app")),
                  mock.patch.dict(os.environ, {"OZON_DATA_DB": self.base})):
            p.start()
            self.addCleanup(p.stop)
        c = sqlite3.connect(self.base)
        shop = c.execute("SELECT shop FROM sku_groups LIMIT 1").fetchone()[0]
        day = c.execute("SELECT MAX(date_msk) FROM snap_stock_cluster").fetchone()[0]
        at = c.execute("SELECT MAX(snapshot_at) FROM snap_stock_cluster").fetchone()[0]
        for sku, offer, group in ((PAD, "pad b", G), (PAD + 10, "pad w", G), (CAM, "cam", None)):
            if group:
                c.execute("INSERT INTO sku_groups VALUES (?,?,?,?,'auto','')", (shop, sku, offer, group))
            c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,1,1,'Москва',60,0,0,0,0,0,0)", (shop, day, at, sku))
            for k in range(1, 29):                                  # 2 заказа в день по 1999 ₽
                t = CLOCK - timedelta(days=k)
                for h in (9, 17):
                    no = f"{sku}-{k}-{h}"
                    ts = t.replace(hour=h - 3).strftime("%Y-%m-%dT%H:%M:%SZ")
                    d_ = t.strftime("%Y-%m-%d")
                    c.execute("INSERT INTO hist_posting VALUES (?,?,'FBO',?,'delivered','Москва','Москва')", (shop, no, d_))
                    c.execute("INSERT INTO hist_posting_item VALUES (?,'FBO',?,?,?,'delivered',1,1999,'Геймпад X',?,900)",
                              (shop, no, sku, d_, ts))
        c.commit()
        c.close()

    def get(self, key):
        o = P.overview(PROF, key, clock=CLOCK)
        self.assertNotIn("error", o["plan"])
        return o

    def test_listed_after_batches(self):
        o = P.overview(PROF, clock=CLOCK)
        self.assertEqual(o["batches"][0]["line"], "micro")
        self.assertEqual(o["key"], "7сд")
        self.assertEqual({b["key"] for b in o["batches"] if b["line"] == "goods"}, {G, f"sku:{CAM}"})
        self.assertEqual(P.batch_skus(PROF, G, CLOCK), [str(PAD), str(PAD + 10)])

    def test_no_date_no_advice(self):
        for key in (G, f"sku:{CAM}"):
            p = self.get(key)["plan"]
            self.assertTrue(p["goods"] and p["idle"])
            self.assertEqual([i["new"] for i in p["items"]], [i["price"] for i in p["items"]])
            self.assertFalse(p["missed"] or p["options"] or p["variants"])
            self.assertIsNone(p["end_ask"])
            self.assertTrue(all(1 < i["rate"] < 3.5 and not i["late"] for i in p["items"]))     # не FIRST_RATE партии

    def test_date_moves_price(self):
        P.save_set(PROF["id"], G, {"end": (CLOCK + timedelta(days=10)).strftime("%Y-%m-%d %H:%M")}, CLOCK)
        fast = self.get(G)["plan"]                                   # 60 шт за 10 дней при 2 в день — дешевле
        self.assertEqual(fast["leftover"], 0)
        self.assertTrue(all(i["new"] < i["price"] for i in fast["items"]))
        P.save_set(PROF["id"], G, {"end": (CLOCK + timedelta(days=90)).strftime("%Y-%m-%d %H:%M")}, CLOCK)
        slow = self.get(G)["plan"]                                   # растянуть на 90 дней — дороже
        self.assertTrue(all(i["new"] > i["price"] for i in slow["items"]))
        self.assertIsNone(slow["missed"])

    def test_direction(self):
        end = (CLOCK + timedelta(days=10)).strftime("%Y-%m-%d %H:%M")
        P.save_set(PROF["id"], G, {"end": end, "dir": "up"}, CLOCK)
        p = self.get(G)["plan"]
        self.assertEqual([i["new"] for i in p["items"]], [i["price"] for i in p["items"]])
        self.assertIn("только поднимать", p["items"][0]["why"])

    def test_kinds_and_sensitivity(self):
        for name, kind in (("Геймпад X", "gamepad"), ("Видеорегистратор с камерой", "registrator"), ("Камера V380", "camera"),
                           ("Карта памяти 64 ГБ", "card"), ("Кабель", None)):
            self.assertEqual(P.goods_kind({}, {"1": name}, ["1"]), kind)
        self.assertEqual(P.goods_kind({"1": "Камера видеонаблюдения"}, {"1": "x"}, ["1"]), "camera")
        rules = DM.merged_rules(None)
        self.assertEqual(P.goods_eps("gamepad", rules), (2.5, 2.5))      # перетока между вариантами нет: b = eps
        self.assertEqual(P.goods_eps("camera", rules), (1.8, 1.8))
        self.assertEqual(P.goods_eps("card", rules), (1.5, 3.5))

    def sql(self, q, *args):
        c = sqlite3.connect(self.base)
        c.execute(q, args)
        c.commit()
        c.close()

    def test_one_quiet_day_and_empty_stock(self):
        """Один пустой день темп не переворачивает; день без остатка в темп не идёт."""
        day = (CLOCK - timedelta(days=1)).strftime("%Y-%m-%d")
        base = self.get(f"sku:{CAM}")["plan"]["items"][0]["rate"]
        self.sql("DELETE FROM hist_posting_item WHERE sku = ? AND date_msk = ?", CAM, day)
        quiet = self.get(f"sku:{CAM}")["plan"]["items"][0]["rate"]
        self.assertGreater(quiet, base * .65)
        self.sql("INSERT INTO snap_stock_cluster SELECT shop, ?, snapshot_at, sku, cluster_id, warehouse_id, cluster_name, "
                 "0, 0, 0, 0, 0, 0, 0 FROM snap_stock_cluster WHERE sku = ?", day, CAM)
        self.assertGreater(self.get(f"sku:{CAM}")["plan"]["items"][0]["rate"], quiet)

    def test_waits_two_days_after_change(self):
        P.save_set(PROF["id"], G, {"end": (CLOCK + timedelta(days=10)).strftime("%Y-%m-%d %H:%M")}, CLOCK - timedelta(hours=40))
        P.save_applied(PROF["id"], G, [{"sku": str(PAD), "from": 1999, "to": 1699, "status": "ok"}],
                       CLOCK - timedelta(hours=20))
        hold = self.get(G)["plan"]["hold"]
        self.assertEqual((hold["need_h"], hold["need_n"]), (28, 0))

    def test_single_item_apply(self):
        P.save_set(PROF["id"], f"sku:{CAM}", {"end": (CLOCK + timedelta(days=10)).strftime("%Y-%m-%d %H:%M")}, CLOCK)
        plan = self.get(f"sku:{CAM}")["plan"]
        plan["old"] = False
        i = plan["items"][0]
        with mock.patch.object(P, "overview", lambda *a: {"plan": plan}):
            want = P.apply_check(PROF, f"sku:{CAM}", [{"id": i["id"], "from": i["price"], "to": i["new"]}])
        self.assertEqual(want[0]["sku"], str(CAM))


if __name__ == "__main__":
    unittest.main()
