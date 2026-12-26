"""Telegram-бот (6.2.0): реклама, утренняя сводка, партии и основные товары — сообщениями в телефон.

Работает только на сервере (OZON_SUPPLIES_SERVER=1): вторая копия с тем же токеном отбирала бы у первой сообщения.
  · Реклама: те же уведомления, что плашка и «Уведомления Ozon» на Windows (alerts.json «Статистики Ozon»). Одно
    уведомление — один раз, ещё раз — если расход вырос в RENOTIFY_GROWTH раза. «Понятно, скрыть везде» —
    /api/alerts/dismiss «Статистики».
  · Сводка: раз в день в cfg["time"] (МСК), после утреннего расчёта «Планирования» (не дождались WAIT_PLAN минут —
    по прошлому расчёту с пометкой; опоздали больше чем на LATE часов — уже не присылаем).
  · Кнопки «Сводка», «Партии», «Товары» — в любой момент, по последнему расчёту «Планирования».
Бот ничего не считает сам и ничего не меняет в Озоне.

Кому: только тому, кто открыл бота по ссылке с одноразовым кодом из «Настроек»; остальным бот не отвечает.
DATA/telegram.json — токен, прокси, чат, время (токен не отдаётся в интерфейс и не входит в «Копию настроек»);
DATA/telegram_state.json — что уже отправлено и очередь неотправленного (нет связи — уйдёт позже).
"""
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

import adalerts
import storage as ST
import tls
import worker as W
from ozon_api import OzonError

API = "https://api.telegram.org"
POLL = 25                    # секунд ждёт новых сообщений один запрос getUpdates
TICK = 60
RENOTIFY_GROWTH = 1.5        # как у программы «Уведомления Ozon»
WAIT_PLAN = 60               # минут ждать утренний расчёт «Планирования»
LATE = 3                     # часов: позже сводку за сегодня уже не присылать
KEEP = 12 * 3600             # секунд хранить неотправленное
CODE_TTL = 30 * 60
LIMIT = 4000                 # Telegram: до 4096 знаков в сообщении
QUIET = (23, 8)              # ночью — без звука
DISC_GAP = 7                 # п. п.: скидка Озона ниже прошлых партий на столько — «проверить»
DISC_FROM_DAY = 2            # с третьего дня партии (день старта — 0): в первые дни скидка всегда меньше

PLAN = None                  # app: (id магазина) → сохранённый расчёт «Планирования»
PLAN_SLOT = None             # app: (сейчас) → последнее время расчёта по расписанию, «ГГГГ-ММ-ДД ЧЧ:ММ»
_lock = threading.RLock()
_wake = threading.Event()
STATUS = {"ok": None, "error": None, "at": None}

DEFAULTS = {"token": "", "proxy": "", "api_url": "", "bot": "", "chat": None, "chat_name": "",
            "time": "08:00", "ads": True, "summary": True}
KEYS = {"keyboard": [[{"text": "Сводка"}, {"text": "Партии"}, {"text": "Товары"}]],
        "resize_keyboard": True, "is_persistent": True}


class TgError(Exception):
    def __init__(self, msg, code=None, retry=None):
        super().__init__(msg)
        self.code, self.retry = code, retry


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)


# ------------------------------------------------------------------ настройки и состояние
def _cfg_path():
    return os.path.join(ST.DATA, "telegram.json")


def _state_path():
    return os.path.join(ST.DATA, "telegram_state.json")


def cfg():
    with _lock:
        return dict(DEFAULTS, **ST._read(_cfg_path(), {}))


def _save_cfg(c):
    with _lock:
        ST._write(_cfg_path(), c)
        try:
            os.chmod(_cfg_path(), 0o600)
        except OSError:
            pass


def state():
    with _lock:
        return dict({"offset": 0, "shown": {}, "outbox": [], "summary": None, "code": None},
                    **ST._read(_state_path(), {}))


def change(**kw):
    """Записать поля состояния, не трогая остальные (пишут два потока)."""
    with _lock:
        s = state()
        s.update(kw)
        ST._write(_state_path(), s)
        return s


