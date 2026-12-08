import os
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import newbatch as NB                  # noqa: E402
import ozon_data_fixture as F          # noqa: E402

CL = [{"id": i, "name": n} for i, n in F.CLUSTERS]
TODAY = date(2026, 12, 8)
GROUPS = [{"key": "2026-10-01", "start": date(2026, 10, 4), "variants": {"64 ГБ": 20, "128 ГБ": 30, "256 ГБ": 10},
           "out": {"128 ГБ": 9}},
          {"key": "2026-11-01", "start": date(2026, 11, 4), "variants": {"64 ГБ": 22, "128 ГБ": 33, "256 ГБ": 11}}]


def test_variant():
    assert NB.variant("Флешка USB 64 Гб черная") == "64 ГБ"
    assert NB.variant("Диск 1TB") == "1 ТБ"
    assert NB.variant("Кабель") is None


def test_groups_and_start():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        g = NB.groups({"client_id": "123"}, path=path)["groups"]
        assert [x["key"] for x in g] == ["2026-11-01", "2026-10-01"]
        assert g[0]["variants"] == ["64 ГБ", "128 ГБ", "256 ГБ"] and g[0]["name"] == "Флешка Тест"
        c = NB.DM.connect(path)
        G = NB._load_group(c, "M1", "2026-11-01")
        c.close()
        w = []
        assert NB.start_of(G, NB.DM.merged_rules({}), "2026-11-01", w)[0] == "2026-11-04"


def test_plan_new_batch():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        prods = [{"sku": "1", "qty": 0, "name": "64 ГБ"}, {"sku": "2", "qty": 0, "name": "128 ГБ", "box_size": 10,
                                                           "multiple": True},
                 {"sku": "3", "qty": 0, "name": "256 ГБ"}]
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-10-01", "2026-11-01"], rules={}, today=TODAY, path=path)
        P = {p["sku"]: p for p in r["products"]}
        assert 50 < r["peak"] < 75
        assert P["2"]["qty"] % 10 == 0 and P["2"]["qty"] > P["1"]["qty"] > P["3"]["qty"] > 0
        assert all(sum(p["send"].values()) == p["qty"] for p in r["products"])
        assert any("первым кончился 128 ГБ" in w for w in r["warnings"])
        # заданное количество не меняется
        prods[0]["qty"] = 100
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-11-01"], rules={}, today=TODAY, path=path)
        assert r["products"][0]["qty"] == 100 and sum(r["products"][0]["send"].values()) == 100


def test_launch_date_override_and_exclusion():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        rules = NB.DM.check_rules({"launch_dates": {"2026-11-01": "2026-11-06"},
                                   "exclusions": [{"group": "2026-11-01", "from": "2026-11-06", "to": "2026-11-07"}]})
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=rules, today=TODAY, path=path)
        assert r["refs"][0]["start"] == "2026-11-06" and r["refs"][0]["start_how"] == "задан вручную"
