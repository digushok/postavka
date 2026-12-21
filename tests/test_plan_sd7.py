"""«Планирование» на партии birshop 7сд (SD7_REAL — по выгрузкам заказов пользователя, 20.12.2026): прогноз
партии в продаже — по последним 48 ч, опт и отмены отдельно, номер дня от старта = д1, время загрузки данных."""
import os
import sqlite3
import sys
import tempfile
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planning as PL                  # noqa: E402
import real_batches as RB              # noqa: E402
import ozon_data_fixture as F          # noqa: E402

T = date(2026, 12, 20)
PROF = {"id": "p1", "name": "birshop", "client_id": "123", "ozon_data_shop": "birshop", "calc_rules": {},
        "products": {}}


def _plan(**kw):
    with tempfile.TemporaryDirectory() as d:
        path, sold = RB.build_sd7(d, **kw)
        F.accept_all(path, "2026-12-13")
        r = PL.shop_plan(PROF, RB.CL, today=T, path=path)
    it = {x["key"]: x for x in r["items"]}["g:7сд"]
    return it, r, sold


def _vol(it):
    return {v["variant"]: v for v in it["volumes"]}


def test_sold_and_left_on_19_12():
    """1. Продано ≈ 2 575 ± 3%, остаток ≈ 2 425 ± 3%; время данных видно: заказы до 19.12 16:38."""
    it, r, _ = _plan()
    assert abs(it["sold"] - 2575) <= 2575 * 0.03
    assert abs(it["stock"]["total"] - 2425) <= 2425 * 0.03
    assert it["data_at"] == {"orders": "2026-12-19 16:38", "stock": "2026-12-19 16:40"}
    assert r["data_at"]["orders"] == "2026-12-19 16:38"


def test_batch_runs_out_not_26():
    """2. Партия кончится, когда продано plan_next_batch_pct % (5.3.0): при 75% — 21.12; 75% уже пройдено — по
    объёмам (кончились 40% спроса): 512 ГБ и 128 ГБ вечером 23.12, не 26.12."""
    it, _r, _ = _plan()
    assert it["runout"] == it["pct_dates"][75] == "2026-12-21" and it["end_how"] == "продано 75%"
    global PROF
    old = PROF
    PROF = dict(old, calc_rules={"plan_next_batch_pct": 50})          # 51% уже продано
    try:
        it, _r, _ = _plan()
    finally:
        PROF = old
    assert "уже продано" in it["end_how"]
    assert "2026-12-23 12:00" <= it["runout_at"] <= "2026-12-25 23:59"


def test_volume_dates():
    """3. 512 ГБ — не позже 24.12, 2 ТБ — не позже 26.12, 1 ТБ — не позже 30.12; «1 ТБ отстаёт» — подсказка."""
    it, _r, _ = _plan()
    v = _vol(it)
    assert v["512 ГБ"]["runout"] <= "2026-12-24"
    assert v["2 ТБ"]["runout"] <= "2026-12-26"
    assert v["1 ТБ"]["runout"] <= "2026-12-30"
    assert all(v[x]["runout"] <= "2026-12-25" for x in ("32 ГБ", "64 ГБ", "128 ГБ", "256 ГБ"))
    assert any(h.startswith("1 ТБ отстаёт") and "снизить цену" in h for h in it["lag"])
    assert any(h.startswith("1 ТБ отстаёт") for h in it["hints"])


def test_bulk_reduces_stock_not_shares():
    """4. Опт уменьшает остаток (быстрее кончается), но не меняет доли спроса."""
    a, _r, _ = _plan()
    extra = [(datetime(2026, 12, 19, 14, 5 + m), "2 ТБ", 10) for m in range(4)]       # 40 шт опта 2 ТБ
    b, _r, _ = _plan(extra=extra)
    va, vb = _vol(a), _vol(b)
    assert all(abs(va[x]["share"] - vb[x]["share"]) < 0.05 for x in va)
    assert vb["2 ТБ"]["rate"] > va["2 ТБ"]["rate"] + 15                              # 40 шт за 48 ч = +20 шт/сут
    assert vb["2 ТБ"]["now"] == va["2 ТБ"]["now"] - 40
    assert vb["2 ТБ"]["runout"] <= va["2 ТБ"]["runout"]


def test_day_number_from_action_start():
    """5. Старт (batch_start = 14.12, вход в акцию) — д1, 20.12 — д7."""
    it, _r, _ = _plan()
    assert it["start"] == "2026-12-14" and it["day"] == 7 and it["age"] == 6


