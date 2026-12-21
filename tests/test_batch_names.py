"""Название партии (5.4.0): «категория товаров + дата создания»; партии с новыми карточками — как все."""
import os
import sys
import tempfile
import unittest

os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import newcards as NC  # noqa: E402
import planner as P  # noqa: E402
import storage as ST  # noqa: E402


class BatchNames(unittest.TestCase):
    def test_category(self):
        cards = [{"sku": "1", "name": "Карта памяти microSD 64 ГБ"}, {"sku": "2", "short": "128микро"}]
        self.assertEqual(P.auto_title(cards, "21.12.2026 13:14"), "Карты памяти 21.12.2026")
        self.assertEqual(P.auto_title([{"sku": "1", "short": "1юсб"}], "01.12.2026 10:00"), "Флешки 01.12.2026")
        mix = cards + [{"sku": "3", "name": "Флешка USB 32 ГБ"}]
        self.assertEqual(P.batch_category(mix), "Карты памяти и флешки")
        self.assertEqual(P.batch_category([{"sku": "4", "name": "pb 10 черный"}]), "Повербанки")
        self.assertEqual(P.batch_category([{"sku": "5", "name": "Что-то"}], cats={"5": "Наушники"}), "Наушники")
        self.assertEqual(P.batch_category([{"sku": "5", "name": "Что-то"}]), "Товары")
        self.assertEqual(P.batch_category([{"sku": "~64 ГБ", "short": "64 ГБ"}], kind="card"), "Карты памяти")

    def test_list_and_rename(self):
        p = ST.new_profile("Имена", demo=True)
        ST.set_current(p["id"])
        try:
            b = {"id": "20261221-131400", "created": "21.12.2026 13:14", "title": "Черновик 5", "phase": "done",
                 "products": [{"sku": "1", "name": "Карта памяти 64 ГБ"}], "shipments": []}
            ST.save_batch(p["id"], b)
            row = app.api_batches({})["batches"][0]
            self.assertEqual(row["name"], "Карты памяти 21.12.2026")      # заголовок черновика не показываем
            app.api_batch_rename({"id": b["id"], "title": "Моя"})
            self.assertEqual(app.api_batches({})["batches"][0]["name"], "Моя")
            app.api_batch_rename({"id": b["id"], "title": ""})
            self.assertEqual(app.api_batches({})["batches"][0]["name"], "Карты памяти 21.12.2026")
        finally:
            ST.set_current(None)

    def test_newcards_view(self):
        rec = {"id": "x", "created": "21.12.2026 13:14", "state": "moderation", "kind": "card",
               "body": {"products": [{"sku": "~64 ГБ", "qty": 60, "short": "64 ГБ", "box_size": 30}],
                        "cities": [{"cluster_id": "1"}, {"cluster_id": "2"}],
                        "matrix": {"1": {"~64 ГБ": 60}, "2": {"~64 ГБ": 0}}}}
        v = NC.view(rec)
        self.assertEqual((v["name"], v["cities"], v["boxes"]), ("Карты памяти 21.12.2026", 1, 2))


if __name__ == "__main__":
    unittest.main()
