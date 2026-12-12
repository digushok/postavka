import os
import tempfile
import unittest

os.environ["OZON_SUPPLIES_DATA"] = tempfile.mkdtemp()
import storage as ST  # noqa: E402


class CurrentShop(unittest.TestCase):
    def tearDown(self):
        ST.set_current(None)

    def test_browser_choice_beats_default(self):
        a = ST.load_profiles()["profiles"][0]["id"]
        b = ST.new_profile("Второй")["id"]          # становится выбором по умолчанию
        ST.set_current(a)
        self.assertEqual(ST.get_profile()["id"], a)
        ST.set_current(None)
        self.assertEqual(ST.get_profile()["id"], b)

    def test_unknown_shop_falls_back_to_default(self):
        ST.set_current("нет-такого")
        self.assertEqual(ST.get_profile()["id"], ST.load_profiles()["active"])




class BatchTitle(unittest.TestCase):
    def test_title_survives_batch_save(self):
        pid = ST.load_profiles()["profiles"][0]["id"]
        ST.save_batch(pid, {"id": "b1", "title": "", "shipments": []})
        ST.rename_batch(pid, "b1", "Карты памяти")
        ST.save_batch(pid, {"id": "b1", "title": "", "shipments": []})   # создание поставок сохранило старую копию
        self.assertEqual(ST.load_batch(pid, "b1")["title"], "Карты памяти")


if __name__ == "__main__":
    unittest.main()


def test_server_drafts():
    d = ST.save_draft("p1", {"title": "Новая партия", "data": {"products": [{"sku": "~64 ГБ", "qty": 5}]}})
    assert ST.load_draft("p1", d["id"])["data"]["products"][0]["qty"] == 5
    d2 = ST.save_draft("p1", {"id": d["id"], "data": {"products": []}})
    assert d2["id"] == d["id"] and d2["title"] == "Новая партия"
    assert [x["id"] for x in ST.list_drafts("p1")] == [d["id"]]
    assert ST.load_draft("p1", "../x") is None
    ST.delete_draft("p1", d["id"])
    assert ST.list_drafts("p1") == []


def test_find_new_cards(monkeypatch):
    import app as A
    monkeypatch.setattr(A, "recent_cards", lambda limit=400: [
        {"sku": "1", "name": "Карта Kingston 64 ГБ", "created": "2026-12-01"},
        {"sku": "2", "name": "Карта Kingston 128 ГБ", "created": "2026-12-01"},
        {"sku": "3", "name": "Флешка Transcend 64 ГБ", "created": "2026-12-05"},
        {"sku": "4", "name": "Карта Kingston 64 ГБ", "created": "2026-11-01"},
        {"sku": "5", "name": "Кабель USB", "created": "2026-12-06"}])
    r = A.api_find_new({"variants": ["64 ГБ", "128 ГБ"], "hint": "Карта Kingston"})
    assert r["pick"] == {"64 ГБ": "1", "128 ГБ": "2"} and r["day"] == "2026-12-01"
    assert [x["sku"] for x in r["options"]["64 ГБ"]] == ["3", "1", "4"]


def test_latest_kind_cards():
    import app as A
    cards = [
        {"sku": "11", "name": "Карта памяти microSD 64 ГБ", "created": "2026-12-10"},
        {"sku": "12", "name": "Карта памяти microSD 128 ГБ", "created": "2026-12-10"},
        {"sku": "13", "name": "Карта памяти microSD 32 ГБ", "created": "2026-12-10"},
        {"sku": "9", "name": "Карта памяти microSD 64 ГБ", "created": "2026-11-01"},
        {"sku": "20", "name": "Флешка USB 64 ГБ", "created": "2026-12-11"},
        {"sku": "30", "name": "Камера Wi-Fi", "created": "2026-12-11"}]
    r = A.latest_kind_cards("card", cards)
    assert r["day"] == "2026-12-10" and [x["sku"] for x in r["cards"]] == ["13", "11", "12"]
    assert [x["variant"] for x in r["cards"]] == ["32 ГБ", "64 ГБ", "128 ГБ"]
    assert [x["sku"] for x in A.latest_kind_cards("flash", cards)["cards"]] == ["20"]
    assert A.latest_kind_cards("flash", cards[:4]) == {"day": None, "cards": []}


def test_search_products_by_offer_id(monkeypatch, tmp_path):
    import sqlite3
    import app as A
    import demand as DM
    db = tmp_path / "ozon.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE dim_product (shop TEXT, sku INTEGER, name TEXT, offer_id TEXT, created_at TEXT)")
    c.executemany("INSERT INTO dim_product VALUES (?,?,?,?,?)", [
        ("M1", 501, "Геймпад беспроводной", "GP-01", "2026-10-01"),
        ("M1", 502, "Камера Wi-Fi", "CAM-7", "2026-10-02"),
        ("M2", 900, "Чужой геймпад", "GP-01", "2026-10-01")])
    c.commit(); c.close()
    monkeypatch.setattr(DM, "pick_shop", lambda path, p: ("M1", []))

    class Fake:
        def post(self, path, body):
            assert path == "/v3/product/info/list"
            return {"items": [{"sku": 777, "name": "Регистратор", "offer_id": "gp-01x", "id": i} for i in body["product_id"]]}
    monkeypatch.setattr(A, "client", lambda: Fake())
    monkeypatch.setattr(A, "_ozon_offers", lambda pid: [(10, "GP-01"), (11, "GP-01X"), (12, "ZZ")])
    prof = {"id": "p", "ozon_data_db": str(db), "products": {"300": {"offer_id": "gp-01-old", "name": "Старый"}}}
    r = A.search_products(prof, "gp-01")
    assert [x["sku"] for x in r] == ["501", "300", "777"]        # точный артикул — первым; чужой магазин не попал
    assert r[0] == {"sku": "501", "name": "Геймпад беспроводной", "offer_id": "GP-01"}
    assert [x["sku"] for x in A.search_products(prof, "камера")] == ["502"]
    assert A.search_products(prof, "g") == []                        # слишком коротко
    monkeypatch.setattr(A, "_ozon_offers", lambda pid: (_ for _ in ()).throw(OSError("нет связи")))
    assert [x["sku"] for x in A.search_products(prof, "gp-01")] == ["501", "300"]
