import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import ozon_data_fixture as F          # noqa: E402

CL = [{"id": i, "name": n} for i, n in F.CLUSTERS]
TODAY = date(2026, 12, 8)


def test_fill_level_and_zero_for_overstocked():
    L, ideal = DM.fill_level({"a": 10, "b": 5, "c": 1}, {"a": 0, "b": 0, "c": 100}, 150)
    assert round(L, 3) == 10.0
    assert round(ideal["a"]) == 100 and round(ideal["b"]) == 50 and ideal["c"] == 0


def test_round_boxes_multiples_and_dump():
    out = DM.round_boxes({"a": 47.0, "b": 33.0, "c": 20.0}, 100, 20, ["a", "b", "c"], dump="a")
    assert sum(out.values()) == 100
    assert all(v % 20 == 0 for k, v in out.items())
    out = DM.round_boxes({"a": 50.0, "b": 50.0}, 105, 20, ["a", "b"], dump="b")
    assert out == {"a": 60, "b": 45} or out == {"a": 40, "b": 65} or sum(out.values()) == 105
    assert sum(out.values()) == 105


def test_match_cluster():
    assert DM.match_cluster("Москва", CL)["id"] == "4039"
    assert DM.match_cluster("Санкт-Петербург и СЗО", CL)["id"] == "4002"
    assert DM.match_cluster("Беларусь", CL) is None


def test_plan_from_ozon_data():
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 600, "box_size": 20, "multiple": True,
                                            "name": "64 ГБ"}], CL, rules={}, today=TODAY, path=path)
        p = r["products"][0]
        send = {next(c["name"] for c in CL if c["id"] == k): v for k, v in p["send"].items()}
        assert sum(send.values()) == 600
        assert all(v % 20 == 0 for v in send.values())
        assert send["Москва, МО и Дальние регионы"] > send["Екатеринбург"] > 0
        # Новосибирск по cluster_map → Екатеринбург: спрос Екб ≈ 4 + 2
        assert 5 < p["rows"]["4040"]["demand"] < 7
        # Беларусь нет в правилах — отдан туда, откуда возили (Москва), с предупреждением
        assert any("Беларусь" in w for w in r["warnings"])
        # Калининград: заказов нет, но min_share 0.8%
        assert p["rows"]["4060"]["demand"] > 0


def test_out_of_stock_days_skipped():
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY, gap=(1, 10))
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 100}], CL, rules={}, today=TODAY, path=path)
        p = r["products"][0]
        assert any("не было в наличии" in w for w in r["warnings"])
        assert 9 < p["rows"]["4039"]["demand"] < 13          # без провала из-за отсутствия товара


def test_rules_check():
    try:
        DM.check_rules({"nonsense": 1})
        assert False
    except DM.DemandError:
        pass
    r = DM.check_rules({"lead_time_days": 3})
    assert r["lead_time_days"] == 3 and r["half_life_days"] == 14


def test_skip_cluster():
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        prods = [{"sku": "1000000064", "qty": 600, "box_size": 20, "multiple": True, "name": "64 ГБ"}]
        r = DM.plan({"client_id": "123"}, prods, CL, rules={}, today=TODAY, path=path, skip=["4039"])
        p = r["products"][0]
        assert "4039" not in p["send"] and sum(p["send"].values()) == 600
        assert p["rows"]["4039"]["skip"] and p["rows"]["4039"]["demand"] > 0
        assert r["skip"] == ["4039"]


def test_purchase_boxes():
    out, lay = DM.assign_boxes({"a": 100.0, "b": 50.0, "c": 3.0}, [24, 24, 24, 42, 16, 16, 16], ["a", "b", "c"])
    assert sum(out.values()) == 162 and "c" not in out
    assert all(sum(n * q for n, q in lay[k]) == out[k] for k in out)
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        prods = [{"sku": "1000000064", "qty": 204, "boxes": [[3, 24], [1, 42], [6, 15]], "name": "64 ГБ"}]
        p = DM.plan({"client_id": "123"}, prods, CL, rules={}, today=TODAY, path=path)["products"][0]
        assert sum(p["send"].values()) == 204
        sizes = sorted(q for k in p["layouts"] for n, q in p["layouts"][k] for _ in range(n))
        assert sizes == sorted([24] * 3 + [42] + [15] * 6)
