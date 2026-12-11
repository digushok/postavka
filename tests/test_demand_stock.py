"""«По спросу»: остатки и поступления (3.8.0) — когда «в пути» станет доступно, неизвестный остаток,
«Закуплено N» раскладывается целиком, возвраты по виду товара. Данные — из аудита 09–11.12.2026."""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import ozon_data_fixture as F          # noqa: E402

CL = [{"id": i, "name": n} for i, n in F.CLUSTERS]
EKB, MSK, SPB = "4040", "4039", "4002"
T = date(2026, 12, 9)


def _orders(per_day, days=60):
    """Ровный спрос: {кластер: шт/день} каждый день окна (кластер доставки = кластер отгрузки)."""
    out = []
    for i in range(1, days + 1):
        d = (T - timedelta(days=i)).isoformat()
        for name, q in per_day.items():
            out.append((d, name, name, 0, q))
    return out


def _daily(days=60):
    return {(T - timedelta(days=i)).isoformat(): 1000 for i in range(1, days + 1)}


def _run(per_day, stock_rows, prod, rules=None, **kw):
    R = DM.merged_rules(dict({"min_share": {}, "local_uplift": {}, "min_units_per_cluster": 0}, **(rules or {})))
    w = []
    r = DM.plan_sku(dict({"sku": "6101730250", "qty": 0, "name": "MagSafe"}, **prod), CL, R, _orders(per_day),
                    _daily(), stock_rows, T, w, **kw)
    r["warnings"] = w
    return r


# Discon, MagSafe 6101730250, Екатеринбург, снимок 09.12.2026: в наличии 1, в транзите 210, возвраты 0;
# спрос 8,797 шт/день, до приезда 7 дн., покрытие после приезда 30 дн., закупка — до штуки
MAG = [("Екатеринбург", 1, 0, 0, 210, 0, None, 0)]


def test_magsafe_undated_transit_now_is_old_arithmetic():
    r = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1})
    e = r["rows"][EKB]
    assert abs(e["demand"] - 8.797) < 1e-9
    assert abs(e["arrival"] - 149.4) < 0.06                      # 1 + 210 − 8,797 × 7 = 149,421
    assert r["qty"] == 115 and r["undated_mode"] == "now" and r["undated_total"] == 210
    assert r["alt"] == {"mode": "never", "need": 264, "qty": 264}


def test_magsafe_undated_transit_never():
    r = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1}, undated="never")
    assert r["rows"][EKB]["arrival"] == 0                         # 1 шт продана в первый день, долга нет
    assert r["qty"] == 264 and r["alt"]["mode"] == "now" and r["alt"]["qty"] == 115


def test_magsafe_known_date_exactly_at_arrival():
    """210 шт стали доступны ровно в день приезда: к нему от 1 шт осталось 0 (не −60,6), приход дня — до продаж
    дня, в кластере 210 шт; довезти 8,797 × 30 − 210 = 53,9 → 54. Без «в пути» без даты оба допущения равны."""
    inflow = [{"cluster_id": EKB, "date": (T + timedelta(days=7)).isoformat(), "qty": 210, "stage": "в пути"}]
    for mode in ("now", "never"):
        r = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1}, inflows=inflow, undated=mode)
        e = r["rows"][EKB]
        assert e["arrival"] == 210 and e["dated"] == 210 and e["undated"] == 0
        assert r["qty"] == 54 and r["alt"] is None


def test_stock_at_day_boundary():
    # приход дня T — до продаж дня T; приход позже T — не в остатке к T
    assert DM.stock_at(10, [(0, 5), (3, 100)], 3) == 100
    assert DM.stock_at(10, [(0, 5), (4, 100)], 3) == 0
    assert DM.stock_at(10, [(0, 50), (2, 10)], 3) == 30            # 50 − 20 + 10 − 10


