"""Вкладка «Цены»: какие цены поставить объёмам партии (и любым другим товарам), чтобы остаток разошёлся к дате.

Нужный темп = остаток / оставшееся время; цена меняется на отношение темпов в степени чувствительности спроса.
Время считается «средними сутками спроса» (ночью заказов в 5–10 раз меньше). Данные — только база «Статистики Ozon»
(чтение); свежие она собирает по просьбе (`ask_fresh` → её /api/fresh). Цены в Озоне программа НЕ меняет — только совет.
Правила и откуда числа — docs/Правила_расчёта_Поставки.md, раздел «Цены».
"""
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import demand as DM
import newbatch as NB
import planning as PL
import progress as PR
import storage as ST
from ozon_api import OzonError

# Доля суточных заказов по часам МСК, 0..23 (7сд, 20–21.12.2026, сглажено). Сумма = 1.
PROFILE = [.025, .014, .008, .006, .004, .007, .016, .026, .035, .044, .050, .053,
           .057, .059, .061, .066, .065, .060, .060, .066, .070, .061, .049, .038]
# Доля покупателя («платит» / цена продавца) по дням партии карт памяти. День 3 — с 11:00, остальные — с 10:00.
SIGMA_BY_DAY = {1: .47, 2: .47, 3: .32, 4: .34, 5: .375, 6: .415, 7: .45}
A = 5.0                       # вес прошлого прогноза в заказах
EARLY_H = 6                   # столько часов после изменения цены реакция спроса ещё не вся (вес — price_early_weight)
TRIED_DAYS, TRIED_MIN, TRIED_K = 5, 10, 60   # цена уже стояла: за сколько дней, от скольких заказов, вес модели в заказах
RET_H, RET_MIN_H, RET_CAP = 72, 40, .5       # приток в остаток: окно и наименьшее окно, часов; не больше доли продаж
FIRST_RATE = 420.0            # темп новой партии, шт/сутки, пока своих заказов нет
MAX_DOWN, MAX_UP, DEADBAND = .85, 1.10, .03
DAY_DOWN, DAY_UP = .75, 1.20  # за сутки суммарно
EPS, B = 1.5, 3.5             # чувствительность: общий спрос партии, переход между объёмами
MIN_AHEAD_H = 6               # дату ближе не принимаем
LATE_H = 6                    # «не успевает» (жёлтым): закончится позже срока больше чем на столько часов
WAIT_H, WAIT_ORDERS = 3, 40   # после изменения цен новые не советуем: столько дневных часов и розничных заказов
STALE_H = 1                   # остатки старше — расчёт предварительный
CHAIN_DAYS = 7
HORIZON = 60                  # дней вперёд считаем, когда закончится остаток
# другие товары (6.9.0): не партии — пополняются, продаются реже
GOODS_RATE_DAYS = 30          # темп, с которого начинается расчёт, — по продажам за столько дней
GOODS_END_DAYS = 30           # дата, если остатка без изменения цен хватит дольше, чем считаем
# по истории Discon 12.2025–12.2026 (регистраторы, геймпады, камеры): день к дню ±50% — обычный шум, шаг 3–7% в продажах
# не виден, крупный виден в первые сутки, перетока между вариантами группы не видно
GOODS_SMOOTH_DAYS = 3         # прошлый темп весит столько дней продаж: один день его не переворачивает
GOODS_WAIT_H = 28             # после изменения цен ждём столько дневных часов (2 дня)
SMALL_STEP, BIG_UP = .07, .12
KINDS = (("registrator", r"регистратор"), ("gamepad", r"геймпад|джойстик|gamepad"), ("camera", r"камер"))
DIRS = ("any", "up", "down")  # что можно делать с ценой товара: любое, только поднимать, только снижать


# ------------------------------------------------------------------ расчёт
def sigma_plan(t, start):
    """Ожидаемая доля покупателя в момент t; с 7-го дня — постоянная. start None — скидка не меняется."""
    if start is None:
        return 1.0
    day = (t.date() - start.date()).days + 1
    if day >= 3 and t.hour < (11 if day == 3 else 10):
        day -= 1
    return SIGMA_BY_DAY[min(max(day, 1), 7)]


