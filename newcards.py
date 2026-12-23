"""«Создать карточки и поставку» (4.2.0): новая партия без карточек → «Характеристики Ozon» создают карточки →
ждём модерацию Озона → подставляем настоящие SKU вместо временных «~64 ГБ» → создаём поставку, без остановок.

Порядок (договорённость с пользователем):
  1. Кнопка «Создать» в форме, где есть временные SKU, отправляет форму целиком сюда (`start`). «Характеристики»
     (`/api/ext/newbatch`) копируют карточки последней партии этого вида: артикул прошлой партии + «0», свободные
     объёмы, новая модель и группа, штрихкоды Озона, цены — «Цена на старте» из формы, если вписана.
  2. Раз в минуту (`tick`) — ход задачи «Характеристик»; потом раз в CHECK_EVERY — Озон своим ключом
     (`/v3/product/info/list` по артикулам): есть ли SKU и прошла ли модерация.
  3. Все прошли — временные SKU заменяются настоящими (товары, распределение, свои коробки) и создаётся партия
     поставок, как кнопкой «Создать» (`CREATE` = app.api_batch_create).
  4. Озон отклонил хоть одну карточку — ждём пользователя: «Создать без отклонённых» или «Отменить».

Где «Характеристики»: OZON_CHARS_URL, на сервере — http://characteristics:8775 (общая сеть Docker «ozon»),
в .exe — http://127.0.0.1:8775 (обе программы на одном компьютере). Магазин — по Client-Id.
Состояние — DATA/newcards/<магазин>/<id>.json, переживает перезапуск.
"""
import json
import os
import threading
import time
import traceback
import urllib.error
import urllib.request

import planner as P
import storage as ST
import worker as W
from ozon_api import OzonError

CHECK_EVERY = 300            # секунд между проверками модерации в Озоне
TICK = 60
CREATE = None                # app.api_batch_create — задаёт app.py
LATEST = None                # app: (вид) → SKU последней партии этого вида — задаёт app.py
_lock = threading.RLock()
ACTIVE = ("creating", "moderation", "supply")
STATES = {"creating": "«Характеристики» создают карточки", "moderation": "ждём модерацию Озона",
          "supply": "создаю поставку", "declined": "Озон отклонил карточки — нужно решение",
          "done": "поставка создана", "error": "ошибка", "cancelled": "отменено"}


def chars_url():
    u = os.environ.get("OZON_CHARS_URL")
    if u:
        return u.rstrip("/")
    server = os.environ.get("OZON_SUPPLIES_SERVER", "").lower() in ("1", "true", "yes")
    return "http://characteristics:8775" if server else "http://127.0.0.1:8775"


