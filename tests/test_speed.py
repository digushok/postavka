"""Ускорение расчётов и фоновых проверок (6.14.1): результат прежний, лишнего чтения нет."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as A                         # noqa: E402
import demand as DM                     # noqa: E402
import newbatch as NB                   # noqa: E402
import planning as PL                   # noqa: E402
import storage as ST                    # noqa: E402
import worker as W                      # noqa: E402
from tests import ozon_data_fixture as F  # noqa: E402

TODAY = date(2026, 12, 20)
VOLS = {"64 ГБ": 20, "128 ГБ": 30}


def index(path):
    """Индексы как у «Статистики Ozon» (ozondata/db.py)."""
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE UNIQUE INDEX ux_s ON snap_stock_cluster (shop, date_msk, sku, cluster_id, warehouse_id);
        CREATE INDEX ix_s ON snap_stock_cluster (shop, date_msk);
        CREATE INDEX ix_i ON hist_posting_item (shop, sku, scheme);
        CREATE INDEX ix_p ON hist_posting_item (shop, date_msk);""")
    c.commit()
    c.close()


def old(path, sec=60):
    """Файл базы «давно не менялся»."""
    t = time.time() - sec
    os.utime(path, (t, t))


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)
        NB.STATS.clear()

    def groups_db(self, **kw):
        return F.build_groups(self.t.name, TODAY, [{"key": "1микро", "start": date(2026, 11, 1), "variants": VOLS},
                                                   {"key": "2микро", "start": date(2026, 12, 1), "variants": VOLS}], **kw)


class Stock(Base):
    def test_item_stock_goes_by_index(self):
        path = F.build(self.t.name, today=TODAY)
        index(path)
        c = DM.connect(path)
        self.addCleanup(c.close)
        cond, days = DM.snap_days(c, "M1", "2026-12-01", "9999-12-31")
        self.assertEqual((days[0], days[-1]), ("2026-12-01", "2026-12-19"))
        plan = " ".join(r[3] for r in c.execute(
            f"EXPLAIN QUERY PLAN SELECT SUM(available) FROM snap_stock_cluster WHERE shop = ? AND sku = ? {cond}",
            ("M1", 1, *days)))
        self.assertIn("date_msk=? AND sku=?", plan)

    def test_same_rows_as_full_scan(self):
        path = F.build(self.t.name, today=TODAY, sku=[1, 2])
        c = DM.connect(path)
        self.addCleanup(c.close)
        for since, asof in (("2026-12-01", None), ("2026-01-01", "2026-12-10"), ("2027-01-01", None)):
            by = DM.load_sku(c, "M1", 2, since, "2026-12-19", asof=asof)[4]
            want = c.execute("SELECT date_msk, cluster_name, SUM(available) FROM snap_stock_cluster WHERE sku = 2 AND "
                             "date_msk >= ? AND date_msk <= ? GROUP BY 1, 2", (since, asof or "9999")).fetchall()
            self.assertEqual(sorted(by), sorted(want))

    def test_no_snapshots(self):
        path = F.build(self.t.name, today=TODAY, snap_days=0)
        c = DM.connect(path)
        self.addCleanup(c.close)
        self.assertEqual(DM.snap_days(c, "M1"), ("", []))
        self.assertEqual(DM.load_sku(c, "M1", 1000000064, "2026-12-01", "2026-12-19")[4], [])

    def test_shops(self):
        path = F.build(self.t.name, today=TODAY, days=3)
        c = sqlite3.connect(path)
        c.execute("INSERT INTO hist_posting_item (shop, scheme, sku) VALUES ('M2', 'FBO', 5), ('A0', 'FBS', 6)")
        c.commit()
        c.close()
        self.assertEqual([s["code"] for s in DM.shops_of(path)], ["M1", "M2"])       # A0 — без FBO


