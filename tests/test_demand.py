import os
import sys
import tempfile
from datetime import date, timedelta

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


EKB = "4040"
PROD = [{"sku": "1000000064", "qty": 600, "box_size": 20, "multiple": True, "name": "64 ГБ"}]


def _plan(d, rules=None, **kw):
    path = F.build(d, today=TODAY, **kw)
    return DM.plan({"client_id": "123"}, PROD, CL, rules=rules or {}, today=TODAY, path=path)


def test_partial_days_in_cluster_not_counted():
    # 20 дней в Екатеринбурге не было товара — заказов туда (и в Новосибирск) втрое меньше
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d, cluster_gap=("Екатеринбург", (1, 20)))
        p = r["products"][0]
        assert 5 < p["rows"][EKB]["demand"] < 7.5             # как без провала: 4 + 2
        assert p["partial_days"]["Екатеринбург"] >= 20
        assert any("неполные дни" in w for w in r["warnings"])
        r0 = _plan(d, rules={"partial_day_pct": 0}, cluster_gap=("Екатеринбург", (1, 20)))
        # без порога всё равно отбрасываются дни с нулём — а «закончился за день» ловится по следующему снимку
        assert r0["products"][0]["rows"][EKB]["demand"] > 5


def test_partial_days_fallback_when_cluster_never_stocked():
    # в Казани товара не было никогда — дни не выкидываются, спрос как есть, но с пометкой «занижен»
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d)
        p = r["products"][0]
        assert "Казань" not in p["partial_days"] and p["low_own"]["Казань"] >= 50
        assert any("почти не было своего товара" in w and "Казань" in w for w in r["warnings"])
        assert 1.5 < p["rows"]["4042"]["demand"] < 2.6


def test_returns_count_in_stock_partly():
    with tempfile.TemporaryDirectory() as d:
        p = _plan(d, returns={"Москва, МО и Дальние регионы": 100})["products"][0]
        m = p["rows"]["4039"]
        assert m["ret"] == 100
        lead = DM.DEFAULT_RULES["lead_time_days"]
        assert abs(m["arrival"] - max(0, m["now"] + m["way"] + 45 - m["demand"] * lead)) < 0.2


def test_blocked_clusters_and_bans():
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d, rules={"skip_clusters": ["Казань"],
                            "cluster_bans": [{"cluster": "Ростов", "from": "2026-12-10", "to": "2026-12-20",
                                              "reason": "нет мест"},
                                             {"cluster": "Самара", "from": "2026-11-01", "to": "2026-11-05"}]})
        p = r["products"][0]
        assert "4042" not in p["send"] and "4007" not in p["send"]
        assert set(r["blocked"]) == {"4042", "4007"} and "нет мест" in r["blocked"]["4007"]
        assert sum(p["send"].values()) == 600 and r["skip"] == []


def test_calendar_weight_and_after_days():
    rules = DM.check_rules({"exclusions": [
        {"sku": "*", "from": "2026-11-11", "to": "2026-11-11", "after_days": 2},
        {"sku": "1", "from": "2026-11-20", "to": "2026-11-21", "weight": 0.5}]})
    assert DM.day_weight(rules, "1", "2026-11-13") == 0 and DM.day_weight(rules, "1", "2026-11-14") == 1
    assert DM.day_weight(rules, "1", "2026-11-21") == 0.5 and DM.day_weight(rules, "2", "2026-11-21") == 1
    for bad in ({"from": "2026-11-11", "to": "x"}, {"from": "2026-11-11", "to": "2026-11-12", "weight": 2}):
        try:
            DM.check_rules({"exclusions": [bad]})
            assert False
        except DM.DemandError:
            pass


def test_cancel_warning():
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d, cancel_to="Казань")
        assert any("Казань" in w and "отмен" in w for w in r["warnings"])
        assert not any("Москва" in w and "отмен" in w for w in r["warnings"])


def test_uplift_estimate():
    rows = []
    for wk in range(8):                       # 4 недели товар в Самаре (доля 20%), 4 — возили из Москвы (10%)
        d = (date(2026, 9, 7) + timedelta(days=7 * wk)).isoformat()
        local = wk < 4
        rows.append((1, d, "Самара", "Самара" if local else "Москва", 20 if local else 10))
        rows.append((1, d, "Москва", "Москва", 80 if local else 90))
    est = DM.uplift_estimate(rows, CL)
    assert est["Самара"]["estimate"] == 1.7 and est["Самара"]["weeks_local"] == 4     # 20% / 10% = 2, но не больше 1,7
    assert est["Самара"]["share_local"] == 20 and est["Самара"]["share_remote"] == 10
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d)
        assert r["uplift_estimate"]["Самара"]["applied"] == 1.25


def test_ban_only_on_arrival_day():
    # поставка приезжает 15.12 (сегодня 08.12 + 7): запрет 04.12 уже не мешает, 16.12 — мешает (±1 день)
    with tempfile.TemporaryDirectory() as d:
        r = _plan(d, rules={"cluster_bans": [{"cluster": "Ростов", "from": "2026-12-04", "to": "2026-12-04"},
                                             {"cluster": "Казань", "from": "2026-12-16", "to": "2026-12-16"}]})
        assert set(r["blocked"]) == {"4042"}