# ------------------------------------------------------------------ Telegram
def _opener(proxy):
    hs = [urllib.request.HTTPSHandler(context=tls.context())]
    if proxy:
        hs.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*hs)


def call(method, body=None, c=None, timeout=20):
    """Запрос к Telegram → result. Токен и пароль прокси в текст ошибки не попадают."""
    c = c or cfg()
    url = f"{c['api_url'] or API}/bot{c['token'] or '0:0'}/{method}"
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with _opener(c["proxy"]).open(req, timeout=timeout) as r:
            js = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            js = json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            js = None
        if not isinstance(js, dict) or "description" not in js:
            raise TgError(f"вместо Telegram ответил кто-то другой (код {e.code}) — проверьте прокси или адрес посредника")
    except (OSError, ValueError) as e:
        why = "сертификат не прошёл проверку" if tls.is_cert_error(e) else \
            "нет ответа" if "timed out" in str(e) else "соединение не установлено"
        raise TgError(f"сервер не достучался до Telegram: {why}" + ("" if c["proxy"] or c["api_url"] else
                      ". В России Telegram может быть закрыт — впишите прокси или адрес посредника"))
    if not js.get("ok"):
        code = js.get("error_code")
        ru = {401: "неверный токен", 404: "неверный токен", 403: "бот заблокирован в Telegram",
              409: "с этим токеном уже работает другая программа"}
        raise TgError(ru.get(code) or f"Telegram: {js.get('description')}", code,
                      (js.get("parameters") or {}).get("retry_after"))
    return js.get("result")


def _note(err=None):
    STATUS.update(ok=err is None, error=err and str(err), at=now().strftime("%Y-%m-%d %H:%M"))


def split(text):
    """Длинное сообщение — на части по абзацам, иначе по строкам (теги в тексте не выходят за строку)."""
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > LIMIT:
            cut = cur.rfind("\n\n")
            head, tail = (cur[:cut], cur[cut + 2:]) if cut > LIMIT // 2 else (cur, "")
            out.append(head)
            cur = f"{tail}\n{line}" if tail else line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return [x.strip() for x in out + [cur] if x.strip()]


def _message(chat, text, kb=None, silent=False):
    b = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_notification": silent,
         "link_preview_options": {"is_disabled": True}}
    return dict(b, reply_markup=kb) if kb else b


def say(text, kb=KEYS):
    """Ответ сразу (нажали кнопку)."""
    c = cfg()
    for part in split(text):
        call("sendMessage", _message(c["chat"], part, kb), c)


def _queue(s, text, kb=None):
    h = now().hour
    silent = h >= QUIET[0] or h < QUIET[1]
    parts = split(text)
    s["outbox"] += [{"text": p, "kb": kb if i == len(parts) - 1 else None, "silent": silent, "at": time.time()}
                    for i, p in enumerate(parts)]


def flush():
    """Отправить очередь по порядку. Нет связи — остаётся до следующей минуты."""
    c = cfg()
    if not (c["token"] and c["chat"]):
        return
    while True:
        box = state()["outbox"]
        if not box:
            return
        m = box[0]
        if time.time() - m["at"] < KEEP:
            try:
                call("sendMessage", _message(c["chat"], m["text"], m["kb"], m["silent"]), c)
                _note()
            except TgError as e:
                _note(e)
                if e.code != 400:             # 400 — само сообщение не принято: повтор не поможет, остальные не держим
                    return
                print(f"Telegram: сообщение не принято — {e}", flush=True)
        with _lock:
            s = state()
            if m in s["outbox"]:
                s["outbox"].remove(m)
                change(outbox=s["outbox"])


# ------------------------------------------------------------------ откуда данные
def shops():
    """Магазины сводки: настоящие; только если их нет — демо."""
    ps = ST.load_profiles()["profiles"]
    return [p for p in ps if not p.get("demo")] or ps


def alerts():
    """Действующие уведомления о рекламе всех магазинов: ({id: уведомление}, адрес «Статистики»)."""
    import demand as DM
    out, ui = {}, None
    for path in {adalerts.path_near(DM.db_path(p)) for p in shops()}:
        r = adalerts.load(path)
        ui = ui or r["ui_url"]
        out.update({str(a["id"]): a for a in r["alerts"] if a.get("id") and a.get("text")})
    return out, ui