def chars_call(path, body, timeout=30):
    """POST в «Характеристики Ozon» → ответ. Нет связи — понятная ошибка."""
    req = urllib.request.Request(chars_url() + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise OzonError("Обновите «Характеристики Ozon»: эта версия такой команды ещё не знает")
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:
            msg = None
        raise OzonError(f"«Характеристики Ozon»: {msg or e}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise OzonError(f"«Характеристики Ozon» недоступны ({chars_url()}): {e}. На сервере обе программы должны быть "
                        "в общей сети «ozon» (server/compose.yml), на компьютере — «Характеристики» запущены")


# ------------------------------------------------------------------ хранение
def _dir(pid):
    return os.path.join(ST.DATA, "newcards", pid)


def save(rec):
    with _lock:
        ST._write(os.path.join(_dir(rec["pid"]), rec["id"] + ".json"), rec)


def load(pid, rid):
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        return None
    return ST._read(os.path.join(_dir(pid), rid + ".json"), None)


def all_of(pid):
    d = _dir(pid)
    if not os.path.isdir(d):
        return []
    out = [ST._read(os.path.join(d, f), None) for f in sorted(os.listdir(d), reverse=True) if f.endswith(".json")]
    return [r for r in out if r]


def _log(rec, msg):
    rec.setdefault("log", []).append(time.strftime("%d.%m %H:%M ") + msg)
    rec["log"] = rec["log"][-50:]


def view(rec):
    """Для страницы: без тела формы."""
    out = {k: rec.get(k) for k in ("id", "created", "title", "state", "error", "items", "batch_id", "log", "group",
                                   "model", "checks", "next_check", "demo")}
    out["state_text"] = STATES.get(rec["state"], rec["state"])
    body = rec.get("body") or {}
    out["name"] = P.auto_title(body.get("products"), rec.get("created"), kind=rec.get("kind"))
    try:                                         # для строки в списке партий — как у обычной партии
        order = [str(c.get("cluster_id")) for c in body.get("cities") or [] if c.get("cluster_id")]
        matrix = {str(k): {str(s): int(q or 0) for s, q in (v or {}).items()} for k, v in (body.get("matrix") or {}).items()}
        boxes = P.build_boxes(matrix, body.get("products") or [], order, body.get("layouts") or {})
        out["cities"] = len([c for c in order if any(q > 0 for q in matrix.get(c, {}).values())])
        out["boxes"] = sum(len(v) for v in boxes.values())
    except Exception:                            # noqa: BLE001 — только для показа
        out["cities"], out["boxes"] = len(body.get("cities") or []), None
    return out


# ------------------------------------------------------------------ запуск
def tmp_variants(body):
    return [str(p["sku"])[1:].strip() for p in body.get("products") or [] if str(p.get("sku") or "").startswith("~")]


def start(profile, body, kind, like_skus):
    """Отправить «Характеристикам» команду создать карточки и запомнить форму. → запись."""
    vols = tmp_variants(body)
    if not vols:
        raise OzonError("В форме нет новых карточек (временных SKU «~64 ГБ»)")
    if not like_skus and not profile.get("demo"):
        raise OzonError("Не нашлись карточки прошлой партии этого вида — с чего копировать")
    prices = {}
    for p in body.get("products") or []:
        if str(p.get("sku") or "").startswith("~") and p.get("price"):
            prices[str(p["sku"])[1:].strip()] = p["price"]
    rec = {"id": time.strftime("%Y%m%d-%H%M%S"), "pid": profile["id"], "created": time.strftime("%d.%m.%Y %H:%M"),
           "title": body.get("title") or "", "kind": kind, "vols": vols, "like": [str(x) for x in like_skus or []],
           "body": body, "state": "creating", "error": None, "items": {}, "job": None, "batch_id": None,
           "checks": 0, "next_check": 0, "log": [], "demo": bool(profile.get("demo"))}
    if profile.get("demo"):
        import mock_ozon
        decline = [x.strip() for x in os.environ.get("MOCK_DECLINE", "").split(",") if x.strip()]
        items = mock_ozon.get(profile["id"]).demo_create(vols, decline)
        _took(rec, {"items": items, "group": "демо", "model": "демо"})
        _log(rec, "Демо: карточки «созданы» без «Характеристик»")
    else:
        r = chars_call("/api/ext/newbatch", {"client_id": str(profile.get("client_id") or ""), "skus": rec["like"],
                                             "vols": vols, "prices": prices})
        rec["job"] = r.get("job")
        _log(rec, f"«Характеристики» создают карточки: {', '.join(vols)}")
    save(rec)
    return rec


def _took(rec, res):
    """Итог «Характеристик» → объёмы формы: {объём: {offer_id, product_id, sku, status, error}}."""
    from newbatch import variant
    by = {}
    for it in res.get("items") or []:
        v = variant(it.get("actual") or "") or it.get("actual") or ""
        by[v] = it
    items, miss = {}, []
    for v in rec["vols"]:
        it = by.get(variant(v) or v)
        if not it or it.get("status") not in ("ok", "pending"):
            miss.append(f"{v}: {(it or {}).get('error') or 'карточка не создана'}")
            continue
        items[v] = {"offer_id": it["offer_id"], "product_id": it.get("product_id") or 0, "sku": "",
                    "status": "moderation", "error": ""}
    rec["items"], rec["group"], rec["model"] = items, res.get("group"), res.get("model")
    if miss:
        rec["state"], rec["error"] = "declined", "Не созданы карточки: " + "; ".join(miss)
        _log(rec, rec["error"])
    else:
        rec["state"], rec["next_check"] = "moderation", time.time() + (0 if rec.get("demo") else 60)
        _log(rec, f"Карточки созданы (группа «{rec['group']}»), ждём модерацию Озона")


# ------------------------------------------------------------------ фон
def _moderation(rec, profile):
    """Проверить в Озоне карточки по артикулам. → все прошли?"""
    c = W.make_client(profile)
    offers = {it["offer_id"]: v for v, it in rec["items"].items() if it["status"] in ("moderation", "ok")}
    r = c.post("/v3/product/info/list", {"offer_id": list(offers)})
    got = {}
    for x in r.get("items") or []:
        got[str(x.get("offer_id"))] = x
    rec["checks"] = rec.get("checks", 0) + 1
    for off, v in offers.items():
        x, it = got.get(off), rec["items"][v]
        if not x:
            continue
        st = x.get("statuses") or {}
        mod = str(st.get("moderate_status") or "").lower()
        status = str(st.get("status") or x.get("status") or "").lower()
        sku = x.get("sku") or next((s.get("sku") for s in x.get("sources") or [] if s.get("sku")), None)
        if mod in ("declined", "rejected") or "declined" in status or "failed" in status:
            errs = [((e.get("texts") or {}).get("description") or e.get("code") or "") for e in x.get("errors") or []
                    if isinstance(e, dict)]
            it.update(status="declined", error="; ".join(e for e in errs if e) or "Озон отклонил карточку")
        elif sku and mod not in ("moderating", "pending", "in_progress"):
            it.update(status="ok", sku=str(sku), error="")
    bad = [v for v, it in rec["items"].items() if it["status"] == "declined"]
    if bad:
        rec["state"], rec["error"] = "declined", "Озон отклонил: " + ", ".join(bad)
        _log(rec, rec["error"] + " — жду решения")
        return False
    return all(it["status"] == "ok" for it in rec["items"].values())


def replace_skus(body, mapping):
    """Временные SKU формы → настоящие: товары, распределение по кластерам, свои коробки, черновик формы."""
    def key(s):
        return mapping.get(str(s)[1:].strip(), s) if str(s).startswith("~") else s
    out = json.loads(json.dumps(body))
    for p in out.get("products") or []:
        p["sku"] = key(p["sku"])
    out["matrix"] = {c: {key(s): q for s, q in m.items()} for c, m in (out.get("matrix") or {}).items()}
    out["layouts"] = {c: {key(s): l for s, l in m.items()} for c, m in (out.get("layouts") or {}).items()}
    src = out.get("source")
    if isinstance(src, dict):
        for p in src.get("products") or []:
            p["sku"] = key(p.get("sku"))
        for r in src.get("rows") or []:
            for f in ("fixed", "layout"):
                if isinstance(r.get(f), dict):
                    r[f] = {key(s): v for s, v in r[f].items()}
    return out


def drop_variants(body, vols):
    """Убрать объёмы vols («64 ГБ») из формы — «Создать без отклонённых»."""
    tmp = {"~" + v for v in vols}
    out = json.loads(json.dumps(body))
    out["products"] = [p for p in out.get("products") or [] if p["sku"] not in tmp]
    out["matrix"] = {c: {s: q for s, q in m.items() if s not in tmp} for c, m in (out.get("matrix") or {}).items()}
    out["layouts"] = {c: {s: l for s, l in m.items() if s not in tmp} for c, m in (out.get("layouts") or {}).items()}
    keep = {c for c, m in out["matrix"].items() if any(q > 0 for q in m.values())}
    out["cities"] = [c for c in out.get("cities") or [] if str(c.get("cluster_id")) in keep]
    return out


def _supply(rec):
    mapping = {v: it["sku"] for v, it in rec["items"].items() if it["status"] == "ok"}
    body = replace_skus(rec["body"], mapping)
    left = [p["sku"] for p in body.get("products") or [] if str(p["sku"]).startswith("~")]
    if left:
        raise OzonError("Не у всех объёмов есть SKU: " + ", ".join(left))
    ST.set_current(rec["pid"])
    r = CREATE(body)
    rec["state"], rec["batch_id"], rec["error"] = "done", r["id"], None
    _log(rec, f"Поставка создана: партия {r['id']}")


def step(rec, now=None):
    """Один шаг записи; сохраняет. → изменилась ли."""
    now = now or time.time()
    profile = ST.get_profile(rec["pid"])
    if profile["id"] != rec["pid"]:
        return False
    st = rec["state"]
    try:
        if st == "creating" and rec.get("job"):
            j = chars_call("/api/ext/job", {"id": rec["job"]})
            if j.get("state") == "done":
                _took(rec, j.get("result") or {})
            elif j.get("state") == "error":
                rec["state"], rec["error"] = "error", j.get("error") or "ошибка «Характеристик»"
                _log(rec, rec["error"])
            else:
                return False
        elif st == "moderation":
            if now < rec.get("next_check", 0):
                return False
            ok = _moderation(rec, profile)
            rec["next_check"] = now + CHECK_EVERY
            if ok:
                rec["state"] = "supply"
                save(rec)
                _supply(rec)
        elif st == "supply":
            _supply(rec)
        else:
            return False
    except OzonError as e:
        if st == "creating" and "Нет такой задачи" in str(e):
            rec["state"], rec["error"] = "error", "«Характеристики» перезапускались во время создания — проверьте их журнал"
        elif st == "supply":
            rec["state"], rec["error"] = "error", f"Поставка не создана: {e}"
        else:
            rec["error"] = str(e)            # сеть/Озон — повторим на следующем шаге
        _log(rec, str(e))
    save(rec)
    return True


def tick():
    for p in ST.load_profiles()["profiles"]:
        for rec in all_of(p["id"]):
            if rec["state"] in ACTIVE:
                with _lock:
                    step(rec)


def start_watch(every=TICK):
    def loop():
        time.sleep(7)
        while not W.SHUTTING_DOWN.is_set():
            try:
                tick()
            except Exception:
                traceback.print_exc()
            W.SHUTTING_DOWN.wait(every)
    threading.Thread(target=loop, daemon=True, name="newcards-watch").start()


def action(pid, rid, act):
    """Действие пользователя: check — проверить сейчас, skip — создать без отклонённых, cancel — отменить."""
    with _lock:
        rec = load(pid, rid)
        if not rec:
            raise OzonError("Нет такой записи")
        if act == "cancel":
            if rec["state"] in ("done",):
                raise OzonError("Поставка уже создана")
            rec["state"] = "cancelled"
            _log(rec, "Отменено (карточки в Озоне остаются — их можно убрать в «Характеристиках», журнал → «Откатить»)")
        elif act == "skip":
            if rec["state"] != "declined":
                raise OzonError("Отклонённых карточек нет")
            bad = [v for v, it in rec["items"].items() if it["status"] == "declined"] + \
                  [v for v in rec["vols"] if v not in rec["items"]]
            rec["body"] = drop_variants(rec["body"], bad)
            rec["vols"] = [v for v in rec["vols"] if v not in bad]
            rec["items"] = {v: it for v, it in rec["items"].items() if v not in bad}
            if not rec["items"]:
                raise OzonError("Не осталось ни одной карточки")
            rec["state"], rec["error"], rec["next_check"] = "moderation", None, 0
            _log(rec, "Без отклонённых: " + ", ".join(bad))
        elif act == "retry":                  # ошибка «Характеристик» до создания карточек — отправить команду ещё раз
            if rec["state"] != "error" or rec["items"]:
                raise OzonError("Повторить можно, только если карточки ещё не созданы")
            profile = ST.get_profile(pid)
            prices = {str(p["sku"])[1:].strip(): p["price"] for p in rec["body"].get("products") or []
                      if str(p.get("sku") or "").startswith("~") and p.get("price")}
            r = chars_call("/api/ext/newbatch", {"client_id": str(profile.get("client_id") or ""), "skus": rec["like"],
                                                 "vols": rec["vols"], "prices": prices})
            rec.update(state="creating", error=None, job=r.get("job"))
            _log(rec, "Повтор: «Характеристики» создают карточки")
        elif act == "check":
            if rec["state"] not in ACTIVE:
                raise OzonError("Проверять нечего")
            rec["next_check"] = 0
        else:
            raise OzonError("Неизвестное действие")
        save(rec)
        if rec["state"] in ACTIVE:
            step(rec)
        return load(pid, rid)