def test_uplift_only_for_days_without_own_stock():
    with tempfile.TemporaryDirectory() as d:
        p = _plan(d)["products"][0]                         # в Самаре своего товара не было — надбавка целиком
        assert p["uplift"]["Самара"] == 1.25
        p = _plan(d, stock={"Москва, МО и Дальние регионы": 100, "Екатеринбург": 10, "Самара": 30})["products"][0]
        assert p["uplift"]["Самара"] == 1.0                 # свой товар был все дни — эффект уже в спросе


def test_days_total_without_lead_time():
    with tempfile.TemporaryDirectory() as d:
        p = _plan(d)["products"][0]
        m = p["rows"]["4039"]
        assert m["days_total"] > m["days_after"] > 0


# --- аудит 10.12.2026: спрос по кластерам ---
def _dbc(orders, daily_stock=None, by_cluster=None, rules=None):
    R = DM.merged_rules(rules or {})
    return DM.demand_by_cluster(orders, daily_stock or {}, R, "1", TODAY, CL, by_cluster)


W = DM.merged_rules({})["demand_window_days"]


def _days(n=None):
    n = n or W
    return [(TODAY - timedelta(days=i)).isoformat() for i in range(1, n + 1)]


def test_order_from_a_to_b_is_demand_of_b():
    """Заказ отгружен из кластера А (Москва) в кластер Б (Казань) — спрос у Б, у А — нет."""
    orders = [(d, "Казань", "Москва, МО и Дальние регионы", 0, 3) for d in _days()]
    dem, canc, src, *_ = _dbc(orders)
    assert set(dem) == {"Казань"} and abs(dem["Казань"] - 3) < 1e-9
    assert src["Казань"] == {"Москва, МО и Дальние регионы": 3.0 * W}


def test_cancelled_units_count_as_demand():
    """2 отменённые штуки в день входят в спрос (count_cancelled = true), в отменах — видны."""
    orders = [x for d in _days() for x in ((d, "Казань", "Казань", 0, 3), (d, "Казань", "Казань", 1, 2))]
    dem, canc, *_ = _dbc(orders)
    assert abs(dem["Казань"] - 5) < 1e-9 and canc["Казань"] == [2.0 * W, 5.0 * W]
    dem, *_ = _dbc(orders, rules={"count_cancelled": False})
    assert abs(dem["Казань"] - 3) < 1e-9


def test_missing_snapshot_is_no_data_not_zero():
    """Снимка остатка за день нет — «нет данных»: день не выкидывается как «товара не было»."""
    days = _days()
    orders = [(d, "Казань", "Казань", 0, 4) for d in days]
    gone = set(days[5:9])                                      # 4 дня без снимка
    daily = {d: 50 for d in days if d not in gone}
    bycl = [(d, "Казань", 50) for d in days if d not in gone]
    dem, canc, src, ndays, no_stock, partial, low_own, *_ = _dbc(orders, daily, bycl)
    assert no_stock == 0 and not partial and not low_own and ndays == W
    assert abs(dem["Казань"] - 4) < 1e-9


def test_days_before_first_snapshot_marked():
    """Дни до первых снимков остатков не очищены от дефицита — помечены в результате и в предупреждении."""
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY, snap_days=10)
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 100}], CL, rules={}, today=TODAY, path=path)
    p = r["products"][0]
    assert p.get("no_snap_days") == W - 10                     # снимки — только последние 10 дней окна
    assert any("до первых снимков остатков" in w for w in r["warnings"])


# --- «По спросу»: закупка на N дней ---
def test_buy_for_days_level_equals_days():
    """«Закуплено» пусто, вписано 30 дней: купить столько, чтобы после прихода везде хватило на 30 дней; кратно 10."""
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 0, "days": 30, "buy_step": 10}], CL,
                    rules={}, today=TODAY, path=path)
    p = r["products"][0]
    assert p["calc"]["days"] == 30 and p["qty"] % 10 == 0 and p["qty"] >= p["calc"]["need"] > 0
    assert p["qty"] - p["calc"]["need"] < 10
    assert sum(p["send"].values()) == p["qty"]
    assert 29 <= p["level_days"] <= 32


def test_buy_for_days_more_days_more_qty_and_given_qty_kept():
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        q = lambda days: DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 0, "days": days}], CL,
                                 rules={}, today=TODAY, path=path)["products"][0]["qty"]
        a, b = q(14), q(28)
        assert 0 < a < b
        # «Закуплено» вписано — дни не трогают количество
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 300, "days": 60}], CL, rules={},
                    today=TODAY, path=path)
        assert r["products"][0]["qty"] == 300 and r["products"][0]["calc"] is None


def test_buy_step_box_and_own_step():
    R = DM.merged_rules({"purchase_step": 5})
    assert DM.buy_step({}, R) == 5
    assert DM.buy_step({"buy_step": 10}, R) == 10
    assert DM.buy_step({"box_size": 24, "multiple": True}, R) == 24
    assert DM.buy_step({"buy_step": 10, "box_size": 24, "multiple": True}, R) == 120
    assert DM.buy_step({"buy_step": 10, "box_size": 24, "multiple": False}, R) == 10