def _aid(i):
    return hashlib.sha1(i.encode("utf-8")).hexdigest()[:16]          # в кнопке Telegram помещается 64 байта


def _dm(d):
    return f"{d[8:10]}.{d[5:7]}" if d else "?"


def _n(v):
    return f"{round(v or 0):,}".replace(",", " ")


e_ = html.escape


# ------------------------------------------------------------------ тексты
def discount_note(profile, group):
    """«Скидка не включилась»: с третьего дня партии скидка Озона на DISC_GAP п. п. ниже, чем у прошлых партий того же
    вида в тот же день (медиана, хотя бы 2 партии; дни распродаж не в счёт). → текст или None."""
    import demand as DM
    path = DM.db_path(profile)
    rules = DM.check_rules(profile.get("calc_rules") or {})
    c = None
    try:
        shop, _ = DM.pick_shop(path, profile)
        c = DM.connect(path)
        cur = c.execute("SELECT day_n, date_msk, ozon_disc_median FROM discount_curve WHERE shop = ? AND level = 'group' "
                        "AND group_key = ? AND units >= 10 AND ozon_disc_median IS NOT NULL ORDER BY day_n DESC LIMIT 1",
                        (shop, group)).fetchone()
        if not cur or cur[0] < DISC_FROM_DAY or cur[1] < (now().date() - timedelta(days=3)).isoformat():
            return None
        past = {}
        for g, d, v in c.execute(
                "SELECT x.group_key, x.date_msk, x.ozon_disc_median FROM discount_curve x JOIN discount_batch b ON "
                "b.shop = x.shop AND b.group_key = x.group_key JOIN discount_batch m ON m.shop = b.shop AND "
                "m.group_key = ? AND m.category = b.category AND b.start_date < m.start_date "
                "WHERE x.shop = ? AND x.level = 'group' AND x.units >= 10 AND x.ozon_disc_median IS NOT NULL AND "
                "x.day_n = ? ORDER BY b.start_date DESC", (group, shop, cur[0])):
            if not DM.sale_days(rules, d):
                past.setdefault(g, v)
        vals = sorted(list(past.values())[:4])
        if len(vals) < 2:
            return None
        k = len(vals) // 2
        base = vals[k] if len(vals) % 2 else (vals[k - 1] + vals[k]) / 2
        if base - cur[2] < DISC_GAP:
            return None
        return (f"скидка Озона {round(cur[2])}% ({_dm(cur[1])}), у прошлых партий в этот день ≈ {round(base)}% — "
                f"возможно, не включилась")
    except (DM.DemandError, sqlite3.Error):              # нет базы или таблиц старой «Статистики» — просто без строки
        return None
    finally:
        if c:
            c.close()


def plans():
    """[(магазин, расчёт магазина sp или None, весь сохранённый результат)]."""
    out = []
    for p in shops():
        r = PLAN(p["id"]) if PLAN else None
        out.append((p, (r or {}).get("shops", [None])[0], r or {}))
    return out


def _batches(sp):
    return [it for it in sp.get("items", []) if it["kind"] == "batch" and not it.get("tail_of")]


def _goods(sp):
    """Основные товары для Telegram — отмеченные «В планировании» и 10 самых продающихся из «Планирования» (там с 6.8.0
    все товары — в сообщение столько не помещается), без карт и флешек."""
    import planning as PL
    its = [it for it in sp.get("items", []) if it["kind"] == "card"
           and PL.top_kind(it.get("name")) not in PL.BATCH_KINDS]
    top = {it["key"] for it in sorted(its, key=lambda it: -(it.get("rate") or 0))[:10]}
    return [it for it in its if it.get("in_plan") or it["key"] in top]


def _end(it):
    if it.get("runout_at"):
        return f"{_dm(it['runout_at'])} к {it['runout_at'][11:16]}"
    return _dm(it["runout"]) if it.get("runout") else None


