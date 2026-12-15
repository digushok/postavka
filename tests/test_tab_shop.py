"""Магазин вкладки: в двух вкладках одного браузера — разные магазины, действие уходит в тот, что на экране."""
import os
import sys
import tempfile
import unittest

os.environ["OZON_SUPPLIES_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402
import storage as ST  # noqa: E402


def handler(path="/api/state", **headers):
    h = app.H.__new__(app.H)
    h.path, h.headers = path, headers
    return h


class TabShop(unittest.TestCase):
    def tearDown(self):
        ST.set_current(None)

    def test_tab_header_beats_cookie(self):
        a = ST.new_profile("Первый", demo=True)["id"]
        b = ST.new_profile("Второй", demo=True)["id"]
        cookie = "%s=%s" % (app.COOKIE, b)            # в соседней вкладке выбрали «Второй»
        self.assertEqual(handler(Cookie=cookie, **{"X-Shop": a})._shop_from_cookie(), a)
        self.assertEqual(ST.get_profile()["id"], a)
        self.assertEqual(handler("/export?shop=" + a, Cookie=cookie)._shop_from_cookie(), a)   # ссылки на файлы
        self.assertEqual(handler(Cookie=cookie)._shop_from_cookie(), b)                        # новая вкладка
        self.assertEqual(handler(Cookie=cookie, **{"X-Shop": "../x"})._shop_from_cookie(), b)

    def test_same_name_gets_number(self):
        n1 = ST.new_profile("Демо-магазин", demo=True)["name"]
        n2 = ST.new_profile("Демо-магазин", demo=True)["name"]
        self.assertNotEqual(n1, n2)
        self.assertTrue(n2.startswith("Демо-магазин "))


if __name__ == "__main__":
    unittest.main()