def test_part_with_date_counted_the_same_in_both_assumptions():
    """В пути 210, из них 100 — своя заявка с датой (день приезда): обе раскладки одинаково берут эти 100."""
    inflow = [{"cluster_id": EKB, "date": (T + timedelta(days=7)).isoformat(), "qty": 100}]
    now = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1}, inflows=inflow, undated="now")
    nev = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1}, inflows=inflow, undated="never")
    assert now["rows"][EKB]["dated"] == nev["rows"][EKB]["dated"] == 100
    assert now["rows"][EKB]["undated"] == 110
    assert abs(now["rows"][EKB]["arrival"] - 149.4) < 0.06         # (1 + 110 − 61,6) + 100
    assert nev["rows"][EKB]["arrival"] == 100                      # 0 + 100
    assert now["qty"] == 115 and nev["qty"] == 164


def test_own_orders_not_counted_over_snapshot():
    """Заявок с датой больше, чем «в пути» в снимке, — не сверх снимка (двойного счёта нет), ранние убираются."""
    inflow = [{"cluster_id": EKB, "date": (T + timedelta(days=2)).isoformat(), "qty": 150},
              {"cluster_id": EKB, "date": (T + timedelta(days=9)).isoformat(), "qty": 150}]
    r = _run({"Екатеринбург": 8.797}, MAG, {"days": 30, "buy_step": 1}, inflows=inflow)
    e = r["rows"][EKB]
    assert e["dated"] == 210 and e["undated"] == 0
    assert [x["qty"] for x in e["inflows"]] == [60, 150]
    assert any("больше, чем «в пути»" in w for w in r["warnings"])


def test_bought_100_spread_entirely():
    """Два кластера, спрос по 1 шт/день, доставка 0, покрытие 30, коробка 1, в наличии 21 и 100: на срок — 9 шт
    в первый; «Закуплено 100» — ровно 100, первому больше (камера айсикамм 6150665513: на срок 9, вписано 100)."""
    per = {"Москва, МО и Дальние регионы": 1, "Екатеринбург": 1}
    st = [("Москва, МО и Дальние регионы", 21, 0, 0, 0, 0, None, 0), ("Екатеринбург", 100, 0, 0, 0, 0, None, 0)]
    r = _run(per, st, {"days": 30, "buy_step": 1}, rules={"lead_time_days": 0})
    assert r["qty"] == 9 and r["send"] == {MSK: 9}
    r = _run(per, st, {"qty": 100}, rules={"lead_time_days": 0})
    assert sum(r["send"].values()) == 100 and r["send"][MSK] > r["send"].get(EKB, 0) > 0


def _two(inflow_day):
    per = {"Москва, МО и Дальние регионы": 2, "Екатеринбург": 2}
    st = [("Москва, МО и Дальние регионы", 10, 0, 0, 50, 0, None, 0), ("Екатеринбург", 10, 0, 0, 0, 0, None, 0)]
    inflow = [{"cluster_id": MSK, "date": (T + timedelta(days=inflow_day)).isoformat(), "qty": 50}]
    return _run(per, st, {"qty": 60}, rules={"lead_time_days": 3}, inflows=inflow, skip={SPB})


def test_early_inflow_gives_more_to_other_cluster():
    r = _two(5)                                  # 50 шт придут в Москву на 2-й день после приезда
    assert sum(r["send"].values()) == 60
    assert r["send"][EKB] > r["send"].get(MSK, 0)
    assert SPB not in r["send"]


def test_inflow_after_horizon_gives_equal_shares():
    r = _two(400)                                # придут через год — за горизонтом, не помогают
    assert sum(r["send"].values()) == 60
    assert abs(r["send"][EKB] - r["send"][MSK]) <= 1
    assert SPB not in r["send"]


def _db(d, snapshot):
    """База с двумя камерами и одинаковыми заказами: у 5443963138 в последнем снимке — явные нули (snapshot=True)
    или снимков нет вовсе (False); у соседнего товара снимок есть всегда (значит, снимок магазина собран)."""
    path = F.build(d, sku=[5443963138, 5443691361], today=T, shop="Discon", client_id="1")
    c = sqlite3.connect(path)
    if snapshot:
        c.execute("UPDATE snap_stock_cluster SET available = 0 WHERE sku = 5443963138 AND date_msk = '2026-12-08'")
    else:
        c.execute("DELETE FROM snap_stock_cluster WHERE sku = 5443963138")
    c.commit()
    c.close()
    return path


