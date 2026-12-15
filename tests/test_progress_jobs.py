"""Шкала долгих расчётов: расчёт «По спросу» в фоне сообщает ход по товарам, результат — тот же."""
import os
import sys
import tempfile
import time
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import ozon_data_fixture as F          # noqa: E402
import progress as PR                  # noqa: E402

CL = [{"id": i, "name": n} for i, n in F.CLUSTERS]
TODAY = date(2026, 12, 8)


def _wait(jid):
    for _ in range(400):
        st = PR.status(jid)
        if st["state"] != "run":
            return st
        time.sleep(0.02)
    raise AssertionError("расчёт не закончился")


def test_demand_plan_job_reports_progress():
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        prods = [{"sku": "1000000064", "qty": 100, "name": "64 ГБ"}, {"sku": "1000000128", "qty": 50, "name": "128 ГБ"}]
        seen = []
        orig = PR.report

        def spy(done, total=None, text=None):
            orig(done, total, text)
            st = next(iter(x for x in PR.JOBS.values() if x["state"] == "run"), None)
            if st:
                seen.append((st["frac"], st["text"]))
        PR.report = spy
        DM.PR.report = spy
        try:
            jid = PR.start("По спросу", lambda: DM.plan({"client_id": "123"}, prods, CL, rules={}, today=TODAY, path=path))
            st = _wait(jid)
        finally:
            PR.report = orig
            DM.PR.report = orig
        assert st["state"] == "done", st
        assert st["pct"] == 100
        direct = DM.plan({"client_id": "123"}, prods, CL, rules={}, today=TODAY, path=path)
        assert [p["qty"] for p in st["result"]["products"]] == [p["qty"] for p in direct["products"]]
        fr = [f for f, _ in seen]
        assert fr == sorted(fr) and fr[-1] < 1
        assert any("Товар 2 из 2" in t for _, t in seen)


def test_job_error_and_nested_parts():
    def bad():
        raise DM.DemandError("нет базы")
    st = _wait(PR.start("x", bad, errors=(DM.DemandError,)))
    assert st == {**st, "state": "error", "error": "нет базы"}

    def nested():
        with PR.part(0.5, 1.0):
            PR.report(1, 2, "половина второй половины")
            return PR._local.job["frac"]
    st = _wait(PR.start("y", nested))
    assert abs(st["result"] - 0.75) < 1e-9

    def after_part():
        with PR.part(0.0, 0.4):
            PR.report(1, 2)
        return PR._local.job["frac"]            # после куска — его конец (0,4), а не вся шкала
    st = _wait(PR.start("z", after_part))
    assert abs(st["result"] - 0.4) < 1e-9
    assert PR.status("нет-такой")["state"] == "gone"
    PR.report(1, 2)                     # вне расчёта — ничего не делает
