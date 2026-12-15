"""Ход долгих расчётов для шкалы в интерфейсе: «По спросу», «Новая партия», рекомендации шага 1, «Найти SKU»,
«Заменить кластер».

Расчёт запускается в фоне (`start`), страница спрашивает `/api/job/status` раз в секунду. Внутри расчёта
код сообщает ход через `report(сделано, всего, что идёт)` — без передачи функции через все вызовы: репортёр
привязан к потоку. Вложенные расчёты (Новая партия → По спросу) получают свой кусок шкалы через `part(a, b)`.

Шкала честная на настоящих данных: проценты — по товарам и образцам, которые уже посчитаны, а «осталось ~» —
по скорости этого расчёта (время на один товар на вашей базе), не по таймеру.
"""
import threading
import time
import traceback
import uuid
from contextlib import contextmanager

_local = threading.local()
JOBS = {}
KEEP = 600          # готовый результат хранится 10 минут — страницу могли закрыть


def report(done, total=None, text=None):
    """Сделано done из total в текущем куске шкалы (total=None — только подпись)."""
    st = getattr(_local, "job", None)
    if st is None:
        return
    a, b = _local.ranges[-1] if _local.ranges else (0.0, 1.0)
    if total:
        frac = a + (b - a) * max(0.0, min(1.0, float(done) / float(total)))
        st["frac"] = max(st["frac"], min(frac, 0.995))
    if text is not None:
        st["text"] = text
    st["at"] = time.time()


@contextmanager
def part(a, b):
    """Вложенный расчёт занимает на шкале долю a…b текущего куска."""
    if getattr(_local, "job", None) is None:
        yield
        return
    pa, pb = _local.ranges[-1] if _local.ranges else (0.0, 1.0)
    _local.ranges.append((pa + (pb - pa) * a, pa + (pb - pa) * b))
    try:
        yield
    finally:
        report(1, 1)                    # конец своего куска шкалы, а не всей
        _local.ranges.pop()


def start(title, fn, setup=None, errors=(Exception,)):
    """Запустить fn() в фоне; setup() — в начале потока (например, выбрать магазин). Возвращает id задачи."""
    _gc()
    jid = uuid.uuid4().hex[:10]
    st = {"id": jid, "title": title, "state": "run", "frac": 0.0, "text": "", "began": time.time(),
          "at": time.time(), "result": None, "error": None}
    JOBS[jid] = st

    def run():
        _local.job, _local.ranges = st, []
        try:
            if setup:
                setup()
            st["result"] = fn()
            st["state"] = "done"
        except errors as e:
            st["error"], st["state"] = str(e), "error"
        except Exception as e:
            traceback.print_exc()
            st["error"], st["state"] = f"Внутренняя ошибка: {e}", "error"
        finally:
            st["frac"] = 1.0 if st["state"] == "done" else st["frac"]
            st["ended"] = time.time()
            _local.job, _local.ranges = None, []

    threading.Thread(target=run, daemon=True, name="job-" + jid).start()
    return jid


def status(jid):
    st = JOBS.get(str(jid or ""))
    if not st:
        return {"state": "gone"}
    now = time.time()
    el = (st.get("ended") or now) - st["began"]
    f = st["frac"]
    # осталось — по скорости этого расчёта, когда пройдено достаточно, чтобы ей верить
    left = round(el * (1 - f) / f) if st["state"] == "run" and f >= 0.08 and el >= 2 else None
    out = {"state": st["state"], "pct": round(100 * f, 1), "text": st["text"], "elapsed": round(el, 1),
           "left": left, "title": st["title"]}
    if st["state"] == "done":
        out["result"] = st["result"]
    if st["state"] == "error":
        out["error"] = st["error"]
    return out


def _gc():
    now = time.time()
    for k, st in list(JOBS.items()):
        if st["state"] != "run" and now - st.get("ended", now) > KEEP:
            JOBS.pop(k, None)
