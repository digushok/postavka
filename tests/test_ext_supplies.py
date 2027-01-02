import os
import tempfile
import unittest

os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
import app  # noqa: E402
import storage as ST  # noqa: E402


class ExtSupplies(unittest.TestCase):
    """Список партий для «Статистики Ozon»: партия с её заявками — там одна поставка."""

    def test_batches_with_orders(self):
        p = ST.load_profiles()["profiles"][0]
        p = ST.new_profile("Статистика")
        p.update(client_id="900100", demo=False)
        ST.save_profile(p)
        batch = lambda bid, ships, order=None: ST.save_batch(p["id"], {
            "id": bid, "created": "01.12.2026 10:00", "title": "", "auto_title": "Карты " + bid, "phase": "done",
            "products": [], "shipments": ships, "order": order})
        batch("20261201-100000", [{"order_id": 11}, {"order_id": "12"}, {"order_id": 13, "cancelled": True}, {}])
        batch("20261202-100000", [{"order_id": 21}, {"order_id": 21}], {"order_id": 21})
        batch("20261203-100000", [{}])                                  # заявок ещё нет
        got = app.api_ext_supplies({"client_id": "900100"})["batches"]
        self.assertEqual([(x["id"], x["date"], x["order_ids"]) for x in got],
                         [("20261202-100000", "2026-12-02", ["21"]), ("20261201-100000", "2026-12-01", ["11", "12"])])
        self.assertEqual(got[1]["name"], "Карты 20261201-100000")
        self.assertEqual(app.api_ext_supplies({"client_id": "нет"}), {"batches": []})
        self.assertEqual(app.api_ext_supplies({}), {"batches": []})


if __name__ == "__main__":
    unittest.main()