def _lag(it, v):
    for w in ("отстаёт", "опережает"):
        if any(x.startswith(f"{v['variant']} {w}") for x in it.get("lag") or []):
            return f" ({w})"
    return ""


def _vol_end(v):
    return "нет" if not v["have"] else _dm(v["runout"]) if v.get("runout") else "больше 4 мес."


def batch_text(it, full=False):
    head = f"<b>{e_(it['title'])}</b>: день {it['day']}"
    if it.get("sold_pct") is not None:
        head += f", продано {round(it['sold_pct'])}%"
    end = _end(it)
    if end and str(it.get("end_how") or "").startswith("продано"):       # «кончится» — по проценту проданного
        end += f" ({it['end_how']})"
    head += f", кончится ≈ {end}" if end else ", почти не продаётся" if it.get("slow") else ", конец не виден"
    out = [head]
    if full:
        out.append(f"Остаток {_n(it['stock']['now'])} шт, едет {_n(it['stock']['way'])}, "
                   f"продаётся {_n(it['rate'])} шт/день")
        for v in it["volumes"]:
            out.append(f"• {e_(v['variant'])}: {_vol_end(v)}, {_n(v['have'])} шт, {_n(v['rate'])} шт/день{_lag(it, v)}")
        out += [f"⚠️ {e_(x)}" for x in it.get("lag") or []]
    else:
        out.append(" · ".join(f"{e_(v['variant'])}: {_vol_end(v)}{_lag(it, v)}" for v in it["volumes"]))
        return "\n".join(out)                         # «отправить до» в сводке — в «Что сделать»
    nx = it.get("next")
    if nx and nx.get("date"):
        out.append(f"Следующая: {_dm(nx['date'])}" + (f", {_n(nx['qty'])} шт" if nx.get("qty") else ""))
    elif it.get("order_now"):
        out.append("Следующую отправить сейчас")
    elif it.get("order_by"):
        late = it["order_by"] < now().date().isoformat()
        out.append("Следующую отправить как можно скорее" if late else f"Следующую отправить до {_dm(it['order_by'])}")
    return "\n".join(out)


def good_text(it):
    st = it["stock"]
    s = f"• {e_(it['title'])}: {_n(st['now'])} шт"
    if st["total"] <= 0:
        s = f"• {e_(it['title'])}: товара нет"
    elif it.get("slow") or it["days_left"] is None:
        s += ", почти не продаётся"
    else:
        s += f", кончится {_dm(it['runout'])} ({round(it['days_left'])} дн.)"
    way = [x for x in it.get("inbound") or [] if x["qty"] > 0]
    dated = [x for x in way if x["date"]]
    if dated:
        s += f", едет {_n(sum(x['qty'] for x in dated))} шт, ближайшая {_dm(dated[0]['date'])}"
    elif way:
        s += f", едет {_n(sum(x['qty'] for x in way))} шт"
    return s


def _shop_head(p, sp, r):
    """Заголовок магазина с пометкой о данных; второй элемент — есть ли что показывать."""
    head = f"🏬 <b>{e_(p.get('name') or 'Магазин')}</b>"
    if not sp:
        return head + "\n«Планирование» ещё не посчитано", False
    if sp.get("error"):
        return head + f"\n⚠️ {e_(sp['error'])}", False
    if r.get("computed_at", "") < (PLAN_SLOT(now()) if PLAN_SLOT else ""):
        head += f"\n⚠️ Расчёт старый: {_dm(r['computed_at'])} {r['computed_at'][11:16]}"
    if sp.get("stale"):
        head += "\n⚠️ Остатки устарели" + (f": снимок {_dm(sp['stock_date'])}" if sp.get("stock_date") else "")
    return head, True


def batches_text():
    out = []
    for p, sp, r in plans():
        head, ok = _shop_head(p, sp, r)
        its = [batch_text(it, True) for it in _batches(sp)] if ok else []
        out.append("\n\n".join([head] + (its or (["Партий в продаже нет"] if ok else []))))
    return "\n\n".join(out) or "Магазинов нет"


