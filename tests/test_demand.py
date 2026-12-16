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
        assert p["low_own_k"]["Казань"] == 1.3                # полных дней нет — × low_own_uplift
        assert 2.0 < p["rows"]["4042"]["demand"] < 3.4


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


# --- 2.18.0: цена для покупателя, распродажи, кластер без своего товара, возвраты у товара ---
T10 = date(2026, 12, 10)
MSK = "Москва, МО и Дальние регионы"
REG1 = [  # регистратор1 (Discon): (дата, заказов, «платит», ₽)
    ("2026-11-01", 116, 1901), ("2026-11-02", 136, 1875), ("2026-11-03", 168, 1825),
    ("2026-11-04", 114, 1926), ("2026-11-05", 105, 1939), ("2026-11-06", 94, 1922),
    ("2026-11-07", 86, 1935), ("2026-11-08", 75, 1926), ("2026-11-09", 101, 1929),
    ("2026-11-10", 136, 1895), ("2026-11-11", 202, 1702), ("2026-11-12", 209, 1559),
    ("2026-11-13", 211, 1628), ("2026-11-14", 198, 1628), ("2026-11-15", 179, 1683),
    ("2026-11-16", 179, 1701), ("2026-11-17", 165, 1710), ("2026-11-18", 157, 1692),
    ("2026-11-19", 96, 1882), ("2026-11-20", 113, 1884), ("2026-11-21", 95, 1771),
    ("2026-11-22", 56, 1789), ("2026-11-23", 63, 1787), ("2026-11-24", 62, 1816),
    ("2026-11-25", 57, 1702), ("2026-11-26", 83, 1709), ("2026-11-27", 108, 1625),
    ("2026-11-28", 90, 1608), ("2026-11-29", 116, 1633), ("2026-11-30", 126, 1652),
    ("2026-12-01", 114, 1644), ("2026-12-02", 151, 1606), ("2026-12-03", 137, 1636),
    ("2026-12-04", 108, 1633), ("2026-12-05", 106, 1666), ("2026-12-06", 73, 1834),
    ("2026-12-07", 82, 1892), ("2026-12-08", 76, 1921), ("2026-12-09", 75, 1935),
]
ONE = {"min_share": {}, "local_uplift": {}}                     # один кластер — без поправок


def _one(d, rows, rules=None, name="Видеорегистратор", prod=None, snaps=None):
    orders = [(dt, MSK, MSK, q, p) for dt, q, p in rows]
    snaps = snaps if snaps is not None else [(dt, MSK, 1000) for dt, *_ in rows]
    path = F.build_rows(d, orders, snaps, name=name)
    pr = dict({"sku": "1000000064", "qty": 1000}, **(prod or {}))
    return DM.plan({"client_id": "123"}, [pr], CL, rules=dict(ONE, **(rules or {})), today=T10, path=path)


def test_reg1_price_band_weights():
    """Регистратор1: дни с «платит» дальше ±10% от текущей (1 935 ₽) — с весом price_off_weight."""
    got = {}
    with tempfile.TemporaryDirectory() as d:
        for w in (0, 0.3, 1):
            r = _one(d, REG1, {"price_off_weight": w, "sale_day_weight": 1 if w == 1 else 0.3})
            p = r["products"][0]
            got[w] = p["rows"]["4039"]["demand"]
        assert p["price"]["now"] == 1935 and p["price"]["in_band"] == 20 and p["price"]["off"] == 19
    assert abs(got[0] - 85.7) < 0.1                            # только дни «в коридоре»
    assert abs(got[0.3] - 97.1) < 0.1
    assert abs(got[1] - 109.4) < 0.1                           # как было (по всем дням)


def test_price_not_for_cards_and_flash():
    with tempfile.TemporaryDirectory() as d:
        p = _one(d, REG1, name="Карта памяти microSD 64 ГБ")["products"][0]
    assert p["price"] is None and abs(p["rows"]["4039"]["demand"] - 109.4) < 2


def test_price_changed_recently_warns_without_weights():
    rows = [(dt, q, p if dt < "2026-12-05" else 2500) for dt, q, p in REG1]   # 5 дней с новой ценой
    with tempfile.TemporaryDirectory() as d:
        r = _one(d, rows)
    p = r["products"][0]
    assert p["price"]["applied"] is False and p["price"]["in_band"] == 5
    assert any("недавно менялась" in w for w in r["warnings"])


def _flat(per_day=60, boost=None, price=1500):
    out = []
    for i in range(60, 0, -1):
        dt = (T10 - timedelta(days=i)).isoformat()
        out.append((dt, round(per_day * ((boost or {}).get(dt, 1))), price))
    return out


def test_ozon_sales_weighted_down():
    """ДЖ1-подобный ряд: 27–30.11 и 11.11 — ×1,5 заказов; с весом 0,3 спрос почти как без них."""
    boost = {"2026-11-11": 1.5, **{f"2026-11-{x}": 1.5 for x in (27, 28, 29, 30)}}
    with tempfile.TemporaryDirectory() as d:
        r = _one(d, _flat(boost=boost))
        dem = r["products"][0]["rows"]["4039"]["demand"]
        r1 = _one(d, _flat(boost=boost), {"sale_day_weight": 1})
    assert abs(dem - 60) < 1.5 and r1["products"][0]["rows"]["4039"]["demand"] > dem + 1
    assert any("распродажи Озона учтены с весом 0,3: 11.11, 27–30.11" in w for w in r["warnings"])