def effective_days(t0, t1, start=None, eps=EPS):
    """Сколько «средних суток спроса» между t0 и t1."""
    total, t, s0 = 0.0, t0, sigma_plan(t0, start)
    while t < t1:
        nxt = min(t1, t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        total += PROFILE[t.hour] * (nxt - t).total_seconds() / 3600 * (sigma_plan(t, start) / s0) ** -eps
        t = nxt
    return total


def estimate_rate(n, exposure, prior, a=A):
    """Темп, шт в средние сутки: заказы окна, сглаженные прошлым прогнозом (мало заказов — ближе к прогнозу)."""
    return (n + a) / (exposure + a / prior)


def solve(items, eps=EPS, b=B):
    """Множители цен {id: m}. items: id, rate, need, lo, hi; lo = hi = 1 — цена закреплена."""
    q0, idx, m = sum(i["rate"] for i in items), 1.0, {}
    for _ in range(500):
        m = {i["id"]: min(max((max(i["need"], .01) / i["rate"]) ** (-1 / b) * idx ** (1 - eps / b), i["lo"]), i["hi"])
             for i in items}
        new = sum(i["rate"] / q0 * m[i["id"]] ** -b for i in items) ** (-1 / b)
        if abs(new - idx) < 1e-10:
            break
        idx = new
    return m


def forecast(items, m, eps=EPS, b=B):
    """Темп каждого объёма, если умножить цены на m (покупатели переходят между объёмами)."""
    q0 = sum(i["rate"] for i in items)
    idx = sum(i["rate"] / q0 * m[i["id"]] ** -b for i in items) ** (-1 / b)
    return {i["id"]: i["rate"] * m[i["id"]] ** -b * idx ** (b - eps) for i in items}


def round_price(p):
    """Ближайшая цена с окончанием 49 или 99."""
    return int(math.floor((p + 1) / 50 + .5)) * 50 - 1


def horizon(now, ends):
    """Сколько дней вперёд считать: 60, а если дата окончания дальше — ещё месяц после неё."""
    return max([HORIZON] + [(e - now).days + 30 for e in ends])


def finish_date(now, start, stock, rate, eps=EPS, back=0, days=HORIZON):
    """Когда разойдётся stock при темпе rate (точность 1 час); дольше days суток — None. back — приток, шт в сутки."""
    t, left = now, stock
    while left > 0:
        if t >= now + timedelta(days=days):
            return None
        left -= rate * effective_days(t, t + timedelta(hours=1), start, eps) \
            * (sigma_plan(t, start) / sigma_plan(now, start)) ** -eps - back / 24
        t += timedelta(hours=1)
    return t


def limits_of(r, down=MAX_DOWN, up=MAX_UP):
    """Наименьший и наибольший множитель цены объёма и какой предел их задаёт: step — шаг за раз, day — за сутки,
    wait — цены партии недавно меняли, pmin/pmax — ваш предел, себестоимость или акция."""
    lo, hi = (DAY_DOWN, DAY_UP) if r.get("wide") else (down, up)
    lo_why = hi_why = "step"
    if r.get("price24") and not r.get("noday"):      # за сутки суммарно не больше −25% / +20%
        d_lo, d_hi = DAY_DOWN * r["price24"] / r["price"], DAY_UP * r["price24"] / r["price"]
        if d_lo > lo - 1e-9:
            lo, lo_why = min(1.0, d_lo), "day"
        if d_hi < hi + 1e-9:
            hi, hi_why = max(1.0, d_hi), "day"
    if (r.get("pmin") or 0) / r["price"] > lo:
        lo, lo_why = r["pmin"] / r["price"], "pmin"
    if (r.get("pmax") or 1e9) / r["price"] < hi:
        hi, hi_why = r["pmax"] / r["price"], "pmax"
    if r.get("keep_dir") == "up" and lo < 1:
        lo, lo_why = 1.0, "only"
    if r.get("keep_dir") == "down" and hi > 1:
        hi, hi_why = 1.0, "only"
    if r.get("idle"):
        return 1.0, 1.0, "idle", "idle"
    if r.get("wait"):
        return 1.0, 1.0, "wait", "wait"
    if r.get("fixed"):
        lo = hi = 1.0
    return lo, max(hi, lo), lo_why, hi_why


def priced(items, m, eps=EPS, b=B):
    """Множители → цены с окончанием 49/99 в пределах объёма и темп по этим ценам (пишет new, m, forecast)."""
    real = {}
    for i in items:
        new = round_price(i["price"] * m[i["id"]])
        still = i.get("fixed") or i.get("wait") or i.get("idle")
        if still or (abs(new / i["price"] - 1) < DEADBAND and i["lo"] <= 1):
            new = i["price"]
        while new < (i.get("pmin") or 0) and not still:
            new += 50
        while new > (i.get("pmax") or 1e9) and not still:
            new -= 50
        d = i.get("keep_dir")             # округление не должно увести цену в запрещённую сторону
        if (d == "up" and new < i["price"] and not (i.get("pmax") or 1e9) < i["price"]) or \
                (d == "down" and new > i["price"] and not (i.get("pmin") or 0) > i["price"]):
            new = i["price"]
        i["m"], i["new"], real[i["id"]] = m[i["id"]], new, new / i["price"]
    f = forecast(items, real, eps, b)
    for i in items:
        i["forecast"] = i["model"] = f[i["id"]]
        t = next((x for x in i.get("tried") or [] if abs(x["price"] / i["new"] - 1) <= .01), None)
        i["was"] = t if t and i["new"] != i["price"] else None
        if i["was"]:                             # эту цену уже пробовали — факт примешивается, но не больше половины
            w = min(.5, t["n"] / (t["n"] + TRIED_K))
            i["forecast"] = w * t["rate"] + (1 - w) * i["model"]
    return items


def plan(rows, now, start, batch_end, leftover=0, eps=EPS, b=B, down=MAX_DOWN, up=MAX_UP):
    """rows: id, price, stock, rate; необязательно: end, offset_h, leftover, opt, fixed, pmin, pmax, wide, noday,
    wait, price24, back (возвращается в продажу, шт в сутки), tried (темп при уже стоявших ценах)."""
    stock = sum(r["stock"] for r in rows) or 1
    items = []
    for r in rows:
        end = r.get("end") or batch_end + timedelta(hours=r.get("offset_h") or 0)
        days = effective_days(now, end, start, eps)
        own = r.get("leftover")
        to_sell = max(r["stock"] - (leftover * r["stock"] / stock if own is None else own), 0)
        back = (r.get("back") or 0) * max(0, (end - now).total_seconds()) / 86400
        need = max((to_sell + back) / days - (r.get("opt") or 0), 0) if days > 0 else 0
        lo, hi, lo_why, hi_why = limits_of(r, down, up)
        items.append(dict(r, end=end, days=days, to_sell=to_sell, need=need, lo=lo, hi=hi, lo_why=lo_why,
                          hi_why=hi_why, step=(1 - (DAY_DOWN if r.get("wide") else down),
                                               (DAY_UP if r.get("wide") else up) - 1)))
    priced(items, solve(items, eps, b), eps, b)
    far = horizon(now, [i["end"] for i in items])
    for i in items:
        i["finish"] = finish_date(now, start, i["to_sell"], i["forecast"] + (i.get("opt") or 0), eps, i.get("back") or 0, far)
    return items


def sell(items, now, start, target, eps=EPS, until=None):
    """Продажи партии по часам по ценам new и темпам forecast, пока всего не останется target штук (или до until).
    → (когда осталось target | None, выручка, остаток в конце)."""
    left = {i["id"]: float(i["stock"]) for i in items}
    t, rev, total = now, 0.0, sum(left.values())
    stop = until or now + timedelta(days=horizon(now, [i["end"] for i in items if isinstance(i.get("end"), datetime)]))
    while total > target + .5 and t < stop:
        nxt = min(stop, t + timedelta(hours=1))
        k = effective_days(t, nxt, start, eps) * (sigma_plan(t, start) / sigma_plan(now, start)) ** -eps
        for i in items:
            left[i["id"]] += (i.get("back") or 0) * (nxt - t).total_seconds() / 86400
            q = min(left[i["id"]], (i["forecast"] + (i.get("opt") or 0)) * k)
            left[i["id"]] -= q
            rev += q * i["new"]
        total, t = sum(left.values()), nxt
    return (t if total <= target + .5 else None), rev, total


def keep_stock(items):
    """Сколько всего штук остаётся на складе, когда задача выполнена."""
    return sum(i["stock"] - i["to_sell"] for i in items)


def reach_date(rows, now, start, fast_at, kw, max_days=45):
    """Ближайшая дата конца партии, к которой по совету для этой даты остаётся допустимый остаток (точность — час)."""
    def ok(e):
        it = plan(rows, now, start, e, **kw)
        at = sell(it, now, start, keep_stock(it), kw["eps"])[0]
        return at is not None and at <= e
    base = max(fast_at, now + timedelta(hours=MIN_AHEAD_H)).replace(minute=0, second=0, microsecond=0)
    lo, hi = 0, 1
    while hi <= max_days * 24 and not ok(base + timedelta(hours=hi)):
        lo, hi = hi, hi * 2
    if hi > max_days * 24:
        return None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if ok(base + timedelta(hours=mid)) else (mid, hi)
    return base + timedelta(hours=hi)


# ------------------------------------------------------------------ настройки партий (дата, остаток, объёмы)
_lock = threading.Lock()


def _file(pid):
    return os.path.join(ST.DATA, "prices", f"{pid}.json")


def load_set(pid, key):
    with _lock:
        return (ST._read(_file(pid), {}) or {}).get(key) or {}


def _dt(v, what="Дата"):
    try:
        return datetime.fromisoformat(str(v).replace(" ", "T")[:16])
    except ValueError:
        raise DM.DemandError(f"{what}: нужны день и время")


def _numf(v, what, lo=0, hi=1e9):
    if v in (None, ""):
        return None
    try:
        x = float(str(v).replace(",", ".").replace(" ", "").replace("\u00a0", ""))
    except ValueError:
        x = float("nan")
    if not lo <= x <= hi:
        raise DM.DemandError(f"{what}: нужно число от {PL._num(float(lo))}" + (f" до {PL._num(float(hi))}" if hi < 1e9 else ""))
    return x


def _ahead(t, now, what):
    if t < now + timedelta(hours=MIN_AHEAD_H):
        raise DM.DemandError(f"{what}: не раньше чем через {MIN_AHEAD_H} часов от текущего времени")
    return t.strftime("%Y-%m-%d %H:%M")


MODES = ("batch", "offset", "own", "fixed")


def save_set(pid, key, patch, now, batch_end=None):
    """patch: end, leftover, g (доля цены после удержаний, %), min_profit, items: {sku: {mode, offset_h, end, leftover,
    pmin, pmax, cost, wide}}. Пустое значение — снова по умолчанию. Проверка — до записи. batch_end — действующий конец."""
    with _lock:
        allp = ST._read(_file(pid), {}) or {}
        s = json.loads(json.dumps(allp.get(key) or {}))
        if "dir" in patch:
            if patch["dir"] not in DIRS:
                raise DM.DemandError("Неизвестное правило для цены")
            s["dir"] = patch["dir"]
        if "use_back" in patch:
            s["use_back"] = bool(patch["use_back"])
        for k, what, hi in (("back", "Возвращается в сутки", 1e5), ("leftover", "Допустимый остаток", 1e6), ("g", "Доля цены после удержаний", 100),
                            ("min_profit", "Минимальная прибыль", 1e6)):
            if k in patch:
                s[k] = _numf(patch[k], what, 0, hi)
        if s.get("g") == 0:
            raise DM.DemandError("Доля цены после удержаний: больше 0")
        if patch.get("nowait") or ("end" in patch and (patch["end"] or "")[:16].replace("T", " ") != (s.get("end") or "")):
            s["nowait_at"] = _f(now)             # новая дата или «Посчитать сейчас» — недавнее изменение цен не ждём
        if "end" in patch:
            s["end"] = _ahead(_dt(patch["end"], "Конец партии"), now, "Конец партии") if patch["end"] else None
        end = _dt(s["end"]) if s.get("end") else batch_end
        for sku, x in (patch.get("items") or {}).items():
            it = s.setdefault("items", {}).setdefault(str(sku), {})
            for k, what in (("leftover", "Допустимый остаток"), ("pmin", "Минимальная цена"),
                            ("pmax", "Максимальная цена"), ("cost", "Себестоимость")):
                if k in x:
                    it[k] = _numf(x[k], what)
            if it.get("pmin") and it.get("pmax") and it["pmin"] > it["pmax"]:
                raise DM.DemandError("Минимальная цена больше максимальной")
            for k in ("wide", "noday"):
                if k in x:
                    it[k] = bool(x[k])
            if "mode" in x:
                if x["mode"] not in MODES:
                    raise DM.DemandError("Неизвестный режим даты")
                it["mode"] = x["mode"]
            if "offset_h" in x:
                it["offset_h"] = _numf(x["offset_h"], "Сдвиг, часов", -720, 720) or 0
            if "end" in x:
                it["end"] = _ahead(_dt(x["end"], "Дата объёма"), now, "Дата объёма") if x["end"] else None
            if it.get("mode") == "own" and not it.get("end"):
                raise DM.DemandError("Укажите свою дату объёма")
            if it.get("mode") == "offset" and end:
                _ahead(end + timedelta(hours=it.get("offset_h") or 0), now, "Дата объёма со сдвигом")
        allp[key] = s
        ST._write(_file(pid), allp)
        return s


def auto_end(pid, key, start, days):
    """Дата окончания, пока своей нет: старт + days дней, 08:00 — одна на всю партию. Запоминается при первом расчёте
    (6.6.0); раньше каждое утро отодвигалась на «послезавтра», и программа поднимала цены. Сменили days — считается заново."""
    with _lock:
        allp = ST._read(_file(pid), {}) or {}
        a = (allp.get(key) or {}).get("end_auto") or {}
        if a.get("days") != days:
            a = {"days": days, "end": _f(start.replace(hour=8, minute=0, second=0, microsecond=0) + timedelta(days=days))}
            allp.setdefault(key, {})["end_auto"] = a
            ST._write(_file(pid), allp)
    return _dt(a["end"])


def save_applied(pid, key, items, at):
    """Запомнить цены, поставленные кнопкой: расчёт учитывает их, не дожидаясь нового снимка."""
    done = {str(x["sku"]): {"from": float(x["from"]), "to": float(x["to"]), "at": _f(at), "seen": x["status"] == "ok"}
            for x in items if x.get("status") in ("ok", "pending") and x.get("from") and x["from"] != x["to"]}
    if done:
        with _lock:
            allp = ST._read(_file(pid), {}) or {}
            allp.setdefault(key, {}).setdefault("applied", {}).update(done)
            ST._write(_file(pid), allp)


# ------------------------------------------------------------------ данные из «Статистики Ozon»
def stock_now(c, shop, skus, last):
    """Остаток на сейчас: «доступно к продаже» из последнего снимка минус заказы после снимка.
    → ({sku: шт}, в пути, готовится к продаже, вычтено заказов, время снимка МСК | None)."""
    q = ",".join("?" * len(skus))
    ids = [int(x) for x in skus]
    stock, way, valid = {s: 0.0 for s in skus}, 0.0, 0.0
    for s, a, v, w in c.execute(
            f"SELECT sku, SUM(COALESCE(available, 0)), SUM(COALESCE(valid, 0)), SUM(COALESCE(transit, 0) + "
            f"COALESCE(requested, 0) + COALESCE(replenishment, 0)) FROM snap_stock_cluster WHERE shop = ? AND "
            f"date_msk = ? AND sku IN ({q}) GROUP BY sku", (shop, last, *ids)):
        stock[str(s)] = float(a or 0)
        valid += float(v or 0)
        way += float(w or 0)
    at = PL.data_times(c, shop, skus)[1] or datetime.fromisoformat(last)
    sold = 0.0
    for s, ts, n in c.execute(
            f"SELECT sku, created_at, quantity FROM hist_posting_item WHERE shop = ? AND scheme = 'FBO' AND date_msk >= ? "
            f"AND COALESCE(status, '') != 'cancelled' AND sku IN ({q})",
            (shop, PL._iso((at - timedelta(days=1)).date()), *ids)):
        t = PL._msk_dt(ts)
        if t and t >= at:
            take = min(stock.get(str(s), 0.0), float(n or 0))
            stock[str(s)] = stock.get(str(s), 0.0) - take
            sold += take
    return stock, way, valid, sold, at


def returns_flow(c, shop, skus, now):
    """Приток в остаток помимо поставок (отмены, невыкупы, возвраты) по журналу «Статистики» stock_log (2.6.0+):
    {rate: {sku: шт/сутки}, total, days, sold, drop, moved, capped} или None — журнала нет или он короче RET_MIN_H часов.
    Остаток здесь — «доступно» + «готовится к продаже» + между складами: переход между ними притоком не считается."""
    if not (_table(c, "stock_log", ("sku", "at", "available", "valid", "transit", "replenishment"))
            and "created_at" in DM._columns(c, "hist_posting_item")):
        return None
    q, ids = ",".join("?" * len(skus)), [int(s) for s in skus]
    since = PL._iso((now - timedelta(hours=RET_H + 24)).date())
    logs, orders, came = {}, {}, {}
    for sku, at, *v in c.execute(f"SELECT sku, at, available, valid, transit, replenishment FROM stock_log WHERE shop = ? "
                                 f"AND at >= ? AND sku IN ({q}) ORDER BY at", (shop, since, *ids)):
        t = PL._msk_dt(at)
        if t and now - timedelta(hours=RET_H) <= t <= now + timedelta(minutes=30):
            logs.setdefault(str(sku), []).append((t, *[float(x or 0) for x in v]))
    for sku, ts, qty in c.execute(
            f"SELECT i.sku, i.created_at, i.quantity FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND "
            f"p.posting_number = i.posting_number WHERE i.shop = ? AND i.scheme = 'FBO' AND i.date_msk >= ? AND i.sku IN ({q}) "
            f"AND COALESCE(i.status, '') <> 'cancelled' AND COALESCE(p.status, '') <> 'cancelled'", (shop, since, *ids)):
        orders.setdefault(str(sku), []).append((PL._msk_dt(ts), float(qty or 0)))
    if _table(c, "hist_supply_order", ("order_id", "supply_id", "accepted_at")) and \
            _table(c, "hist_supply_order_item", ("order_id", "supply_id", "sku", "qty_accepted", "qty_declared")):
        for sku, at, n in c.execute(
                f"SELECT i.sku, o.accepted_at, COALESCE(i.qty_accepted, i.qty_declared) FROM hist_supply_order_item i JOIN "
                f"hist_supply_order o ON o.shop = i.shop AND o.order_id = i.order_id AND o.supply_id = i.supply_id WHERE "
                f"i.shop = ? AND o.accepted_at >= ? AND i.sku IN ({q})", (shop, since, *ids)):
            came.setdefault(str(sku), []).append((PL._msk_dt(at), float(n or 0)))
    got, days, sold_all, drop, moved = {}, [], 0.0, 0.0, 0.0
    for s, xs in logs.items():
        (t0, a0, v0, w0, m0), (t1, a1, v1, w1, m1) = xs[0], xs[-1]
        if len(xs) < 3 or (t1 - t0).total_seconds() < RET_MIN_H * 3600:
            continue
        between = lambda rows: sum(n for t, n in rows or [] if t and t0 < t <= t1)      # noqa: E731
        sold, d = between(orders.get(s)), (t1 - t0).total_seconds() / 86400
        supply = max(between(came.get(s)), w0 - w1, 0)          # поставка, акта которой ещё нет, видна по «в пути»
        got[s] = ((a1 + v1 + m1) - (a0 + v0 + m0) + sold - supply, sold, d)
        days.append(d)
        sold_all, drop, moved = sold_all + sold, drop + a0 - a1, moved + (v0 + m0) - (v1 + m1)
    if not got:
        return None
    d = sum(days) / len(days)
    raw = max(0.0, sum(x[0] for x in got.values()) / d)
    total = min(raw, RET_CAP * sold_all / d)
    # по объёмам — свой приток, сглаженный общим (сутки «как у партии»); сумма — по партии
    own = {s: max(0.0, (b + total * n / max(sold_all, 1)) / (dd + 1)) for s, (b, n, dd) in got.items()}
    k = total / sum(own.values()) if sum(own.values()) > 0 else 0
    return {"rate": {s: v * k for s, v in own.items()}, "total": round(total), "days": round(d, 1), "sold": round(sold_all),
            "drop": round(drop), "moved": round(moved), "capped": raw > total + 1}


def tried_prices(orders, changes, s, price, t0, now):
    """Темп объёма при ценах, которые уже стояли за TRIED_DAYS дней: [{price, rate, n, at}]. Соседние цены тогда могли
    быть другими — поэтому в прогноз это входит только частью."""
    lo, out = max(t0, now - timedelta(days=TRIED_DAYS)), []
    cuts, p0 = [(t, n) for t, _o, n in changes], changes[0][1] if changes else price
    for (a, p), (z, _n) in zip([(lo, p0)] + cuts, cuts + [(now, None)]):
        a = max(a, lo)
        if a >= z or abs(p / price - 1) <= .01:
            continue
        n = sum(o["qty"] for o in orders if o["sku"] == s and a <= o["t"] < z and not o["bulk"] and not o["cancelled"])
        x = next((x for x in out if abs(x["price"] / p - 1) <= .01), None)
        if not x:
            x = {"price": p, "n": 0.0, "e": 0.0}
            out.append(x)
        x.update(n=x["n"] + n, e=x["e"] + effective_days(a, z), at=PL._hm(z))
    return [{"price": x["price"], "n": round(x["n"]), "rate": x["n"] / x["e"], "at": x["at"]}
            for x in out if x["n"] >= TRIED_MIN and x["e"] >= .15]


def group_data(c, shop, key):
    """Товары вкладки: группа «Статистики» или один товар без группы («sku:123»). Как NB._load_group."""
    if not str(key).startswith("sku:"):
        return NB._load_group(c, shop, key)
    s = str(key)[4:]
    if not s.isdigit():
        return None
    offers = {}
    if {"sku", "offer_id"} <= DM._columns(c, "dim_product"):
        offers = {s: o for o, in c.execute("SELECT MAX(offer_id) FROM dim_product WHERE shop = ? AND sku = ?",
                                          (shop, int(s))) if o}
    name = _names(c, shop).get(s)
    return {"skus": [s], "offers": offers, "orders": [(int(s), None, None, None, None, name)] if name else []}


def batch_skus(profile, key=None, clock=None):
    """Товары партии вкладки — чтобы «Статистика» обновила остатки только по ним (одним запросом)."""
    path = DM.db_path(profile)
    shop, _all = DM.pick_shop(path, profile)
    c = DM.connect(path)
    try:
        with NB.memo():
            last = PL.stock_dates(c, shop)
            bs = all_items(c, shop, profile, last, (clock or _msk_now()).date()) if last else []
            info = next((x for x in bs if x["key"] == key), bs[0] if bs else None)
            G = info and group_data(c, shop, info["key"])
            return [str(s) for s in G["skus"]] if G else []
    except sqlite3.Error:
        return []
    finally:
        c.close()


def _names(c, shop):
    """{sku: название}: карточка, иначе последний заказ."""
    out = {}
    if NB._has_table(c, "hist_posting_item"):
        out = {str(s): n for s, n in c.execute("SELECT sku, MAX(name) FROM hist_posting_item WHERE shop = ? GROUP BY sku", (shop,))}
    if {"sku", "name"} <= DM._columns(c, "dim_product"):
        out.update({str(s): n for s, n in c.execute(
            "SELECT sku, MAX(name) FROM dim_product WHERE shop = ? AND sku IS NOT NULL GROUP BY sku", (shop,)) if n})
    return out


def group_lines(c, shop, profile):
    """Линейка каждой группы для «Цен» (6.5.0): {группа: (линейка, угадана ли)}. Как в «Планировании» — выбор вручную
    («нет» — тоже выбор) и шаблон имени; остальные — по категории Озона, без неё — по названию: все товары группы —
    карты памяти, флешки или повербанки («Карта памяти 20.11.2026»). Товары других категорий пополняются, это не партии."""
    groups = {}
    for s, k in PL.sku_groups(c, shop).items():
        groups.setdefault(k, []).append(s)
    rules, manual, out = PL.line_rules(profile), profile.get("plan_lines") or {}, {}
    cats = names = None
    for k, skus in groups.items():
        line, guessed = PL.group_line(k, rules, manual), False
        if not line and k not in manual:
            if cats is None:
                cats, names = DM._cat_rows(c, shop), _names(c, shop)
            known = [PL.guess_line([cats[s]]) if s in cats else PL.guess_line([names[s]]) for s in skus
                     if s in cats or names.get(s)]
            line = known[0] if known and len(set(known)) == 1 else None
            guessed = bool(line)
        out[k] = (line, guessed)
    return out


def batches(c, shop, profile, last, today):
    """Партии с остатком: [{key, name, line, guessed, stock, way, sold3}] — сначала та, что больше продаётся."""
    groups = {}
    for s, k in PL.sku_groups(c, shop).items():
        groups.setdefault(k, []).append(s)
    lines = group_lines(c, shop, profile)
    title = {}
    if "group_name" in DM._columns(c, "sku_groups"):       # у ранних групп ключ — дата, имя — «Карта памяти 26.10.2026»
        title = {k: n for k, n in c.execute("SELECT group_key, MAX(group_name) FROM sku_groups WHERE shop = ? GROUP BY 1",
                                            (shop,)) if n}
    since, out = PL._iso(today - timedelta(days=3)), []
    for k, skus in groups.items():
        line, guessed = lines[k]
        if not line or len(skus) < 2:
            continue
        now_, way = PL.group_stock(c, shop, skus, last)
        if now_ > 0:
            out.append({"key": k, "name": title.get(k) or k, "line": line, "guessed": guessed,
                        "stock": round(sum(stock_now(c, shop, skus, last)[0].values())), "way": way,
                        "sold3": round(sum(PL.top_sales(c, shop, skus, since).values()))})
    return sorted(out, key=lambda x: (-x["sold3"], -x["stock"]))


def goods(c, shop, profile, last, today, taken):
    """Остальные товары с остатком (6.9.0): группы не из taken и товары без группы, сначала те, что больше продаются:
    [{key, name, line: "goods", stock, way, sold3}]."""
    if not _table(c, "snap_stock_cluster", ("sku", "date_msk", "available")):
        return []
    have = {str(s): (float(a or 0), float(w or 0)) for s, a, w in c.execute(
        "SELECT sku, SUM(COALESCE(available, 0) + COALESCE(valid, 0)), SUM(COALESCE(transit, 0) + COALESCE(requested, 0) "
        "+ COALESCE(replenishment, 0)) FROM snap_stock_cluster WHERE shop = ? AND date_msk = ? GROUP BY sku", (shop, last))}
    groups = PL.sku_groups(c, shop)
    members = {}
    for s in set(have) | set(groups):
        members.setdefault(groups.get(s) or f"sku:{s}", []).append(s)
    title = {}
    if "group_name" in DM._columns(c, "sku_groups"):
        title = {k: n for k, n in c.execute("SELECT group_key, MAX(group_name) FROM sku_groups WHERE shop = ? GROUP BY 1",
                                            (shop,)) if n}
    sold = PL.top_sales(c, shop, list(set(have) | set(groups)), PL._iso(today - timedelta(days=3)))
    names, out = _names(c, shop), []
    for k, skus in members.items():
        stock = sum(have.get(s, (0, 0))[0] for s in skus)
        if k in taken or stock <= 0:
            continue
        name = title.get(k) or (None if k.startswith("sku:") else k)
        if len(skus) == 1 or not name:           # один товар — его название понятнее имени группы
            name = names.get(skus[0]) or name or skus[0]
        out.append({"key": k, "name": name, "line": "goods", "guessed": False, "stock": round(stock),
                    "way": round(sum(have.get(s, (0, 0))[1] for s in skus)),
                    "sold3": round(sum(sold.get(s, 0) for s in skus))})
    return sorted(out, key=lambda x: (-x["sold3"], -x["stock"], x["name"]))


def all_items(c, shop, profile, last, today):
    """Всё, чьи цены можно регулировать: сначала партии, потом другие товары."""
    bs = batches(c, shop, profile, last, today)
    return bs + goods(c, shop, profile, last, today, {b["key"] for b in bs})


def goods_kind(cats, names, skus):
    """Вид другого товара по категории Озона, без неё — по названию: card/flash, registrator, gamepad, camera или None."""
    def match(text):
        return next((k for k, rx in KINDS if re.search(rx, str(text or "").lower())), None)

    kinds = {(match(cats[s]) or NB.kind_of(cats[s])) if cats.get(s) else (match(names.get(s)) or NB.kind_of(names.get(s)))
             for s in skus}
    return kinds.pop() if len(kinds) == 1 else None


def goods_eps(kind, rules):
    """(насколько спрос зависит от цены, насколько переходит между вариантами). Карты и флешки — как у партий; у
    остальных перетока не видно: варианты считаются по отдельности (b = eps)."""
    if kind in ("card", "flash"):
        return float(rules["price_eps"]), float(rules["price_b"])
    e = float(rules["price_eps_gamepad" if kind == "gamepad" else "price_eps_goods"])
    return e, e


def goods_prior(c, shop, skus, now, bulk):
    """Темп каждого товара за GOODS_RATE_DAYS дней (розница, шт в сутки). Дни без остатка не считаются: иначе товар,
    который недавно привезли, выглядел бы медленным. Без продаж — 1 шт за период, чтобы было с чем сравнивать.
    → ({sku: темп}, {sku: дни без остатка и продаж})."""
    since = (now - timedelta(days=GOODS_RATE_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    orders = load_orders(c, shop, skus, since, now, bulk)
    q = ",".join("?" * len(skus))
    days = {}
    for s, d, a in c.execute(f"SELECT sku, date_msk, SUM(COALESCE(available, 0)) FROM snap_stock_cluster WHERE shop = ? "
                             f"AND date_msk >= ? AND sku IN ({q}) GROUP BY sku, date_msk",
                             (shop, PL._iso(since.date()), *[int(s) for s in skus])):
        days.setdefault(str(s), {})[str(d)] = float(a or 0)
    out, empty = {}, {}
    for s in skus:
        mine = [o for o in orders if o["sku"] == s and not o["cancelled"] and not o["bulk"]]
        sale_days = {o["t"].date().isoformat() for o in mine}
        empty[s] = {d for d, a in (days.get(s) or {}).items() if a <= 0 and d not in sale_days}
        n = sum(o["qty"] for o in mine)
        out[s] = max(n, 1.0) / max(3.0, (now - since).total_seconds() / 86400 - len(empty[s]))
    return out, empty


def order_no(posting):
    """«15907061-0259-5» → «15907061-0259»: номер заказа — без последней части. Другой вид номера — как есть."""
    m = re.fullmatch(r"(\d+-\d+)-\d+", str(posting or ""))
    return m.group(1) if m else str(posting or "")


FOREIGN = ("беларус", "казахстан", "алмат", "астан", "армени", "узбек", "ташкент", "ереван", "минск")


def load_orders(c, shop, skus, since, until, bulk):
    """Заказы партии [{sku, t (МСК), qty, price, ratio, cancelled, bulk, near}] с since по until.
    near — Москва/СПб внутри своего кластера (доля покупателя там самая ровная), None — заграница."""
    cols = DM._columns(c, "hist_posting_item")
    if not {"created_at", "price"} <= cols:
        raise DM.DemandError("В базе «Статистики Ozon» нет времени и цены заказов — обновите её")
    cp = "i.customer_price" if "customer_price" in cols else "NULL"
    q = ",".join("?" * len(skus))
    raw = c.execute(
        f"SELECT i.posting_number, i.sku, i.created_at, i.quantity, i.price, {cp}, "
        f"(i.status = 'cancelled' OR COALESCE(p.status, '') = 'cancelled'), COALESCE(p.cluster_from, ''), "
        f"COALESCE(p.cluster_to, '') FROM hist_posting_item i LEFT JOIN hist_posting p ON p.shop = i.shop AND "
        f"p.posting_number = i.posting_number WHERE i.shop = ? AND i.scheme = 'FBO' AND i.date_msk >= ? AND "
        f"i.sku IN ({q})", (shop, PL._iso((since - timedelta(days=1)).date()), *[int(s) for s in skus])).fetchall()
    out, tot = [], {}
    for no, sku, ts, qty, price, cprice, canc, fr, to in raw:
        t = PL._msk_dt(ts)
        if t is None or not since <= t < until or not price or float(price) <= 1.5:      # заказы за 1 ₽ — не спрос
            continue
        o = {"no": order_no(no), "sku": str(sku), "t": t, "qty": float(qty or 0), "price": float(price),
             "ratio": float(cprice) / float(price) if cprice else None, "cancelled": bool(canc)}
        fr, to = fr.lower(), to.lower()
        o["near"] = None if any(x in to for x in FOREIGN) else (fr == to and ("москва" in to or "санкт" in to))
        if not canc:
            tot[(o["no"], o["sku"])] = tot.get((o["no"], o["sku"]), 0) + o["qty"]
        out.append(o)
    for o in out:
        o["bulk"] = tot.get((o["no"], o["sku"]), 0) >= bulk
    return sorted(out, key=lambda o: o["t"])


def _table(c, name, need):
    return DM._has_table(c, name) and set(need) <= DM._columns(c, name)


def load_prices(c, shop, skus, since, until):
    """Снимки цены продавца: {sku: [(время МСК, цена с акциями продавца)]}."""
    if not _table(c, "snap_price", ("sku", "snapshot_at", "price", "marketing_seller_price")):
        return {}
    out = {}
    for sku, at, p in c.execute(
            f"SELECT sku, snapshot_at, COALESCE(NULLIF(marketing_seller_price, 0), price) FROM snap_price WHERE shop = ? "
            f"AND date_msk >= ? AND sku IN ({','.join('?' * len(skus))}) ORDER BY snapshot_at",
            (shop, PL._iso((since - timedelta(days=1)).date()), *[int(s) for s in skus])):
        t = PL._msk_dt(at)
        if t and p and since <= t <= until + timedelta(minutes=30):
            out.setdefault(str(sku), []).append((t, float(p)))
    return out


def load_limits(c, shop, skus):
    """Наибольшая цена, при которой объём остаётся в своих акциях: {sku: {max, action, date}} (снимок раз в день)."""
    if not _table(c, "snap_action_product", ("sku", "action_id", "max_action_price", "date_msk")):
        return {}
    q = ",".join("?" * len(skus))
    day = c.execute("SELECT MAX(date_msk) FROM snap_action_product WHERE shop = ?", (shop,)).fetchone()[0]
    names = {}
    if day and _table(c, "snap_action", ("action_id", "title", "date_msk")):
        names = dict(c.execute("SELECT action_id, title FROM snap_action WHERE shop = ? AND date_msk = ?", (shop, day)))
    out = {}
    for sku, aid, mx in c.execute(f"SELECT sku, action_id, max_action_price FROM snap_action_product WHERE shop = ? AND "
                                  f"date_msk = ? AND max_action_price > 0 AND sku IN ({q})",
                                  (shop, day, *[int(s) for s in skus])):
        if str(sku) not in out or mx < out[str(sku)]["max"]:
            out[str(sku)] = {"max": float(mx), "action": names.get(aid) or "акция", "date": day}
    return out


def load_costs(c, shop, skus):
    """Себестоимость из «Статистики»: вписанная вручную, иначе из кабинета Озона."""
    out = {}
    for t, src in (("dim_cost_cabinet", "кабинет Ozon"), ("dim_cost", "«Статистика Ozon»")):
        if _table(c, t, ("sku", "cost")):
            for sku, x in c.execute(f"SELECT sku, cost FROM {t} WHERE shop = ? AND sku IN "
                                    f"({','.join('?' * len(skus))})", (shop, *[int(s) for s in skus])):
                if x and x > 0:
                    out[str(sku)] = {"cost": float(x), "src": src}
    return out


FEE_DAYS, FEE_MIN_QTY = 30, 50       # начисления за сколько дней и от скольких проданных штук им можно верить


def load_fees(c, shop, profile, key, today, skus=None):
    """Сколько % цены остаётся после удержаний Озона, НДС и налога с выручки — по начислениям из витрины «Статистики»
    за FEE_DAYS дней: эта партия, мало продаж — все партии её линейки. Реклама не вычтена. → {g, src} или None."""
    need = ("sku", "date_msk", "fin_revenue", "fin_qty", "fin_payout", "vat", "tax")
    if not _table(c, "mart_daily_sku", need):
        return None
    groups = PL.sku_groups(c, shop)
    lines = group_lines(c, shop, profile)
    line = (lines.get(key) or (None,))[0]
    rows = [(groups.get(str(r[0])), *[float(x or 0) for x in r[1:]]) for r in c.execute(
        "SELECT sku, fin_revenue, fin_qty, fin_payout, vat, tax FROM mart_daily_sku WHERE shop = ? AND date_msk >= ? "
        "AND date_msk <= ? AND fin_payout IS NOT NULL", (shop, PL._iso(today - timedelta(days=FEE_DAYS)), PL._iso(today)))]
    steps = [(f"по начислениям партии за {FEE_DAYS} дней", lambda k: k == key),
             (f"по начислениям таких же партий за {FEE_DAYS} дней", lambda k: line and k and lines[k][0] == line)]
    if skus:                                      # не партия: свои начисления, мало продаж — весь магазин
        mine = {str(s) for s in skus}
        rows = [("own" if str(s) in mine else None, *[float(x or 0) for x in r]) for s, *r in c.execute(
            "SELECT sku, fin_revenue, fin_qty, fin_payout, vat, tax FROM mart_daily_sku WHERE shop = ? AND date_msk >= ? "
            "AND date_msk <= ? AND fin_payout IS NOT NULL",
            (shop, PL._iso(today - timedelta(days=FEE_DAYS)), PL._iso(today)))]
        steps = [(f"по начислениям товара за {FEE_DAYS} дней", lambda k: k == "own"),
                 (f"по начислениям всего магазина за {FEE_DAYS} дней", lambda k: True)]
    for src, ok in steps:
        xs = [r[1:] for r in rows if ok(r[0])]
        rev, qty, pay, vat, tax = (sum(x[i] for x in xs) for i in range(5))
        if qty < FEE_MIN_QTY or rev <= 0:
            continue
        # налог с выручки — одна и та же доля каждый день; с прибыли — разная, при цене «в ноль» его нет: не вычитаем
        shares = [x[4] / (x[0] - x[3]) for x in xs if x[0] - x[3] > 500]
        flat = bool(shares) and max(shares) - min(shares) < .005
        g = (pay - vat - (tax if flat else 0)) / rev * 100
        if 10 <= g <= 100:
            return {"g": round(g, 1), "src": src + ("" if flat or not tax else ", налог на прибыль не вычтен")}
    return None


CHANGE = .02            # цена «изменилась», если больше чем на столько


def _series_changes(obs, guard):
    """[(время, цена)] → [(время первого наблюдения новой цены, было, стало)]. guard — одиночный заказ с другой ценой
    между двумя прежними — не изменение."""
    out, cur = [], None
    for i, (t, p) in enumerate(obs):
        if cur is None:
            cur = p
        elif abs(p / cur - 1) > CHANGE:
            if guard and i + 1 < len(obs) and abs(obs[i + 1][1] / cur - 1) <= CHANGE:
                continue
            out.append((t, cur, p))
            cur = p
    return out


def price_changes(orders, snaps, skus):
    """Когда менялись цены: {sku: [(время, было, стало)]} — по снимкам (раз в 3 ч) и ценам заказов вместе."""
    out = {}
    for s in skus:
        ch = _series_changes([(o["t"], o["price"]) for o in orders if o["sku"] == s], True)
        for x in _series_changes(snaps.get(s) or [], False):
            same = [i for i, y in enumerate(ch) if abs((x[0] - y[0]).total_seconds()) <= 4 * 3600
                    and (x[2] > x[1]) == (y[2] > y[1])]
            if not same:
                ch.append(x)
            elif x[0] < ch[same[0]][0]:
                ch[same[0]] = x
        out[s] = sorted(ch)
    return out


def with_applied(changes, applied, now):
    """Дополнить изменения цен теми, что поставлены кнопкой «Применить цены» ({sku: {from, to, at}}): они известны сразу и
    с точным временем, а снимок и заказы показывают новую цену позже. Изменение позже последних заказов — на их конец,
    иначе темп остался бы посчитанным по старой цене и программа советовала бы менять ту же цену ещё раз."""
    last = now - timedelta(seconds=1)
    out = {s: list(x) for s, x in changes.items()}
    for s, a in applied.items():
        if s in out:
            at = _dt(a["at"])
            seen = [x for x in out[s] if at - timedelta(minutes=5) <= x[0] <= at + timedelta(hours=4)
                    and abs(x[2] / a["to"] - 1) <= CHANGE]
            out[s] = sorted([x for x in out[s] if x not in seen] + [(at, a["from"], a["to"])])
    return {s: [(min(t, last), o, n) for t, o, n in x] for s, x in out.items()}


def hold_of(changes, applied, recent, now, nowait_at, need=WAIT_ORDERS, need_h=WAIT_H):
    """Ждём ли после последнего изменения цен партии: {at, h, n} или None. nowait_at — человек после него попросил
    считать сразу или сдвинул дату конца."""
    ts = [x[-1][0] for x in changes.values() if x] + [_dt(a["at"]) for a in applied.values()]
    if not ts:
        return None
    t = max(ts)
    n = sum(o["qty"] for o in recent if o["t"] >= t and not o["bulk"] and not o["cancelled"])
    h = sum(1 for k in range(max(0, int((now - t).total_seconds() / 3600)))
            if 9 <= (now - timedelta(hours=k + 1)).hour < 23)
    if (h >= need_h and n >= need) or (nowait_at and _dt(nowait_at) >= t.replace(second=0, microsecond=0)):
        return None
    return {"at": PL._hm(t), "h": h, "n": round(n)}


def _median(xs):
    return PL._med(xs)


def sigma_days(orders, start, now):
    """Доля покупателя по «дням скидки» партии (граница — 10:00, у 3-го дня 11:00): [(с какого времени, доля|None, n)]."""
    d0 = start.replace(hour=0, minute=0)
    edges = [d0] + [d0 + timedelta(days=k, hours=11 if k == 2 else 10) for k in range(1, 60)]
    out = []
    for a, b in zip(edges, edges[1:]):
        if a >= now:
            break
        xs = [o for o in orders if o["ratio"] and a <= o["t"] < b and not o["cancelled"] and o["near"] is not None]
        near = [o["ratio"] for o in xs if o["near"]]
        use = near if len(near) >= 8 else [o["ratio"] for o in xs]
        out.append((a, _median(use) if len(use) >= 8 else None, len(use)))
    return out


def chain(orders, changes, sig, skus, stock, t0, now, cards, eps, b, early=A, prior=None, empty=None):
    """Темп каждого объёма: от начала окна к текущему моменту. Между изменениями цены или скидки — заказы отрезка (не
    длиннее суток), сглаженные прошлым прогнозом; на изменении прогноз пересчитывается по модели. Так «прошлый прогноз»
    есть и без сохранённой истории. → (темпы, отрезки [{from, to, exp, fact, changed}])."""
    retail = [o for o in orders if not o["cancelled"] and not o["bulk"]]
    sold = {s: sum(o["qty"] for o in orders if o["sku"] == s and not o["cancelled"]) for s in skus}
    base = {s: max(stock[s] + sold[s], 1.0) for s in skus}
    rate = {s: prior[s] if prior else FIRST_RATE * base[s] / sum(base.values()) for s in skus}
    ev = sorted((t, s, new / old) for s in skus for t, old, new in changes[s] if t0 < t < now)
    points = []                                       # [(время, {sku: ×цена}, ×доля покупателя)]
    for t, s, m in ev:
        if points and (t - points[-1][0]).total_seconds() <= 3600:
            points[-1][1][s] = points[-1][1].get(s, 1.0) * m
        else:
            points.append((t, {s: m}, 1.0))
    for (_a, x, _n), (t, y, _m) in zip(sig, sig[1:]):
        if not t0 < t < now:
            continue
        if x is None or y is None:
            if not cards:
                continue
            d = (t.date() - sig[0][0].date()).days + 1
            x, y = SIGMA_BY_DAY[min(max(d - 1, 1), 7)], SIGMA_BY_DAY[min(d, 7)]
        if abs(y - x) >= .02:
            points.append((t, {}, y / x))
    points.sort(key=lambda p: p[0])
    segs, a, measured, moved = [], t0, False, None     # moved — когда последний раз менялись цены
    for t, mult, sm in points + [(now, None, 1.0)]:
        cuts = [t]                                     # отрезок длиннее суток режется с конца: свежее весит больше
        while cuts[0] - timedelta(hours=24) > a:
            cuts.insert(0, cuts[0] - timedelta(hours=24))
        for z in cuts:
            e = effective_days(a, z)
            if e > 0:
                n = {s: 0.0 for s in skus}
                for o in retail:
                    if a <= o["t"] < z:
                        n[o["sku"]] += o["qty"]
                segs.append({"from": a, "to": z, "exp": sum(rate.values()) * e, "fact": sum(n.values()), "e": e,
                             "n": n, "first": not measured})
                h = (z - moved).total_seconds() / 3600 if moved else EARLY_H
                w = A + (early - A) * max(0.0, 1 - h / EARLY_H)
                if prior:        # не партия: вес прошлого — несколько дней продаж; день без остатка темп не меняет
                    day = (a + (z - a) / 2).date().isoformat()
                    rate = {s: rate[s] if day in (empty or {}).get(s, ()) else
                            estimate_rate(n[s], e, rate[s], max(w, GOODS_SMOOTH_DAYS * prior[s])) for s in skus}
                else:
                    rate = {s: estimate_rate(n[s], e, rate[s], w) for s in skus}
                measured = True
            a = z
        if mult is None:
            break
        segs and segs[-1].update(then="цены" if mult else "скидка Озона")
        if mult:
            moved = t
            rate = forecast([{"id": s, "rate": rate[s]} for s in skus], {s: mult.get(s, 1.0) for s in skus}, eps, b)
        if sm != 1.0:
            rate = {s: r * sm ** -eps for s, r in rate.items()}
    return rate, segs


def _f(t):
    return t.strftime("%Y-%m-%d %H:%M") if t else None


def _side(i):
    """В какой предел упёрлась цена: ("lo"|"hi", почему) или (None, None)."""
    if i.get("fixed") or i.get("idle"):
        return None, None
    at_lo, at_hi = i["m"] <= i["lo"] + 1e-6, i["m"] >= i["hi"] - 1e-6
    if at_lo and at_hi:
        at_lo, at_hi = i["need"] > i["rate"], i["need"] <= i["rate"]
    return ("lo", i["lo_why"]) if at_lo else ("hi", i["hi_why"]) if at_hi else (None, None)


def _limit_text(i, side, why):
    p24 = i.get("price24")
    if why == "step":
        return f"за один раз {'опускаем' if side == 'lo' else 'поднимаем'} не больше чем на " \
               f"{round(i['step'][0 if side == 'lo' else 1] * 100)}%"
    if why == "day":
        k = DAY_DOWN if side == "lo" else DAY_UP
        return f"сработал суточный предел: за 24 часа {'не ниже' if side == 'lo' else 'не выше'} " \
               f"{PL.fmt_int(k * p24)} ₽ (сутки назад было {PL.fmt_int(p24)} ₽)"
    if why == "only":
        return "выбрано «только поднимать»" if side == "lo" else "выбрано «только снижать»"
    if why == "wait":
        w = i.get("wait") or {}
        return f"цены меняли {w.get('at', 'недавно')}, ждём результата"
    if why == "pmin":
        return f"ниже {PL.fmt_int(i['pmin'])} ₽ нельзя — {i.get('pmin_why') or 'ваш предел'}"
    return f"выше {PL.fmt_int(i['pmax'])} ₽ нельзя — {i.get('pmax_why') or 'ваш предел'}"


def _reason(i, b=B):
    """Почему такая цена — одной строкой."""
    if i.get("fixed"):
        return "цена закреплена вручную"
    if i.get("idle"):
        return "поставьте дату, к которой остаток должен разойтись, — посчитаю цену"
    r, n = i["rate"], i["need"]
    how = "идёт как надо" if abs(n / r - 1) < .05 else \
        f"идёт быстрее нужного: {round(r)} против {round(n)} в сутки" if n < r else \
        f"отстаёт: {round(r)} в сутки, нужно {round(n)}"
    d = i["new"] / i["price"] - 1
    side, why = _side(i)
    own = (max(n, .01) / r) ** (-1 / b)           # во сколько раз менять цену, будь объём один
    if side:
        return how + "; " + _limit_text(i, side, why)
    if own >= 1 + DEADBAND and d <= 0:
        return how + "; поднимать не стоит: соседние объёмы дешевеют и забирают часть покупателей"
    if own <= 1 - DEADBAND and d >= 0:
        return how + "; снижать не нужно: соседние объёмы дорожают и покупатели переходят сюда"
    if d == 0 and abs(n / r - 1) >= .05:
        return how + "; шаг меньше 3% — не трогаем"
    return how


def _goods_note(i):
    d = i["new"] / i["price"] - 1
    if d > BIG_UP:
        return ". Крупный подъём: после +20% и больше продажи падали примерно вдвое"
    if d and abs(d) < SMALL_STEP:
        return ". Такой малый шаг в продажах обычно не виден"
    return ""


def _view(items):
    out = []
    for i in items:
        end = i.get("user_end") or i["end"]
        behind = not i.get("idle") and i["to_sell"] > 0 and (i["finish"] is None or i["finish"] > end)
        late_h = None if not behind or i["finish"] is None else max(1, round((i["finish"] - end).total_seconds() / 3600))
        side, why = _side(i)
        out.append({k: i.get(k) for k in ("id", "variant", "stock", "price", "new", "fixed", "pmin", "pmax", "cost",
                                          "cost_src", "wide", "noday", "mode", "offset_h", "opt", "n", "offer_id", "set",
                                          "limit", "was", "name", "idle")}
                   | {"back": round(i.get("back") or 0, 1), "model": round(i["model"], 1), "rate": round(i["rate"], 1), "need": round(i["need"], 1), "forecast": round(i["forecast"], 1),
                      "end": _f(end), "finish": _f(i["finish"]), "behind": behind, "late_h": late_h,
                      "late": behind and (late_h is None or late_h > LATE_H),
                      "lim": why if side == "lo" else None,
                      "pct": round((i["new"] / i["price"] - 1) * 100, 1),
                      "why": _reason(i, i.get("b") or B) + (_goods_note(i) if i.get("goods") else "")})
    return out


def _money(items, now, start, eps, g):
    """Выручка (и прибыль, если известны себестоимость и доля после удержаний) за то, что продастся к своей дате."""
    rev = prof = left = 0.0
    know = bool(g)
    for i in items:
        have = i["to_sell"] + (i.get("back") or 0) * max(0, (i["end"] - now).total_seconds()) / 86400
        sold = min(have, (i["forecast"] + (i.get("opt") or 0)) * i["days"])
        rev += sold * i["new"]
        left += have - sold
        if i.get("cost") and g:
            prof += sold * (i["new"] * g - i["cost"])
        elif i["to_sell"]:
            know = False
    return {"revenue": round(rev), "profit": round(prof) if know else None, "left": round(left)}


def compare(items_by, now, start, end, target, eps):
    """Варианты рядом: когда останется target шт, выручка к этому моменту, остаток на дату end, цена ускорения
    относительно «без изменений»."""
    out = []
    for key, title, items in items_by:
        at, rev, _ = sell(items, now, start, target, eps)
        out.append({"key": key, "title": title, "at": _f(at), "_at": at, "revenue": round(rev),
                    "left_at_end": round(sell(items, now, start, -1, eps, until=end)[2]),
                    "prices": {i["id"]: i["new"] for i in items}})
    base = out[0]
    for v in out:
        cmpr = v is not base and base["_at"] and v["_at"]
        v["cost"] = base["revenue"] - v["revenue"] if cmpr else None
        v["faster_h"] = round((base["_at"] - v["_at"]).total_seconds() / 3600) if cmpr else None
    for v in out:
        del v["_at"]
    return out


def reachable(rows, now, start, rules, leftover, cards):
    """Ближайшая дата, к которой партия успеет: пока дата окончания прошла, а новой нет."""
    kw = _kw(rules, leftover)
    sg = start if cards else None
    items = plan(rows, now, sg, now + timedelta(days=2), **kw)
    fast = priced(items, {i["id"]: i["lo"] for i in items}, kw["eps"], kw["b"])
    at = sell(fast, now, sg, keep_stock(items), kw["eps"])[0]
    return (at and reach_date(rows, now, sg, at, kw)) or now + timedelta(days=2)


def _kw(rules, leftover):
    return dict(leftover=leftover, eps=float(rules["price_eps"]), b=float(rules["price_b"]),
                down=1 - float(rules["price_step_down"]) / 100, up=1 + float(rules["price_step_up"]) / 100)


def compute(rows, now, start, end, rules, leftover, g, cards):
    eps, b = float(rules["price_eps"]), float(rules["price_b"])
    kw = _kw(rules, leftover)
    sg = start if cards else None
    items = plan(rows, now, sg, end, **kw)
    target = keep_stock(items)
    keep = priced([dict(i) for i in items], {i["id"]: 1.0 for i in items}, eps, b)
    fast = priced([dict(i) for i in items], {i["id"]: i["lo"] for i in items}, eps, b)
    fast_at = sell(fast, now, sg, target, eps)[0]
    at = sell(items, now, sg, target, eps)[0]
    idle = all(r.get("idle") for r in rows)       # не партия без даты: цели нет — советов тоже
    hold = idle or any(r.get("wait") for r in rows)   # цены только что меняли: советов нет, сравнивать нечего
    missed = not hold and (at is None or at > end + timedelta(hours=LATE_H))
    reach = reach_date(rows, now, sg, fast_at, kw) if missed and fast_at else None
    shown = items
    if reach and reach > end:          # срок недостижим: советуем цены к ближайшей достижимой дате, не самые низкие
        shown = plan(rows, now, sg, reach, **kw)
        was = {i["id"]: i["end"] for i in items}
        for i in shown:
            i["user_end"] = was[i["id"]]
    else:
        reach = None
    options = [("keep", "Без изменений", keep)]
    options.append(("reach", "К достижимой дате", shown) if reach else ("plan", "Совет к сроку", items))
    options.append(("fast", "Максимально быстро", fast))
    if hold:
        options = []
    variants = []
    for d in () if idle else (-1, 0, 1):
        e = end + timedelta(days=d)
        ends = [r["end"] or e + timedelta(hours=r.get("offset_h") or 0) for r in rows]
        if min(ends) < now + timedelta(hours=MIN_AHEAD_H):
            continue
        its = items if d == 0 else plan(rows, now, sg, e, **kw)
        variants.append({"days": d, "end": _f(e), **_money(its, now, sg, eps, g)})
    fin = [i["finish"] for i in shown if i["to_sell"] > 0]
    left_at = sell(shown, now, sg, target, eps)[0]
    late_h = None if not left_at or left_at <= end else max(1, round((left_at - end).total_seconds() / 3600))
    return {"items": _view(shown), "variants": variants,
            "options": compare(options, now, sg, end, target, eps) if options else [],
            "missed": {"reach": _f(reach), "end": _f(end), "left": round(sell(shown, now, sg, -1, eps, until=end)[2])}
            if missed else None,
            "total": {"stock": round(sum(i["stock"] for i in shown)), "rate": round(sum(i["rate"] for i in shown)),
                      "need": round(sum(i["need"] for i in shown)),
                      "forecast": round(sum(i["forecast"] for i in shown)),
                      "finish": _f(max(fin)) if fin and all(fin) else None,
                      "keep": round(target), "keep_at": _f(left_at), "keep_late_h": late_h}}


def batch_plan(c, shop, profile, info, rules, clock):
    """Расчёт одной партии. clock — сейчас (МСК); расчёт — на момент, по который загружены заказы."""
    key = info["key"]
    G = group_data(c, shop, key)
    if not G:
        raise DM.DemandError("Товара больше нет в «Статистике Ozon»")
    goods_ = info["line"] == "goods"
    warn = []
    orders_at, stock_at = PL.data_times(c, shop)
    if not orders_at:
        raise DM.DemandError("В «Статистике Ozon» нет заказов с временем")
    now = min(orders_at, clock)
    title = info.get("name") or key
    if goods_:                                    # старта у обычного товара нет: считаем по последней неделе
        start = (now - timedelta(days=CHAIN_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        day, _how = PL.group_start(G, key, PL.batch_starts(c, shop), rules,
                                   pb=info["line"] == "pb" or info.get("guessed"))
        if not day:
            raise DM.DemandError(f"{key}: не найден старт партии")
        start = datetime.fromisoformat(str(day)[:10])
    t0 = max(start, now - timedelta(days=CHAIN_DAYS))
    skus = [str(s) for s in G["skus"]]
    orders = load_orders(c, shop, skus, start, now, float(rules["plan_bulk_units"]) or 3)
    # старт в базе — день; первые заказы по новой цене идут с какого-то часа, часы до него — не «ноль продаж»
    if t0 == start and orders and not goods_:
        t0 = max(t0, orders[0]["t"].replace(minute=0, second=0, microsecond=0))
    recent = [o for o in orders if o["t"] >= t0]
    last = PL.stock_dates(c, shop)
    stock, way, valid, sold_after, stock_at = stock_now(c, shop, skus, last)
    stale = (clock - stock_at).total_seconds() > STALE_H * 3600
    if stale:
        warn.append(f"Расчёт предварительный: остатки на {PL._hm(stock_at)}, старше часа. Цены не меняйте, "
                    "пока не обновятся")
    if way > .05 * max(1, sum(stock.values())):
        warn.append(f"Ещё {PL.fmt_int(way)} шт {'товара' if goods_ else 'партии'} в пути — в расчёт не взяты, цены посчитаны по тому, что уже на складах")
    if (clock - now).total_seconds() > 3600:
        warn.append(f"Заказы загружены по {PL._hm(now)} — больше часа назад. Обновите данные, прежде чем менять цены")
    live = [s for s in skus if stock[s] > 0]
    if not live:
        raise DM.DemandError(f"{title}: остатка нет")
    snaps = load_prices(c, shop, skus, t0, now)
    st = load_set(profile["id"], key)
    applied = {s: a for s, a in (st.get("applied") or {}).items() if s in live and _dt(a["at"]) >= t0}
    changes = with_applied(price_changes(recent, snaps, live), applied, now)
    price = {}
    for s in live:
        own = [(o["t"], o["price"]) for o in orders if o["sku"] == s][-3:]
        sn = (snaps.get(s) or [])[-1:]
        if sn and not (own and own[-1][0] > sn[0][0] and changes[s] and changes[s][-1][0] > sn[0][0]):
            price[s] = sn[0][1]
        elif own:
            price[s] = changes[s][-1][2] if changes[s] else _median([p for _, p in own])
        a, seen = applied.get(s), (sn[0][0] if sn else None)
        # снимок до «Применить» показывает старую цену; «ещё не видна» — Озону даём час
        if a and (not seen or seen < _dt(a["at"]) + timedelta(minutes=0 if a.get("seen") else 60)):
            price[s] = a["to"]
    if goods_:                                    # давно без заказов и снимков цены — цена из последнего заказа
        for s in live:
            if not price.get(s):
                old = load_orders(c, shop, [s], now - timedelta(days=GOODS_RATE_DAYS), now, 3)
                if old:
                    price[s] = old[-1]["price"]
    nop = [s for s in live if not price.get(s)]
    names = {str(o[0]): o[5] for o in G["orders"] if o[5]}
    offers = G.get("offers") or {}
    if goods_:
        names = {**_names(c, shop), **names}
    var = {s: PL.color_of(names.get(s), offers.get(s)) if info["line"] == "pb" else
           NB.variant(names.get(s)) or NB.variant(offers.get(s)) for s in skus}
    var = {s: v or offers.get(s) or s for s, v in var.items()}
    if goods_:                                    # объёма или артикула мало, когда они повторяются внутри группы
        dup = {v for v in var.values() if list(var.values()).count(v) > 1}
        var = {s: offers.get(s) or s if v in dup else v for s, v in var.items()}
    if nop:
        warn.append("Нет цены — не посчитаны: " + ", ".join(var[s] for s in nop))
        live = [s for s in live if price.get(s)]
        if not live:
            raise DM.DemandError(f"{title}: в «Статистике Ozon» нет цены")
    cards = info["line"] == "micro"
    sig = sigma_days(orders, start, now)
    kind = None
    if goods_:
        kind = goods_kind(DM._cat_rows(c, shop), names, skus)
        e_, b_ = goods_eps(kind, rules)
        rules = dict(rules, price_eps=e_, price_b=b_)      # дальше весь расчёт этого товара — с ними
    eps, b = float(rules["price_eps"]), float(rules["price_b"])
    bulk = float(rules["plan_bulk_units"]) or 3
    prior, empty = goods_prior(c, shop, live, now, bulk) if goods_ else (None, None)
    rate, segs = chain([o for o in recent if o["sku"] in live], changes, sig, live, stock, t0, now, cards, eps, b,
                       float(rules["price_early_weight"]), prior, empty)
    lastch = max([x[-1][0] for x in changes.values() if x], default=None)
    need_h, need_n = (GOODS_WAIT_H, 0) if goods_ else (WAIT_H, WAIT_ORDERS)
    hold = hold_of(changes, applied, recent, now, st.get("nowait_at"), need_n, need_h)
    # ---- настройки партии
    dflt = not st.get("end")
    if goods_ and dflt:                           # цели нет: показываем, на сколько хватит по нынешним ценам
        fin = [finish_date(now, None, stock[s], rate[s], eps) for s in live]
        end = max(fin) if all(fin) else now + timedelta(days=GOODS_END_DAYS)
        end = max(end, now + timedelta(hours=24)).replace(minute=0, second=0, microsecond=0)
    else:
        end = auto_end(profile["id"], key, start, float(rules["price_days"])) if dflt else _dt(st["end"])
    # дата прошла (или предположение вот-вот пройдёт) — просим новую; прошла — пока считаем к ближайшей достижимой
    end_ask = "past" if end < now + timedelta(hours=1) else \
        "soon" if dflt and not goods_ and end < now + timedelta(hours=24) else None
    flow = returns_flow(c, shop, live, now)
    use_back = st["use_back"] if st.get("use_back") is not None else bool(rules["price_returns"])
    back = {s: 0.0 for s in live}
    if st.get("back") is not None:               # своё число на партию — по объёмам как продажи
        back = {s: st["back"] * rate[s] / sum(rate.values()) for s in live}
    elif flow:
        back.update({s: v for s, v in flow["rate"].items() if s in back})
    leftover = st["leftover"] if st.get("leftover") is not None else 0.0 if goods_ else float(rules["price_leftover"])
    fees = load_fees(c, shop, profile, key, now.date(), skus if goods_ else None)
    g = (st.get("g") or (fees or {}).get("g") or 0) / 100
    limits, costs = load_limits(c, shop, live), load_costs(c, shop, live)
    d7 = max(1.0, min(7.0, (now - start).total_seconds() / 86400))
    rows, under = [], []
    for s in sorted(live, key=(lambda x: var[x]) if info["line"] == "pb" else (lambda x: NB.vol_key(var[x]))):
        x = (st.get("items") or {}).get(s) or {}
        mode = x.get("mode") or "batch"
        r = {"id": s, "variant": var[s], "offer_id": offers.get(s), "stock": stock[s], "price": price[s],
             "rate": rate[s], "mode": mode, "fixed": mode == "fixed", "wide": x.get("wide"), "end": None,
             "offset_h": x.get("offset_h") or 0 if mode == "offset" else 0, "leftover": x.get("leftover"),
             "n": sum(q["n"].get(s, 0) for q in segs[-1:]), "set": x,
             "opt": sum(o["qty"] for o in orders if o["sku"] == s and o["bulk"] and not o["cancelled"]
                        and o["t"] >= now - timedelta(days=7)) / d7}
        if mode == "own":
            e = _dt(x["end"])
            if e > now + timedelta(hours=1):
                r["end"] = e
            else:
                r["mode"] = "batch"
                warn.append(f"{var[s]}: своя дата прошла — считается как у партии")
        if goods_:
            r["name"], r["goods"], r["b"] = names.get(s), True, b
            r["keep_dir"] = st.get("dir") if st.get("dir") != "any" else None
            r["idle"] = dflt and r["mode"] != "own"
        r["back"] = back[s] if use_back else 0
        r["tried"] = tried_prices(recent, changes[s], s, price[s], t0, now)
        r["wait"] = hold
        r["noday"] = x.get("noday")
        old = [p for t, p in snaps.get(s) or [] if t <= now - timedelta(hours=24)] or \
              [o["price"] for o in orders if o["sku"] == s and o["t"] <= now - timedelta(hours=24)]
        r["price24"] = old[-1] if old else None
        cst = x.get("cost") or (costs.get(s) or {}).get("cost")
        r["cost"], r["cost_src"] = cst, "вписана здесь" if x.get("cost") else (costs.get(s) or {}).get("src")
        r["pmin"], r["pmin_why"] = x.get("pmin"), "ваш предел"
        if cst and g:
            low = (cst + (st.get("min_profit") or 0)) / g
            if st.get("g"):
                if low > (r["pmin"] or 0):
                    r["pmin"], r["pmin_why"] = math.ceil(low), "себестоимость и удержания Ozon"
            elif r["pmin"] is None:             # удержания посчитаны сами: не даём снижать, но и цену вверх не тянем
                r["pmin"], r["pmin_why"] = min(math.ceil(low), price[s]), "себестоимость и удержания Ozon"
                if low > price[s]:
                    under.append(f"{var[s]} (нужно от {PL.fmt_int(math.ceil(low))} ₽)")
        r["pmax"], r["pmax_why"] = x.get("pmax"), "ваш предел"
        lim = limits.get(s)
        r["limit"] = lim
        if lim and lim["max"] >= price[s] - 1 and lim["max"] < (r["pmax"] or 1e9):
            r["pmax"], r["pmax_why"] = lim["max"], f"выпадет из акции «{lim['action']}»"
        if r["pmin"] and r["pmax"] and r["pmin"] > r["pmax"]:
            warn.append(f"{var[s]}: минимальная цена {PL.fmt_int(r['pmin'])} ₽ выше предела {PL.fmt_int(r['pmax'])} ₽ "
                        f"({r['pmax_why']}) — цена не меняется, решите сами")
            r["fixed"], r["pmin"], r["pmax"] = True, None, None
        rows.append(r)
    if under:
        warn.append("Цена уже ниже себестоимости с удержаниями Ozon: " + ", ".join(under) + ". Ниже не советуем; чтобы "
                    "распродавать дешевле, впишите объёму свою минимальную цену (⚙)")
    nocost = [r["variant"] for r in rows if not r["cost"]]
    if nocost:
        warn.append("Себестоимости нет у: " + ", ".join(nocost) + " — защита от продажи в убыток для них не работает. "
                    "Впишите её в «Статистике Ozon»")
    elif not g:
        warn.append("Неизвестно, сколько остаётся от цены после удержаний Ozon — защита от продажи в убыток не работает")
    calc_end = reachable(rows, now, start, rules, leftover, cards) if end_ask == "past" else end
    out = compute(rows, now, start, calc_end, rules, leftover, g, cards)
    if sum(back.values()) >= 1 and not use_back:   # не в расчёте, но видно, что изменится
        alt = [dict(i, back=back[i["id"]], forecast=i["forecast"], opt=i["opt"]) for i in out["items"]]
        at = sell(alt, now, start if cards else None, out["total"]["keep"], eps)[0]
        out["total"]["keep_at_back"] = _f(at)
    # ---- можно ли уже менять, что насторожило
    if lastch and not hold:
        n = sum(o["qty"] for o in recent if o["t"] >= lastch and not o["bulk"] and not o["cancelled"])
        h = (now - lastch).total_seconds() / 3600
        dayh = sum(1 for k in range(int(h)) if 9 <= (now - timedelta(hours=k + 1)).hour < 23)
        if dayh < need_h or n < need_n:
            warn.append(f"Цены менялись недавно ({PL._hm(lastch)}): прошло {dayh} дневных ч и {PL.fmt_int(n)} заказов. "
                        + ("Лучше подождать 2 дня: продажи за один день скачут вдвое и без изменения цен" if goods_ else
                           f"Лучше подождать 3 дневных часа и {need_n} заказов — тогда темп измерен по новым ценам"))
    sg = segs[-1] if segs else None
    if sg and not sg["first"] and sg["exp"] >= 40 and sg["fact"] < .7 * sg["exp"]:
        warn.append(f"Заказов на {round((1 - sg['fact'] / sg['exp']) * 100)}% меньше прогноза с {PL._hm(sg['from'])}: "
                    f"{PL.fmt_int(sg['fact'])} вместо {PL.fmt_int(sg['exp'])}")
    known = [(t, v) for t, v, _n in sig if v is not None]
    if len(known) >= 2 and abs(known[-1][1] - known[-2][1]) >= .02:
        a_, b_ = known[-2][1], known[-1][1]
        warn.append(f"Ozon {'сузил' if b_ > a_ else 'увеличил'} скидку: покупатель платит {round(b_ * 100)}% цены вместо "
                    f"{round(a_ * 100)}% (с {PL._hm(known[-1][0])})")
    if goods_ and kind == "registrator":
        warn.append("У регистраторов на истории продаж реакция на цену не видна — считайте совет пробным: меняйте понемногу "
                    "и проверяйте через 2–3 дня")
    elif goods_ and kind not in ("card", "flash", "gamepad", "camera"):
        warn.append("Реакция на цену измерена на регистраторах, геймпадах и камерах — для этого товара совет грубее")
    elif goods_ and kind in ("gamepad", "camera"):
        warn.append("Совет приблизительный: продажи за день скачут вдвое и без изменения цен. Смотрите на результат через 2–3 дня")
    elif not cards:
        warn.append("Чувствительность к цене измерена на картах памяти (7сд) — для этой партии совет грубее")
    out.update(key=key, line=info["line"], start=PL._iso(start.date()), day=(now.date() - start.date()).days + 1,
               end=_f(end), end_default=dflt, goods=goods_, dir=st.get("dir") or "any",
               idle=all(r.get("idle") for r in rows), end_ask=end_ask, calc_end=_f(calc_end),
               back={"use": use_back, "own": st.get("back"), "total": round(sum(back.values())),
                     **({k: v for k, v in flow.items() if k not in ("rate", "total")} if flow else {})},
               unsettled=_f(lastch) if lastch and now - lastch < timedelta(hours=EARLY_H) else None, leftover=leftover, leftover_default=st.get("leftover") is None,
               g=st.get("g"), g_auto=(fees or {}).get("g"), g_src=(fees or {}).get("src"),
               no_cost=nocost, min_profit=st.get("min_profit"), orders_at=_f(now), stock_at=_f(stock_at),
               buyer=round(known[-1][1] * 100) if known else None, buyer_at=_f(known[-1][0]) if known else None,
               last_change=_f(lastch), warnings=warn, stale=stale, hold=hold and dict(hold, need_h=need_h, need_n=need_n),
               old=stale or (clock - now).total_seconds() > STALE_H * 3600, sold_after=round(sold_after), valid=round(valid),
               way=round(way),
               check=[{"from": _f(x["from"]), "to": _f(x["to"]), "exp": round(x["exp"]), "fact": round(x["fact"]),
                       "then": x.get("then")} for x in segs if not x["first"] and x["exp"] >= 10][-12:])
    return out


# ------------------------------------------------------------------ пример для демо-магазина (7сд, 22.12.2026)
DEMO = [("32 ГБ", 151, 1899, 7, 33), ("64 ГБ", 208, 2499, 15, 75), ("128 ГБ", 385, 3149, 30, 143),
        ("256 ГБ", 209, 3899, 19, 84), ("512 ГБ", 161, 3299, 3, 42), ("1 ТБ", 119, 3299, 1, 29),
        ("2 ТБ", 125, 2549, 7, 32)]
DEMO_NOW = datetime(2026, 12, 22, 13, 48)


def demo_plan(profile, rules):
    st = load_set(profile["id"], "7сд")
    end = _dt(st["end"]) if st.get("end") else datetime(2026, 12, 25, 8)
    left = st["leftover"] if st.get("leftover") is not None else 200.0
    g = (st.get("g") or 0) / 100
    rows = []
    for k, (v, stock, price, n, prior) in enumerate(DEMO):
        s = str(9100000001 + k)
        x = (st.get("items") or {}).get(s) or {}
        mode = x.get("mode") or "batch"
        cost = x.get("cost")
        rows.append({"id": s, "variant": v, "stock": stock, "price": price, "rate": estimate_rate(n, .2082, prior),
                     "n": n, "mode": mode, "fixed": mode == "fixed", "wide": x.get("wide"), "set": x, "opt": 0, "noday": x.get("noday"),
                     "offset_h": x.get("offset_h") or 0 if mode == "offset" else 0, "leftover": x.get("leftover"),
                     "end": _dt(x["end"]) if mode == "own" else None, "cost": cost, "cost_src": "вписана здесь" if cost else None,
                     "pmin": max(x.get("pmin") or 0, math.ceil((cost + (st.get("min_profit") or 0)) / g) if cost and g else 0) or None,
                     "pmax": x.get("pmax")})
    out = compute(rows, DEMO_NOW, datetime(2026, 12, 14, 13), end, rules, left, g, True)
    out.update(key="7сд", line="micro", start="2026-12-14", day=9, end=_f(end), end_default=not st.get("end"),
               leftover=left, leftover_default=st.get("leftover") is None, g=st.get("g"), stale=False, old=False, hold=None, end_ask=None, calc_end=_f(end), back=None, unsettled=None, sold_after=0,
               valid=0, way=0,
               min_profit=st.get("min_profit"), orders_at=_f(DEMO_NOW), stock_at=_f(DEMO_NOW), buyer=45, buyer_at=None,
               last_change="2026-12-22 10:00", warnings=["Демо: пример партии 7сд на 22.12.2026 13:48, это не ваши данные"],
               check=[])
    return out


# ------------------------------------------------------------------ вкладка
def overview(profile, key=None, clock=None):
    """{batches, key, plan} для страницы. Ошибка расчёта партии — в plan.error, список партий остаётся."""
    rules = DM.merged_rules(profile.get("calc_rules"))
    if profile.get("demo"):
        return {"demo": True, "batches": [{"key": "7сд", "line": "micro", "stock": 1358, "way": 0, "sold3": 0}],
                "key": "7сд", "plan": demo_plan(profile, rules)}
    path = DM.db_path(profile)
    shop, _all = DM.pick_shop(path, profile)
    clock = clock or _msk_now()
    c = DM.connect(path)
    try:
        with NB.memo():
            last = PL.stock_dates(c, shop)
            bs = all_items(c, shop, profile, last, clock.date()) if last else []
            info = next((x for x in bs if x["key"] == key), bs[0] if bs else None)
            if not info:
                return {"batches": [], "key": None, "plan": None}
            try:
                p = batch_plan(c, shop, profile, info, rules, clock)
            except DM.DemandError as e:
                p = {"key": info["key"], "error": str(e)}
            return {"batches": bs, "key": info["key"], "plan": p}
    except sqlite3.Error as e:
        raise DM.DemandError(f"База «Статистики Ozon» не читается: {e}")
    finally:
        c.close()


def _msk_now():
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)


def clock_of(profile):
    """«Сейчас» для проверки дат: у демо — время примера."""
    return DEMO_NOW if profile.get("demo") else _msk_now()


def stat_url():
    u = os.environ.get("OZON_STAT_URL")
    if u:
        return u.rstrip("/")
    server = os.environ.get("OZON_SUPPLIES_SERVER", "").lower() in ("1", "true", "yes")
    return "http://ozon_data:8765" if server else "http://127.0.0.1:8769"


def _stat(path, body, timeout=15):
    req = urllib.request.Request(stat_url() + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise DM.DemandError("обновите «Статистику Ozon» до 2.3.0 — эта версия не умеет собирать данные по просьбе")
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error")
        except (ValueError, OSError):
            msg = None
        raise DM.DemandError(msg or f"«Статистика Ozon» ответила ошибкой {e.code}")
    except (urllib.error.URLError, OSError, ValueError):
        raise DM.DemandError("нет связи со «Статистикой Ozon». Обе программы должны быть в общей сети «ozon» "
                             "(server/compose.yml программы ozon_data)")


def _stat_shop(profile):
    if profile.get("ozon_data_shop"):
        return {"shop": profile["ozon_data_shop"]}
    return {"client_id": str(profile.get("client_id") or "")}


def _report(st):
    """Отчёт Озона «Оплачено покупателем» из ответа «Статистики» (2.5.0+): {at (МСК), running, error}; старая — None."""
    r = st.get("report")
    return {"at": _f(PL._msk_dt(r["at"])) if r.get("at") else None, "running": bool(r.get("running")),
            "error": r.get("error")} if r else None


def report_state(profile):
    """Готов ли отчёт с оплатой покупателя — вкладка спрашивает, пока он собирается. Нет связи — None."""
    try:
        return _report(_stat("/api/fresh/status", _stat_shop(profile)))
    except DM.DemandError:
        return None


# ------------------------------------------------------------------ «Применить»: цены через «Характеристики Ozon»
_applying = set()
APPLY_WAIT = 900                                 # с: дольше не ждём, итог — в журнале «Характеристик»


def apply_check(profile, key, items, clock=None):
    """Отправляем только то, что сейчас советует расчёт и что человек видел на странице. → [{sku, from, to}]"""
    p = overview(profile, key, clock).get("plan") or {}
    if p.get("key") != key or p.get("error"):
        raise DM.DemandError(p.get("error") or "Партии больше нет среди партий с остатком — обновите данные")
    if p.get("old"):
        raise DM.DemandError("Данные старше часа — сначала нажмите «Обновить данные»")
    by, out = {i["id"]: i for i in p["items"]}, []
    for x in items or []:
        i = by.get(str(x.get("id")))
        if not i or abs(i["price"] - float(x.get("from") or 0)) > .005 or i["new"] != x.get("to"):
            raise DM.DemandError("Расчёт с тех пор изменился — посмотрите новые цены и нажмите ещё раз")
        if i["new"] != i["price"]:
            out.append({"sku": i["id"], "from": i["price"], "to": i["new"]})
    if not out:
        raise DM.DemandError("Нет цен, которые нужно менять")
    return out


def apply_prices(profile, key, items, pause=1.5, clock=None):
    """Поставить цены: «Характеристики» сверяют каждую с Озоном, пишут, читают обратно и ведут журнал (откат там же).
    → {items: [{sku, from, to, status, error, now}], ok, total}. Демо — ничего не отправляется."""
    import newcards as NC
    pid = profile["id"]
    with _lock:
        if pid in _applying:
            raise DM.DemandError("Цены этого магазина уже отправляются — дождитесь итога")
        _applying.add(pid)
    try:
        want, begin = apply_check(profile, key, items, clock), clock or _msk_now()
        if profile.get("demo"):
            return {"demo": True, "ok": len(want), "total": len(want),
                    "items": [dict(x, status="ok", error="", now=x["to"]) for x in want]}
        job = NC.chars_call("/api/ext/prices", {"client_id": str(profile.get("client_id") or ""), "items": want})["job"]
        t0, miss = time.time(), 0
        while True:
            try:
                j = NC.chars_call("/api/ext/job", {"id": job})
                miss = 0
            except OzonError:                    # задача там идёт дальше: короткий обрыв связи — не отказ
                miss += 1
                if miss > 5:
                    raise DM.DemandError("Связь с «Характеристиками» пропала во время отправки. Часть цен могла измениться — "
                                         "проверьте журнал «Характеристик» и нажмите «Обновить данные»")
                j = {"state": "run"}
            if j["state"] == "done":
                save_applied(pid, key, j["result"]["items"], begin)
                return j["result"]
            if j["state"] == "error":
                raise DM.DemandError(f"«Характеристики Ozon»: {j.get('error')}")
            if time.time() - t0 > APPLY_WAIT:
                raise DM.DemandError("Отправка идёт дольше 15 минут. Итог смотрите в журнале «Характеристик»")
            PR.report(j.get("pct") or 0, 100, "«Характеристики» ставят цены в Озоне")
            time.sleep(pause)
    finally:
        with _lock:
            _applying.discard(pid)


def ask_fresh(profile, max_age=10, timeout=300, pause=1.5, skus=None, info=None):
    """Просит «Статистику» собрать свежие заказы, остатки и цены и ждёт. → None или почему не вышло (расчёт тогда —
    по тому, что уже есть в базе). Отчёт с оплатой покупателя Озон готовит дольше — его не ждём: info["report"]."""
    info = {} if info is None else info
    try:
        body = _stat_shop(profile)
        st, t0 = _stat("/api/fresh", dict(body, max_age=max_age, report=1, **({"skus": skus} if skus else {}))), time.time()
        while not st.get("ready"):
            if time.time() - t0 > timeout:
                return "«Статистика Ozon» собирает данные дольше 5 минут — показан расчёт по тому, что уже загружено"
            PR.report(st.get("pct") or 0, 100, "«Статистика» собирает: " + (st.get("text") or "заказы, остатки, цены"))
            time.sleep(pause)
            st = _stat("/api/fresh/status", body)
        info["report"] = _report(st)
        if st.get("errors"):
            ru = {"postings": "заказы", "stocks_cluster": "остатки", "prices": "цены", "all": "сбор"}
            return "Не всё обновилось: " + "; ".join(f"{ru.get(e['what'], e['what'])} — {e['error']}" for e in st["errors"])
    except DM.DemandError as e:
        return str(e)
    return None
