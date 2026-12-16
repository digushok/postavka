"""«Создать карточки и поставку» (4.2.0): карточки в «Характеристиках» → модерация Озона → поставка сама."""
import os
import sys
import tempfile
import unittest

os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402,F401  (задаёт NC.CREATE)
import newcards as NC  # noqa: E402
import storage as ST  # noqa: E402


def body():
    return {"products": [{"sku": "~64 ГБ", "qty": 100, "short": "64 ГБ", "price": 1999},
                         {"sku": "~128 ГБ", "qty": 50, "short": "128 ГБ"},
                         {"sku": "1000000032", "qty": 10, "short": "32 ГБ"}],
            "cities": [{"cluster_id": "1", "name": "Москва"}, {"cluster_id": "2", "name": "СПб"}],
            "matrix": {"1": {"~64 ГБ": 60, "~128 ГБ": 50, "1000000032": 10}, "2": {"~64 ГБ": 40}},
            "layouts": {"1": {"~64 ГБ": [[2, 30]]}}, "dropoff": {"warehouse_id": 1, "name": "Точка"},
            "source": {"products": [{"sku": "~64 ГБ"}], "rows": [{"fixed": {"~64 ГБ": 60}, "layout": {"~64 ГБ": [[2, 30]]}}]}}


class NewCards(unittest.TestCase):
    def setUp(self):
        self.made = []
        NC.CREATE = lambda b: (self.made.append(b), {"id": "B1"})[1]
        os.environ.pop("MOCK_DECLINE", None)

    def tearDown(self):
        NC.CREATE = app.api_batch_create
        os.environ.pop("MOCK_DECLINE", None)
        ST.set_current(None)

    def test_replace_and_drop(self):
        m = NC.replace_skus(body(), {"64 ГБ": "777", "128 ГБ": "888"})
        self.assertEqual([p["sku"] for p in m["products"]], ["777", "888", "1000000032"])
        self.assertEqual(m["matrix"]["1"], {"777": 60, "888": 50, "1000000032": 10})
        self.assertEqual(m["layouts"]["1"], {"777": [[2, 30]]})
        self.assertEqual(m["source"]["rows"][0]["fixed"], {"777": 60})
        d = NC.drop_variants(body(), ["64 ГБ"])
        self.assertEqual([c["cluster_id"] for c in d["cities"]], ["1"])     # в СПб ехал только 64 ГБ
        self.assertNotIn("~64 ГБ", d["matrix"]["1"])

    def test_demo_flow(self):
        p = ST.new_profile("Демо НК", demo=True)
        rec = NC.start(p, body(), "card", [])
        self.assertEqual(rec["state"], "moderation")
        self.assertEqual(set(rec["items"]), {"64 ГБ", "128 ГБ"})
        self.assertTrue(all(it["offer_id"].endswith("0") for it in rec["items"].values()))
        NC.step(rec)                                     # первая проверка: ещё на модерации
        rec = NC.load(p["id"], rec["id"])
        self.assertEqual(rec["state"], "moderation")
        self.assertFalse(self.made)
        rec["next_check"] = 0
        NC.step(rec)                                     # прошли — поставка
        rec = NC.load(p["id"], rec["id"])
        self.assertEqual((rec["state"], rec["batch_id"]), ("done", "B1"))
        b = self.made[0]
        skus = {it["sku"] for it in rec["items"].values()}
        self.assertTrue(skus <= {x["sku"] for x in b["products"]})
        self.assertFalse(any(str(x["sku"]).startswith("~") for x in b["products"]))
        self.assertEqual(sum(b["matrix"]["1"].values()), 120)

    def test_declined_waits_then_skip(self):
        os.environ["MOCK_DECLINE"] = "128 ГБ"
        p = ST.new_profile("Демо НК2", demo=True)
        rec = NC.start(p, body(), "card", [])
        NC.step(rec)
        rec = NC.load(p["id"], rec["id"]); rec["next_check"] = 0
        NC.step(rec)
        rec = NC.load(p["id"], rec["id"])
        self.assertEqual(rec["state"], "declined")       # ждём пользователя
        self.assertEqual(rec["items"]["128 ГБ"]["status"], "declined")
        self.assertIn("Фото", rec["items"]["128 ГБ"]["error"])
        NC.tick()
        self.assertFalse(self.made)
        rec = NC.action(p["id"], rec["id"], "skip")
        self.assertEqual(rec["state"], "done")
        self.assertEqual({x["short"] for x in self.made[0]["products"]}, {"64 ГБ", "32 ГБ"})

    def test_cancel(self):
        p = ST.new_profile("Демо НК3", demo=True)
        rec = NC.start(p, body(), "card", [])
        rec = NC.action(p["id"], rec["id"], "cancel")
        self.assertEqual(rec["state"], "cancelled")
        NC.tick()
        self.assertFalse(self.made)

    def test_no_chars(self):
        os.environ["OZON_CHARS_URL"] = "http://127.0.0.1:9"
        try:
            with self.assertRaises(Exception) as e:
                NC.chars_call("/api/ext/ping", {})
            self.assertIn("недоступны", str(e.exception))
        finally:
            os.environ.pop("OZON_CHARS_URL")


if __name__ == "__main__":
    unittest.main()


class Retry(unittest.TestCase):
    def test_retry_after_chars_error(self):
        p = ST.new_profile("Демо повтор", demo=True)
        rec = NC.start(p, body(), "card", [])
        rec.update(state="error", items={}, error="В прошлой партии нет объёмов: 1 ТБ")
        NC.save(rec)
        calls = []
        old = NC.chars_call
        NC.chars_call = lambda path, b, timeout=30: (calls.append((path, b)), {"job": "J2"})[1] if path.endswith("newbatch") \
            else {"state": "run"}
        try:
            r = NC.action(p["id"], rec["id"], "retry")
        finally:
            NC.chars_call = old
        self.assertEqual(r["state"], "creating")
        self.assertEqual(calls[0][1]["vols"], ["64 ГБ", "128 ГБ"])
        self.assertEqual(calls[0][1]["prices"], {"64 ГБ": 1999})