def goods_text():
    out = []
    for p, sp, r in plans():
        head, ok = _shop_head(p, sp, r)
        its = [good_text(it) for it in sorted(_goods(sp), key=_soon)] if ok else []
        out.append("\n".join([head] + (its or (["Товаров в «Планировании» нет"] if ok else []))))
    return "\n\n".join(out) or "Магазинов нет"


def _soon(it):
    return it["days_left"] if it["days_left"] is not None else 9999


def summary_text():
    t = now()
    out = [f"☀️ <b>Сводка, {t.strftime('%d.%m')}</b>"]
    ads = list(alerts()[0].values())
    if ads:
        out.append("🔴 <b>Выросла реклама</b>\n" + "\n".join("• " + e_(a["text"].removeprefix("Реклама ")) for a in ads))
    for p, sp, r in plans():
        head, ok = _shop_head(p, sp, r)
        if not ok:
            out.append(head)
            continue
        block = [head]
        do = r.get("todo") or []
        if do:
            rows = [f"{'🔴' if x['status'] == 'red' else '🟡'} {e_(x['title'])}: {e_(x['text'])}" for x in do[:10]]
            if len(do) > 10:
                rows.append(f"и ещё {len(do) - 10} — в «Планировании»")
            block.append("<b>Что сделать</b>\n" + "\n".join(rows))
        else:
            block.append("Срочного нет")
        bs = _batches(sp)
        if bs:
            block.append("<b>Партии</b>\n" + "\n\n".join(batch_text(it) for it in bs))
        gs = sorted(_goods(sp), key=_soon)
        if gs:
            block.append("<b>Основные товары</b>\n" + "\n".join(good_text(it) for it in gs))
        chk = [f"• {e_(it['title'])}: {e_(n)}" for it in bs for n in [discount_note(p, it["group"])] if n]
        if chk:
            block.append("<b>Проверить</b>\n" + "\n".join(chk))
        out.append("\n\n".join(block))
    return "\n\n".join(out)


# ------------------------------------------------------------------ сами присылаем
def ads_tick():
    """Новые уведомления о рекламе (или расход вырос в RENOTIFY_GROWTH раза) — в очередь."""
    if not cfg()["ads"]:
        return
    cur, ui = alerts()
    with _lock:
        s = state()
        old = (now().date() - timedelta(days=3)).isoformat()
        shown = {k: v for k, v in s["shown"].items() if v[1] >= old}
        for i, a in cur.items():
            exp, was = float(a.get("expense") or 0), shown.get(i)
            if was and not (was[0] > 0 and exp >= was[0] * RENOTIFY_GROWTH):
                continue
            kb = [[{"text": "Понятно, скрыть везде", "callback_data": "ad:" + _aid(i)}]]
            if str(ui or "").startswith("https://"):
                kb.append([{"text": "Открыть «Статистику»", "url": ui}])
            _queue(s, "🔴 " + e_(a["text"]), {"inline_keyboard": kb})
            shown[i] = [exp, a["date"]]
        if shown != s["shown"]:
            change(shown=shown, outbox=s["outbox"])


def summary_due(t, c, s):
    """Пора ли прислать сводку: время наступило, сегодня ещё не было, «Планирование» уже посчитано."""
    day = t.strftime("%Y-%m-%d")
    if not c["summary"] or s["summary"] == day:
        return False
    late = (t - datetime.strptime(f"{day} {c['time']}", "%Y-%m-%d %H:%M")).total_seconds() / 60
    if late < 0 or late > LATE * 60:
        return False
    slot = PLAN_SLOT(t) if PLAN_SLOT else ""
    ready = all(r.get("computed_at", "") >= slot for _, _, r in plans())
    return ready or late >= WAIT_PLAN


def summary_tick():
    t = now()
    if summary_due(t, cfg(), state()):
        text = summary_text()
        with _lock:
            s = state()
            _queue(s, text, KEYS)
            change(summary=t.strftime("%Y-%m-%d"), outbox=s["outbox"])


def tick():
    c = cfg()
    if not (c["token"] and c["chat"]):
        return
    for fn in (ads_tick, summary_tick, flush):       # сбой сводки не должен задержать рекламу и очередь
        try:
            fn()
        except Exception:
            traceback.print_exc()