def _kazan(no_stock_days):
    """Москва 50/д, Казань 10/д со своим товаром; без него — 4/д из Москвы. Без товара — самые старые дни."""
    orders, snaps = [], []
    for i in range(60, 0, -1):
        dt = (T10 - timedelta(days=i)).isoformat()
        own = i <= 60 - no_stock_days
        orders.append((dt, MSK, MSK, 50, None))
        orders.append((dt, "Казань", "Казань" if own else MSK, 10 if own else 4, None))
        snaps += [(dt, MSK, 1000), (dt, "Казань", 100 if own else 0)]
    return orders, snaps


def test_kazan_50_days_without_own_stock_counted_by_full_days():
    with tempfile.TemporaryDirectory() as d:
        o, s = _kazan(50)
        path = F.build_rows(d, o, s)
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 1000}], CL, rules=ONE, today=T10, path=path)
    p = r["products"][0]
    assert abs(p["rows"]["4042"]["demand"] - 10) < 0.3
    assert any("по немногим дням со своим товаром" in w and "по 10 дн." in w for w in r["warnings"])


def test_kazan_57_days_without_own_stock_uplift():
    with tempfile.TemporaryDirectory() as d:
        o, s = _kazan(57)
        path = F.build_rows(d, o, s)
        r = DM.plan({"client_id": "123"}, [{"sku": "1000000064", "qty": 1000}], CL, rules=ONE, today=T10, path=path)
    p = r["products"][0]
    assert p["low_own_k"] == {"Казань": 1.3}
    # по всем дням с весом давности (3 свежих полных дня по 10 весят больше) ≈ 4,96 → × 1,3 ≈ 6,45
    assert 6.2 < p["rows"]["4042"]["demand"] < 6.7
    assert any("полных дней меньше 7" in w for w in r["warnings"])


def test_returns_factor_per_product():
    with tempfile.TemporaryDirectory() as d:
        p0 = _plan(d, returns={MSK: 100})["products"][0]
        path = os.path.join(d, "ozon.db")
        p1 = DM.plan({"client_id": "123"}, [dict(PROD[0], returns_factor=0.9)], CL, rules={}, today=TODAY,
                     path=path)["products"][0]
    assert p0["returns_factor"] == 0.45 and p1["returns_factor"] == 0.9
    assert abs(p1["rows"]["4039"]["arrival"] - p0["rows"]["4039"]["arrival"] - 45) < 0.2


def _add_categories(path, rows):
    import sqlite3
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE dim_product (shop TEXT, product_id INTEGER, sku INTEGER, offer_id TEXT, name TEXT,
            description_category_id INTEGER, type_id INTEGER, created_at TEXT);
        CREATE TABLE dim_category (description_category_id INTEGER, category_name TEXT, type_id INTEGER,
            type_name TEXT, collected_at TEXT);""")
    for i, (sku, tid, tname) in enumerate(rows):
        c.execute("INSERT INTO dim_product VALUES ('M1', ?, ?, 'A', 'x', 1, ?, '2026-01-01')", (i, sku, tid))
        c.execute("INSERT INTO dim_category VALUES (1, 'Электроника', ?, ?, '')", (tid, tname))
    c.commit()
    c.close()


def test_recommend_days_by_category():
    # рекомендованное количество в шаге 1: дни — по категории Озона (rec_days_by_cat), иначе rec_days
    with tempfile.TemporaryDirectory() as d:
        path = F.build(d, today=TODAY)
        prof = {"client_id": "123", "products": {"1000000064": {"buy_step": 10}}}
        r30 = DM.recommend(prof, ["1000000064"], CL, rules={}, today=TODAY, path=path)["1000000064"]
        assert r30["days"] == 30 and r30["category"] == DM.OTHER_CAT and r30["qty"] % 10 == 0 and r30["qty"] > 0
        _add_categories(path, [(1000000064, 7, "Карта памяти")])
        assert DM.categories(prof, path=path) == [{"name": "Карта памяти", "skus": 1}]
        r = DM.recommend(prof, [{"sku": "1000000064"}], CL, rules={"rec_days_by_cat": {"Карта памяти": 60}},
                         today=TODAY, path=path)["1000000064"]
        assert r["days"] == 60 and r["category"] == "Карта памяти" and r["qty"] > r30["qty"]
        # то же, что «По спросу» на 60 дней
        p = DM.plan(prof, [{"sku": "1000000064", "qty": 0, "days": 60, "buy_step": 10}], CL, rules={},
                    today=TODAY, path=path)["products"][0]
        assert p["qty"] == r["qty"]
        # остаток для подписи «в наличии · в пути» — сумма по кластерам
        assert r["stock_now"] == sum(x["now"] for x in p["rows"].values()) and r["stock_now"] > 0
        assert r["stock_way"] == sum(x["way"] for x in p["rows"].values())
        assert DM.recommend(prof, ["~64 ГБ", ""], CL, rules={}, today=TODAY, path=path) == {}
        # товар в продаже — рекомендация действует сразу; без заказов — только подсказка (sold=False)
        assert r["sold"] is True
        assert DM.recommend(prof, ["1000000999"], CL, rules={}, today=TODAY, path=path)["1000000999"]["sold"] is False


def test_recommend_rules_check():
    for bad in ({"rec_days": 0}, {"rec_days_by_cat": {"Карта памяти": 0}}, {"rec_days_by_cat": []}):
        try:
            DM.check_rules(bad)
            assert False, bad
        except DM.DemandError:
            pass
    assert DM.rec_days_for(DM.check_rules({"rec_days": 20}), "Флешки") == 20
    assert DM.category_of({}, "1", "USB флешка 64 ГБ") == "Флешки"