def _cam(path, today=T, **kw):
    return DM.plan({"client_id": "1"}, [{"sku": "5443963138", "qty": 0, "days": 30, "name": "ICsee 12 МП"}], CL,
                   rules={}, today=today, path=path, **kw)["products"][0]


def test_no_snapshot_is_unknown_not_zero():
    with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
        zero = _cam(_db(d1, True))
        none = _cam(_db(d2, False))
    assert zero["stock_state"] == "ok" and zero["stock_known"] and zero["stock_date"] == "2026-12-08"
    assert zero["rows"][MSK]["stock"] == "snap" and zero["rows"][MSK]["now"] == 0
    assert none["stock_state"] == "none" and not none["stock_known"] and none["stock_date"] is None
    assert none["rows"][MSK]["stock"] == "unknown"
    assert any("остаток неизвестен" in w for w in none["warnings"])
    assert not any("остаток неизвестен" in w for w in zero["warnings"])
    # заказы те же, количество близко (у «нуля» последний день без товара не в спросе), а статус — разный
    assert zero["qty"] > 0 and none["qty"] > 0 and abs(zero["qty"] - none["qty"]) <= 0.1 * none["qty"]


def test_stale_snapshot_is_unknown():
    with tempfile.TemporaryDirectory() as d:
        path = _db(d, True)
        c = sqlite3.connect(path)
        c.execute("DELETE FROM snap_stock_cluster WHERE sku = 5443963138 AND date_msk >= '2026-12-07'")
        c.commit()
        c.close()
        p = _cam(path)
    assert p["stock_state"] == "stale" and p["sku_last"] == "2026-12-06"
    assert any("остаток неизвестен" in w and "06.12" in w for w in p["warnings"])


def test_future_snapshot_does_not_change_past_calc():
    with tempfile.TemporaryDirectory() as d:
        path = _db(d, True)
        before = _cam(path)
        c = sqlite3.connect(path)
        for k in range(0, 3):                    # снимки 09–11.12 с большим остатком — после даты расчёта 08.12
            day = (T + timedelta(days=k)).isoformat()
            c.execute("INSERT INTO snap_stock_cluster VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      ("Discon", day, 5443963138, 4039, 1, "Москва, МО и Дальние регионы", 500, 0, 0, 0, 0, 1, 0))
        c.commit()
        c.close()
        after = _cam(path, today=T - timedelta(days=1))
        same = _cam(path, today=T - timedelta(days=1))
        later = _cam(path)
    assert after["stock_date"] <= "2026-12-08" and after["rows"][MSK]["now"] == 0
    assert after["qty"] == same["qty"]
    assert before["stock_date"] == "2026-12-08"
    assert later["stock_date"] == "2026-12-09" and later["rows"][MSK]["now"] == 500


def test_returns_share_by_kind_and_shop():
    R = DM.merged_rules({})
    assert DM.returns_share({"name": "Повербанк MagSafe 10000 мАч USB-C"}, R) == (0.88, "повербанки")
    assert DM.returns_share({"full_name": "Карта памяти microSD 64 ГБ"}, R)[0] == 0.34
    assert DM.returns_share({"full_name": "Флешка USB 3.0 32 ГБ"}, R)[0] == 0.17
    assert DM.returns_share({"full_name": "Камера видеонаблюдения ICsee 12 МП, слот для карты памяти"}, R)[0] == 0.98
    assert DM.returns_share({"full_name": "Геймпад беспроводной USB"}, R)[0] == 0.98
    assert DM.returns_share({"full_name": "Наушники"}, R) == (0.45, "общая настройка")
    assert DM.returns_share({"full_name": "Повербанк", "returns_factor": 0.5}, R) == (0.5, "у товара")
    b = DM.shop_returns(R, {}, "birshop")
    assert DM.returns_share({"name": "pb 5 черный"}, b)[0] == 0.42
    assert DM.shop_returns(R, {"returns_by_kind": {"powerbank": 0.6}}, "birshop") is R
    assert DM.merged_rules({"returns_by_kind": {"powerbank": 0.6}})["returns_by_kind"]["card"] == 0.34


def test_returns_rules_check():
    for bad in ({"returns_by_kind": {"card": 2}}, {"undated_transit": "maybe"}):
        try:
            DM.check_rules(bad)
            assert False
        except DM.DemandError:
            pass