# ------------------------------------------------------------------ что пишут боту
HELP = ("Готово. Буду присылать резкий рост расхода на рекламу и утреннюю сводку. Кнопки внизу покажут всё в любой "
        "момент.")


def _dismiss(q, c):
    import demand as DM
    import pricing as PC
    h, txt = q["data"][3:], "Скрыто во всех программах"
    ids = [i for i in alerts()[0] if _aid(i) == h]
    if ids:
        try:
            PC._stat("/api/alerts/dismiss", {"ids": ids})
        except DM.DemandError as e:
            call("answerCallbackQuery", {"callback_query_id": q["id"], "text": f"Не скрыто: {e}"[:190],
                                         "show_alert": True}, c)
            return
    else:
        txt = "Уже скрыто"
    call("answerCallbackQuery", {"callback_query_id": q["id"], "text": txt}, c)
    m = q.get("message") or {}
    if m.get("message_id"):
        call("editMessageReplyMarkup", {"chat_id": c["chat"], "message_id": m["message_id"]}, c)


def handle(u):
    """Одно сообщение или нажатие. Чужим не отвечаем совсем."""
    c = cfg()
    q = u.get("callback_query")
    if q:
        if c["chat"] and (q.get("from") or {}).get("id") == c["chat"] and str(q.get("data") or "").startswith("ad:"):
            _dismiss(q, c)
        return
    m = u.get("message") or {}
    chat, text = m.get("chat") or {}, str(m.get("text") or "").strip()
    if chat.get("type") != "private":
        return
    code = state()["code"]
    if text.startswith("/start ") and code and time.time() < code["till"] \
            and secrets.compare_digest(text[7:].strip().encode(), code["code"].encode()):
        with _lock:
            c = cfg()
            c.update(chat=chat["id"], chat_name=" ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])))
            _save_cfg(c)
            change(code=None, outbox=[])
        say(HELP)
        return
    if not c["chat"] or chat.get("id") != c["chat"]:
        return
    w = text.lower()
    if "парти" in w or w.startswith("/batches"):
        say(batches_text())
    elif "товар" in w or w.startswith("/goods"):
        say(goods_text())
    elif "сводк" in w or w.startswith("/summary"):
        say(summary_text())
    else:
        say("Нажмите кнопку внизу: «Сводка», «Партии» или «Товары».")


def poll():
    """Один запрос getUpdates и ответы на него."""
    c = cfg()
    ups = call("getUpdates", {"offset": state()["offset"], "timeout": POLL,
                              "allowed_updates": ["message", "callback_query"]}, c, timeout=POLL + 15)
    if cfg()["token"] != c["token"]:                 # пока ждали, вписали другого бота
        return
    _note()
    for u in ups or []:
        change(offset=u["update_id"] + 1)            # сначала отметить: сообщение с ошибкой не должно повторяться вечно
        try:
            handle(u)
        except TgError as e:
            _note(e)
        except Exception:
            traceback.print_exc()


def _poll_loop():
    wait = 5
    while not W.SHUTTING_DOWN.is_set():
        if not cfg()["token"]:
            _wake.wait(TICK)
            _wake.clear()
            continue
        try:
            poll()
            wait = 5
        except Exception as e:
            if isinstance(e, TgError):
                _note(e)
                wait = max(wait, e.retry or 0)
            else:
                traceback.print_exc()
            _wake.wait(wait)                         # сохранили настройки — пробуем сразу
            _wake.clear()
            wait = min(300, wait * 2)


def start_watch():
    def loop():
        time.sleep(10)
        while not W.SHUTTING_DOWN.is_set():
            tick()
            W.SHUTTING_DOWN.wait(TICK)
    threading.Thread(target=loop, daemon=True, name="telegram-tick").start()
    threading.Thread(target=_poll_loop, daemon=True, name="telegram-poll").start()


# ------------------------------------------------------------------ «Настройки»
def _mask(proxy):
    return re.sub(r"//[^/@]*@", "//***@", proxy)


def public():
    """Для страницы: без токена и без пароля прокси."""
    c = cfg()
    code = state()["code"]
    link = None
    if c["bot"] and code and time.time() < code["till"]:
        link = f"https://t.me/{c['bot']}?start={code['code']}"
    return {"token_set": bool(c["token"]), "bot": c["bot"], "proxy": _mask(c["proxy"]), "api_url": c["api_url"],
            "linked": bool(c["chat"]), "chat_name": c["chat_name"], "time": c["time"], "ads": c["ads"],
            "summary": c["summary"], "link": link, "status": dict(STATUS)}


def _check_url(v, what, schemes):
    v = str(v or "").strip().rstrip("/")
    if not v:
        return ""
    if v.lower().startswith("socks"):
        raise OzonError("Нужен HTTP-прокси (http://…), SOCKS программа не умеет")
    try:
        u = urllib.parse.urlparse(v)
        ok = u.scheme in schemes and u.hostname and (u.port or True)
    except ValueError:
        ok = False
    if not ok:
        raise OzonError(f"{what}: адрес должен начинаться с {schemes[0]}://")
    return v


def api_get(_):
    return public()


def api_save(b):
    """Сохранить; пустой токен — прежний. Новый токен проверяется у Telegram, другой бот — привязать заново."""
    token = str(b.get("token") or "").strip()
    if token and not re.fullmatch(r"\d+:[\w-]{30,}", token):
        raise OzonError("Это не похоже на токен. BotFather присылает его в виде 123456789:AA…")
    try:
        t = datetime.strptime(str(b.get("time") or DEFAULTS["time"]), "%H:%M").strftime("%H:%M")
    except ValueError:
        raise OzonError("Время сводки — в виде 08:00")
    with _lock:
        c = cfg()
        if b.get("proxy") != _mask(c["proxy"]):       # пароль на странице скрыт звёздочками — не затереть им настоящий
            c["proxy"] = _check_url(b.get("proxy"), "Прокси", ("http", "https"))
        c["api_url"] = _check_url(b.get("api_url"), "Посредник", ("https",))
        c.update(time=t, ads=bool(b.get("ads")), summary=bool(b.get("summary")))
        if token and token != c["token"]:
            c.update(token=token, bot="", chat=None, chat_name="")
            change(offset=0, outbox=[], code=None)
        _save_cfg(c)
    if c["token"]:
        try:
            me = call("getMe", c=c)
            call("deleteWebhook", c=c)               # иначе Telegram не отдаёт сообщения программе
            with _lock:
                c = cfg()
                c["bot"] = me.get("username") or ""
                _save_cfg(c)
            _note()
        except TgError as e:
            _note(e)
    _wake.set()
    return public()


def api_check(b):
    """Видит ли сервер Telegram — можно и без токена; прокси и посредник — вписанные на странице, ещё не сохранённые."""
    c = cfg()
    if b.get("proxy") is not None and b["proxy"] != _mask(c["proxy"]):
        c["proxy"] = _check_url(b["proxy"], "Прокси", ("http", "https"))
    if b.get("api_url") is not None:
        c["api_url"] = _check_url(b["api_url"], "Посредник", ("https",))
    try:
        call("getMe", c=c)
        _note()
    except TgError as e:
        if c["token"] or e.code not in (401, 404):
            _note(e)
            raise OzonError(str(e)[:1].upper() + str(e)[1:])
    return dict(public(), reachable=True)


def api_link(b):
    if not cfg()["bot"]:
        raise OzonError("Сначала сохраните токен — и чтобы сервер увидел Telegram")
    change(code={"code": secrets.token_urlsafe(12), "till": time.time() + CODE_TTL})
    return public()


def api_unlink(b):
    with _lock:
        _save_cfg(dict(cfg(), chat=None, chat_name=""))
        change(outbox=[], code=None)
    return public()


def api_test(b):
    """Прислать сводку сейчас."""
    if not cfg()["chat"]:
        raise OzonError("Бот ещё не привязан к вашему Telegram")
    try:
        say(summary_text())
        _note()
    except TgError as e:
        _note(e)
        raise OzonError(str(e)[:1].upper() + str(e)[1:])
    return public()