def test_75_pct_date():
    """6. 75% (3 750 шт) — 21–22.12; «отправить до» = дата 75% − срок доставки − запас."""
    it, _r, _ = _plan()
    assert it["pct_dates"][75] in ("2026-12-21", "2026-12-22")
    lead = int(-(-it["lead"]["days"] // 1))
    assert it["order_by"] == PL._add(it["pct_dates"][75], -(lead + 2))


def test_changed_prices_flat_48h_and_chart_ends():
    """7а. Цены менялись — прогноз ровно по последним 48 ч, подпись; график обрывается в дату окончания."""
    it, _r, _ = _plan()
    assert it["mode"] == "flat" and "по последним 48 ч" in it["forecast_how"] and "цены менялись" in it["forecast_how"]
    assert it["forecast"][-1][0] <= it["runout"]
    end_n = PL._days_between(it["start"], it["runout"])
    assert len(it["curve"]) == end_n + 1 and it["curve"][-1] is not None


def test_stable_prices_decay():
    """7б. Цены 2 суток не менялись — прогноз со спадом (без образцов) и подпись «не менялись»."""
    it, _r, _ = _plan(stable_prices=True)
    assert it["mode"] == "decay" and "не менялись" in it["forecast_how"]


def test_stable_prices_curve_with_refs():
    """7в. Цены 2 суток не менялись и есть образцы — темп 48 ч × кривая образцов (затухает)."""
    import test_planning as TP
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.SD3, RB.SD4, RB.SD5, RB.SD6], today=date(2026, 12, 9))
        TP._add_snaps(path, "birshop", "6сд", TP.SD6_STOCK, [f"2026-12-0{i}" for i in range(3, 9)], returns=180)
        c = sqlite3.connect(path)                 # последние 3 дня 6сд — одна цена у каждого объёма
        c.execute("UPDATE hist_posting_item SET price = (SELECT MAX(price) FROM hist_posting_item h WHERE "
                  "h.sku = hist_posting_item.sku AND h.date_msk = '2026-12-08') WHERE date_msk >= '2026-12-05' AND "
                  "sku IN (SELECT sku FROM sku_groups WHERE group_key = '6сд')")
        c.commit()
        c.close()
        F.accept_all(path, "2026-11-19")
        r = PL.shop_plan(dict(PROF), RB.CL, today=date(2026, 12, 9), path=path)
    it = {x["key"]: x for x in r["items"]}["g:6сд"]
    assert it["mode"] == "curve" and "кривая образцов" in it["forecast_how"]


def _plan_acc(accepted, open_act=False, returns=0):
    """SD7 + заявка поставки 13.12 с актом приёмки (accepted: {объём: шт}); returns — возвраты в пути у 128 ГБ."""
    import test_planning as TP
    with tempfile.TemporaryDirectory() as d:
        path, _sold = RB.build_sd7(d)
        c = sqlite3.connect(path)
        c.executescript(TP.SUPPLY_DDL)
        skus = dict(c.execute("SELECT offer_id, sku FROM sku_groups"))
        c.execute("INSERT INTO hist_supply_order (shop, order_id, supply_id, state, accepted_date, is_closed) "
                  "VALUES ('birshop', 1, 1, 'COMPLETED', '2026-12-13', 1)")
        for i, (v, q) in enumerate(accepted.items()):
            c.execute("INSERT INTO hist_supply_order_item (shop, order_id, supply_id, sku, qty_declared, qty_accepted) "
                      "VALUES ('birshop', 1, 1, ?, ?, ?)", (skus[f"7SD-{v}"], q, None if open_act and i == 0 else q))
        if returns:
            c.execute("UPDATE snap_stock_cluster SET returns_in = ? WHERE sku = ?", (returns, skus["7SD-128 ГБ"]))
        c.commit()
        c.close()
        r = PL.shop_plan(PROF, RB.CL, today=T, path=path)
    return {x["key"]: x for x in r["items"]}["g:7сд"]


def test_sold_from_accepted():
    """Продано = принято по заявкам − остаток (с возвратами в пути × коэффициент); акта нет — по заказам."""
    it = _plan_acc(RB.SD7_REAL["batch"], returns=100)
    assert it["size_src"] == "accepted" and it["size"] == 5000
    assert it["sold"] == round(5000 - it["stock"]["total"])
    assert it["stock"]["ret"] == 100 and it["sold_pct"] == round(it["sold"] / 5000 * 100, 1)
    it2 = _plan_acc(RB.SD7_REAL["batch"], open_act=True)
    assert it2["size_src"] == "orders" and any("акт приёмки" in w for w in it2["warnings"])
    it3 = _plan_acc({v: q * 2 for v, q in RB.SD7_REAL["batch"].items()})     # явно не та заявка — по заказам
    assert it3["size_src"] == "orders" and any("Принято по заявкам" in w for w in it3["warnings"])


def test_end_by_sold_pct():
    """«Кончится» по проценту проданного (plan_end_pct = 99): позже, чем по правилу 40% спроса, и не раньше
    конца последнего ходового объёма; 99% — та же дата, что «99% —» на шкале."""
    global PROF
    base, _r, _ = _plan()
    old = PROF
    PROF = dict(old, calc_rules={"plan_next_batch_pct": 99})
    try:
        it, _r, _ = _plan()
    finally:
        PROF = old
    assert it["end_how"] == "продано 99%"
    assert it["runout"] == it["pct_dates"][99] and it["runout"] > base["runout"]
    left = sum(v["have"] for v in it["volumes"])
    assert left * 0.01 < 60                                             # 1% партии ≈ 50 шт
    assert it["order_by"] == PL._add(it["runout"], -(int(-(-it["lead"]["days"] // 1)) + 2))
