"""«Цены» → «Применить»: отправляем только показанное, через «Характеристики», без повторной отправки."""
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import newcards as NC                  # noqa: E402
import pricing as P                    # noqa: E402
import real_batches as RB              # noqa: E402
import storage as ST                   # noqa: E402
from ozon_api import OzonError         # noqa: E402
from test_pricing import CLOCK, PROF   # noqa: E402


class Apply(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        base, _ = RB.build_sd7(os.path.join(d.name, "db"))
        for p in (mock.patch.object(ST, "DATA", os.path.join(d.name, "app")),
                  mock.patch.dict(os.environ, {"OZON_DATA_DB": base})):
            p.start()
            self.addCleanup(p.stop)
        self.calls, self.jobs = [], []
        plan = P.overview(PROF, clock=CLOCK)["plan"]
        plan["old"] = False
        self.plan = plan
        self.items = [{"id": i["id"], "from": i["price"], "to": i["new"]} for i in plan["items"] if i["new"] != i["price"]]
        self.assertTrue(self.items)

    def chars(self, path, body, timeout=30):
        self.calls.append((path, body))
        if path == "/api/ext/prices":
            return {"job": "j1"}
        r = self.jobs.pop(0) if self.jobs else {"state": "done", "result": {"items": [], "ok": 1, "total": 1}}
        if isinstance(r, Exception):
            raise r
        return r

    def go(self, items=None, prof=PROF):
        with mock.patch.object(NC, "chars_call", self.chars), \
                mock.patch.object(P, "overview", lambda *a: {"plan": self.plan}):
            return P.apply_prices(prof, "7сд", items or self.items, pause=0)

    def test_sends_only_chosen(self):
        self.jobs = [{"state": "run", "pct": 20}, OzonError("обрыв"), {"state": "done", "result": {"items": [], "ok": 1, "total": 1}}]
        self.assertEqual(self.go(self.items[:1])["ok"], 1)
        path, body = self.calls[0]
        x = self.items[0]
        self.assertEqual((path, body["items"]), ("/api/ext/prices", [{"sku": x["id"], "from": x["from"], "to": x["to"]}]))
        self.assertEqual(sum(1 for p, _ in self.calls if p == "/api/ext/prices"), 1)

    def test_result_remembered(self):
        x = self.items[0]
        done = {"sku": x["id"], "from": x["from"], "to": x["to"], "status": "ok"}
        self.jobs = [{"state": "done", "result": {"items": [done], "ok": 1, "total": 1}}]
        self.go(self.items[:1])
        self.assertEqual(P.load_set(PROF["id"], "7сд")["applied"][x["id"]]["to"], x["to"])

    def test_refuses_changed_or_old(self):
        for bad in (dict(self.items[0], to=1), {**self.items[0], "from": 1}, dict(self.items[0], id="5")):
            with self.assertRaises(DM.DemandError):
                self.go([bad])
        self.plan["old"] = True
        with self.assertRaises(DM.DemandError):
            self.go()
        self.assertEqual(self.calls, [])

    def test_old_flag_from_base(self):
        self.assertTrue(P.overview(PROF, clock=CLOCK + timedelta(hours=3))["plan"]["old"])

    def test_error_and_lock_released(self):
        self.jobs = [{"state": "error", "error": "нет права"}]
        with self.assertRaises(DM.DemandError) as e:
            self.go()
        self.assertIn("нет права", str(e.exception))
        self.go()                                       # следующая попытка не заблокирована
        P._applying.add(PROF["id"])
        self.addCleanup(P._applying.discard, PROF["id"])
        n = len(self.calls)
        with self.assertRaises(DM.DemandError):
            self.go()
        self.assertEqual(len(self.calls), n)

    def test_demo_sends_nothing(self):
        r = self.go(prof=dict(PROF, demo=True))
        self.assertTrue(r["demo"])
        self.assertEqual(self.calls, [])

    def test_old_chars_version(self):
        import io
        import urllib.error
        err = urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO(json.dumps({"error": "нет такого метода"}).encode()))
        with mock.patch("urllib.request.urlopen", side_effect=err), self.assertRaises(OzonError) as e:
            NC.chars_call("/api/ext/prices", {})
        self.assertIn("Обновите", str(e.exception))


if __name__ == "__main__":
    unittest.main()