class Stats(Base):
    def test_groups_reread_after_change(self):
        path = self.groups_db()
        old(path)
        one = NB.groups({"client_id": "123"}, path)
        self.assertEqual(len(NB.STATS), 1)
        with mock.patch.object(NB, "_db_sig", wraps=NB._db_sig) as sig:
            self.assertEqual(NB.groups({"client_id": "123"}, path), one)
            self.assertEqual(sig.call_count, 1)
        c = sqlite3.connect(path)
        sku = c.execute("SELECT MAX(sku) FROM sku_groups").fetchone()[0]
        c.execute("INSERT INTO hist_posting_item VALUES ('M1', 'FBO', 'X1', ?, '2026-12-19', 'delivered', 7, 1, 'Ф 128 ГБ', '')",
                  (sku,))
        c.commit()
        c.close()
        two = NB.groups({"client_id": "123"}, path)
        self.assertEqual(sum(g["units"] for g in two["groups"]), sum(g["units"] for g in one["groups"]) + 7)

    def test_fresh_file_is_not_remembered(self):
        path = self.groups_db()                      # база записана только что — могла ещё меняться
        NB.groups({"client_id": "123"}, path)
        self.assertEqual(NB.STATS, {})

    def test_empty_group_only_when_asked(self):
        path = self.groups_db()
        c = sqlite3.connect(path)
        c.execute("INSERT INTO sku_groups VALUES ('M1', 777, 'art 64 ГБ', '3микро', 'auto', '2026-12-18T10:00:00Z')")
        c.commit()
        c.close()
        keys = lambda **k: [(g["key"], g["first"]) for g in NB.groups({"client_id": "123"}, path, **k)["groups"]]  # noqa: E731
        self.assertNotIn("3микро", [k for k, _ in keys()])
        self.assertIn(("3микро", "2026-12-18"), keys(with_empty=True))

    def test_changed_calendar_is_seen(self):
        rules = {"sale_calendar": [{"from": "12-10", "to": "12-11"}]}
        self.assertTrue(NB.sale_event(rules, "2026-12-10"))
        rules["sale_calendar"][0]["from"] = "12-11"
        self.assertIsNone(NB.sale_event(rules, "2026-12-10"))


class SameSecond(Base):
    def test_equal_orders_without_customer_price(self):
        """Два одинаковых заказа в одну секунду, «платит» известно у одного: расчёт партии падал."""
        path = self.groups_db()
        c = sqlite3.connect(path)
        c.execute("ALTER TABLE hist_posting_item ADD COLUMN customer_price REAL")
        c.execute("UPDATE hist_posting_item SET customer_price = 300 WHERE rowid % 2")
        c.commit()
        skus = [str(r[0]) for r in c.execute("SELECT sku FROM sku_groups WHERE group_key = '2микро' ORDER BY sku")]
        c.close()
        c = DM.connect(path)
        self.addCleanup(c.close)
        rules = dict(DM.check_rules({}), plan_recent_min_units=1)
        r = PL.recent_rates(c, "M1", skus, dict(zip(skus, VOLS)), date(2026, 12, 1), datetime(2026, 12, 19, 20), rules)
        self.assertGreater(r["units"], 0)


class Background(Base):
    def test_saved_plan_follows_the_file(self):
        with mock.patch.object(ST, "DATA", self.t.name):
            self.assertIsNone(A._plan_cached("p"))
            ST._write(A._plan_file("p"), {"computed_at": "1"})
            self.assertEqual(A._plan_cached("p")["computed_at"], "1")
            self.assertIs(A._plan_cached("p"), A._plan_cached("p"))
            ST._write(A._plan_file("p"), {"computed_at": "2"})
            self.assertEqual(A._plan_cached("p")["computed_at"], "2")
            os.remove(A._plan_file("p"))
            self.assertIsNone(A._plan_cached("p"))

    def test_idle_batch_is_not_reread(self):
        ship = {"name": "Уфа", "order_id": 5, "slot": ["a", "b"], "status": "done"}
        with mock.patch.object(ST, "DATA", self.t.name):
            ST.save_batch("p", {"id": "b1", "shipments": [ship]})
            f = os.path.join(ST.batch_dir("p", "b1"), "batch.json")
            old(f)
            W.pull_slots("p", "b1")
            with mock.patch.object(ST, "load_batch", side_effect=AssertionError("перечитали")):
                self.assertEqual(W.pull_slots("p", "b1"), 0)
            ST.save_batch("p", {"id": "b1", "shipments": [dict(ship, slot=None, no_slot=True)]})
            api = mock.Mock()
            api.post.return_value = {"orders": [{"order_id": 5, "timeslot": {"timeslot": {
                "from": "2026-12-25T10:00:00Z", "to": "2026-12-25T11:00:00Z"}}}]}
            with mock.patch.object(W, "_batch_api", return_value=(api, mock.Mock())):
                self.assertEqual(W.pull_slots("p", "b1"), 1)

    def test_cards_in_one_request(self):
        calls = []

        def post(path, body):
            calls.append(path)
            if path.endswith("/list") and "filter" in body:
                return {"result": {"items": [{"product_id": i} for i in range(1, 351)], "last_id": ""}}
            return {"items": [{"sku": 1000 + i, "name": "x", "created_at": "2026-12-01"} for i in body["product_id"]]}
        with mock.patch.object(A, "client", return_value=mock.Mock(post=post)):
            self.assertEqual(len(A.recent_cards()), 350)
        self.assertEqual(calls, ["/v3/product/list", "/v3/product/info/list"])


if __name__ == "__main__":
    unittest.main()
