"""Telegram-бот (6.2.0): кому отвечает, что и когда присылает, тексты. Вместо Telegram — свой маленький сервер."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planning as PL                  # noqa: E402
import storage as ST                   # noqa: E402
import tgbot as TG                     # noqa: E402
from ozon_api import OzonError         # noqa: E402
from test_plan_lines import CLS, PROF, T, discon   # noqa: E402

TOKEN = "123456789:" + "A" * 35
NOW = datetime(T.year, T.month, T.day, 8, 5)
ME = {"id": 77, "type": "private", "first_name": "Я"}


class FakeTelegram:
    """Принимает запросы бота: calls — что пришло, replies — чем ответить вместо «ок»."""

    def __init__(self):
        self.calls, self.replies = [], {}
        fake = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = self.path.rsplit("/", 1)[1]
                fake.calls.append((method, body))
                code, js = fake.replies.get(method, (200, {"ok": True, "result": {"username": "my_bot"}}))
                data = json.dumps(js).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def sent(self):
        return [b for m, b in self.calls if m == "sendMessage"]


class Bot(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.base = os.path.join(self.dir.name, "stat")
        os.makedirs(self.base)
        self.db = os.path.join(self.base, "ozon.db")
        self.tg = FakeTelegram()
        self.addCleanup(self.tg.srv.server_close)
        self.addCleanup(self.tg.srv.shutdown)
        self.t = NOW
        self.plan = {}
        for p in (mock.patch.object(ST, "DATA", os.path.join(self.dir.name, "data")),
                  mock.patch.object(TG, "API", self.tg.url), mock.patch.object(TG, "now", lambda: self.t),
                  mock.patch.object(TG, "PLAN", lambda pid: self.plan.get(pid)),
                  mock.patch.object(TG, "PLAN_SLOT", lambda t: t.strftime("%Y-%m-%d 07:00")),
                  mock.patch.object(TG.adalerts, "load", self.load_alerts),
                  mock.patch.dict(os.environ, {k: "" for k in ("no_proxy", "NO_PROXY", "http_proxy", "HTTP_PROXY",
                                                               "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")})):
            p.start()
            self.addCleanup(p.stop)
        self.alerts = []
        ST.save_profiles({"active": "p1", "profiles": [dict(PROF, ozon_data_db=self.db)]})

    def load_alerts(self, path):
        return {"alerts": self.alerts, "ui_url": "https://stat:10000"}

    def link(self):
        TG.api_save({"token": TOKEN, "time": "08:00", "ads": True, "summary": True, "proxy": "", "api_url": ""})
        code = TG.api_link({})["link"].split("start=")[1]
        TG.handle({"message": {"chat": ME, "text": "/start " + code}})
        self.tg.calls.clear()

    def alert(self, expense=42000):
        return {"id": f"M1|{T}|g:12микро", "date": T.isoformat(), "expense": expense, "text": f"Реклама <{expense}>"}

    def discon(self):
        discon(self.base)
        sp = PL.shop_plan(PROF, CLS, today=T, path=self.db)
        self.plan["p1"] = json.loads(json.dumps({"computed_at": f"{T} 07:01", "shops": [sp], "todo": PL.todo([sp], T)},
                                                default=str))
        return sp


class Settings(Bot):
    def test_token_never_shown(self):
        r = TG.api_save({"token": TOKEN, "time": "08:00", "proxy": "http://u:secret@127.0.0.1:9", "api_url": ""})
        self.assertTrue(r["token_set"])
        self.assertIn("не достучался", r["status"]["error"])
        for bad in (TOKEN, "secret"):
            self.assertNotIn(bad, json.dumps(r, ensure_ascii=False))
        r = TG.api_save({"time": "9:30", "proxy": r["proxy"], "api_url": ""})      # звёздочки не затирают пароль
        self.assertEqual((TG.cfg()["proxy"], TG.cfg()["token"], r["time"]), ("http://u:secret@127.0.0.1:9", TOKEN, "09:30"))

    def test_bad_input(self):
        for b in ({"token": "привет"}, {"time": "25:00"}, {"proxy": "socks5://1.2.3.4:1"}, {"proxy": "1.2.3.4:80"},
                  {"api_url": "http://relay"}):
            with self.assertRaises(OzonError):
                TG.api_save(b)

    def test_check_without_token(self):
        self.tg.replies["getMe"] = (404, {"ok": False, "error_code": 404, "description": "Not Found"})
        self.assertTrue(TG.api_check({})["reachable"])
        with self.assertRaises(OzonError):
            TG.api_check({"proxy": "http://127.0.0.1:9"})
        self.assertEqual(TG.cfg()["proxy"], "")

    def test_only_owner(self):
        TG.api_save({"token": TOKEN, "time": "08:00"})
        TG.api_link({})
        other = {"id": 5, "type": "private"}
        self.tg.calls.clear()
        TG.handle({"message": {"chat": other, "text": "/start 123"}})
        TG.handle({"message": {"chat": other, "text": "Сводка"}})
        self.assertEqual((self.tg.calls, TG.cfg()["chat"]), ([], None))
        self.link()
        self.assertEqual(TG.cfg()["chat"], 77)
        TG.handle({"message": {"chat": other, "text": "Партии"}})
        TG.handle({"callback_query": {"id": "1", "from": {"id": 5}, "data": "ad:1"}})
        self.assertEqual(self.tg.calls, [])

    def test_code_works_once(self):
        TG.api_save({"token": TOKEN, "time": "08:00"})
        code = TG.api_link({})["link"].split("start=")[1]
        TG.handle({"message": {"chat": ME, "text": "/start " + code}})
        TG.handle({"message": {"chat": dict(ME, id=5), "text": "/start " + code}})
        self.assertEqual(TG.cfg()["chat"], 77)


class Ads(Bot):
    def test_once_and_again_when_grown(self):
        self.link()
        TG.change(summary=T.isoformat())
        for exp, total in ((42000, 1), (50000, 1), (63000, 2), (70000, 2)):
            self.alerts = [self.alert(exp)]
            TG.tick()
            self.assertEqual(len(self.tg.sent()), total, exp)
        m = self.tg.sent()[0]
        self.assertEqual((m["chat_id"], m["text"]), (77, "🔴 Реклама &lt;42000&gt;"))
        self.alerts = []                              # файл «Статистики» на минуту не прочитался — не повторяем
        TG.tick()
        self.alerts = [self.alert(70000)]
        TG.tick()
        self.assertEqual(len(self.tg.sent()), 2)

    def test_kept_while_no_connection(self):
        self.link()
        TG.change(summary=T.isoformat())
        self.alerts = [self.alert()]
        with mock.patch.object(TG, "API", "http://127.0.0.1:9"):
            TG.tick()
        self.assertEqual((len(self.tg.sent()), len(TG.state()["outbox"])), (0, 1))
        TG.tick()
        self.assertEqual((len(self.tg.sent()), TG.state()["outbox"]), (1, []))

    def test_rejected_message_does_not_block(self):
        self.link()
        TG.change(summary=T.isoformat())
        self.alerts = [self.alert()]
        self.tg.replies["sendMessage"] = (400, {"ok": False, "error_code": 400, "description": "can't parse"})
        TG.tick()
        self.assertEqual(TG.state()["outbox"], [])

    def test_dismiss(self):
        self.link()
        self.alerts = [self.alert()]
        TG.change(summary=T.isoformat())
        TG.tick()
        data = self.tg.sent()[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        q = {"callback_query": {"id": "1", "from": {"id": 77}, "data": data, "message": {"message_id": 3}}}
        with mock.patch("pricing._stat") as st:
            TG.handle(q)
        st.assert_called_once_with("/api/alerts/dismiss", {"ids": [self.alert()["id"]]})
        self.assertEqual([m for m, _ in self.tg.calls][-2:], ["answerCallbackQuery", "editMessageReplyMarkup"])
        with mock.patch.dict(os.environ, {"OZON_STAT_URL": "http://127.0.0.1:9"}):      # «Статистика» не отвечает
            TG.handle(q)
        self.assertIn("Не скрыто", self.tg.calls[-1][1]["text"])


class Summary(Bot):
    def due(self, hhmm, computed="07:01", **st):
        self.t = datetime.strptime(f"{T} {hhmm}", "%Y-%m-%d %H:%M")
        self.plan["p1"] = {"computed_at": f"{T} {computed}", "shops": [{"items": []}]}
        return TG.summary_due(self.t, TG.cfg(), dict(TG.state(), **st))

    def test_when(self):
        self.assertFalse(self.due("07:59"))
        self.assertTrue(self.due("08:00"))
        self.assertFalse(self.due("08:00", summary=T.isoformat()))
        self.assertFalse(self.due("08:30", computed="06:00"))        # утренний расчёт ещё идёт — ждём
        self.assertTrue(self.due("09:00", computed="06:00"))         # не дождались
        self.assertFalse(self.due("11:01"))                          # сервер был выключен — поздно

    def test_text_and_once_a_day(self):
        sp = self.discon()
        self.alerts = [self.alert()]
        self.link()
        TG.tick()
        TG.tick()
        texts = [m["text"] for m in self.tg.sent()]
        self.assertEqual(sum("☀️" in x for x in texts), 1)
        s = "\n".join(texts)
        for x in ("реклама</b>\n• &lt;42000&gt;", "<b>12микро</b>: день 10, продано", "<b>11юсб</b>", "64 ГБ: ", "Геймпад ДЖ1"):
            self.assertIn(x, s)
        self.assertNotIn("10микро", s)                                # хвосты старых партий не показываем
        self.assertNotIn("Расчёт старый", s)
        it = [x for x in sp["items"] if x["key"] == "g:12микро"][0]
        full = TG.batch_text(it, True)
        for v in it["volumes"]:
            self.assertIn(f"• {v['variant']}: ", full)

    def test_buttons(self):
        self.discon()
        self.link()
        for word, part in (("Сводка", "☀️"), ("Партии", "продаётся"), ("Товары", "Геймпад ДЖ1"), ("что?", "Нажмите")):
            self.tg.calls.clear()
            TG.handle({"message": {"chat": ME, "text": word}})
            self.assertIn(part, "".join(m["text"] for m in self.tg.sent()), word)

    def test_no_plan_and_error(self):
        self.assertIn("ещё не посчитано", TG.summary_text())
        self.plan["p1"] = {"computed_at": f"{T} 07:01", "shops": [{"error": "нет <базы>", "items": []}]}
        self.assertIn("нет &lt;базы&gt;", TG.batches_text())

    def test_split(self):
        text = "\n\n".join(f"<b>{i}</b>\n" + "строка\n" * 60 for i in range(40))
        parts = TG.split(text)
        self.assertTrue(len(parts) > 1 and all(len(p) <= 4096 for p in parts))
        self.assertEqual("".join("".join(parts).split()), "".join(text.split()))


class Discount(Bot):
    def note(self, cur, day=2, past=(57, 58, 59), days_ago=1):
        c = sqlite3.connect(self.db)
        c.executescript("""DROP TABLE IF EXISTS discount_curve; DROP TABLE IF EXISTS discount_batch;
            CREATE TABLE IF NOT EXISTS hist_posting_item (shop TEXT, scheme TEXT);
            CREATE TABLE discount_curve (shop, level, group_key, day_n, date_msk, units, ozon_disc_median);
            CREATE TABLE discount_batch (shop, group_key, category, start_date);""")
        for i, v in enumerate(past):
            c.execute("INSERT INTO discount_batch VALUES ('Discon', ?, 'Карты', ?)", (f"p{i}", f"2026-10-0{i + 1}"))
            c.execute("INSERT INTO discount_curve VALUES ('Discon', 'group', ?, ?, ?, 50, ?)",
                      (f"p{i}", day, f"2026-10-1{i}", v))
        c.execute("INSERT INTO discount_batch VALUES ('Discon', 'new', 'Карты', '2026-12-08')")
        c.execute("INSERT INTO discount_curve VALUES ('Discon', 'group', 'new', ?, ?, 50, ?)",
                  (day, (T - timedelta(days=days_ago)).isoformat(), cur))
        c.commit()
        c.close()
        with open(os.path.join(self.base, "shops.json"), "w") as f:
            json.dump({"shops": [{"code": "Discon", "name": "Discon"}]}, f)
        return TG.discount_note(ST.get_profile("p1"), "new")

    def test_note(self):
        self.assertIn("скидка Озона 49%", self.note(49))
        self.assertIsNone(self.note(55))
        self.assertIsNone(self.note(49, day=1))                       # в первые дни скидка всегда меньше
        self.assertIsNone(self.note(49, past=(58,)))                  # по одной партии не судим
        self.assertIsNone(self.note(49, days_ago=5))

    def test_old_statistics(self):
        self.assertIsNone(TG.discount_note(ST.get_profile("p1"), "new"))


if __name__ == "__main__":
    unittest.main()
