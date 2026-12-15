"""Планирование 3.15.2: партия с 0 шт по снимку остатков, которую заказывают после снимка, — снимок неполный
(обрыв сбора остатков в «Статистике Ozon»), партия не убирается из линейки, а получает предупреждение."""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planning as PL                  # noqa: E402
from test_plan_lines import CLS, MICRO, PROF, T, V6, build  # noqa: E402


def _db(d, with_time):
    gs = [dict(key="12микро", name=MICRO, vars=V6[:2], start=30, days=30, rate=4, stock=100),
          dict(key="13микро", name=MICRO, vars=V6[:2], start=5, days=5, rate=20, stock=0)]
    path = build(d, "Discon", gs)
    if with_time:                   # снимок вчера в 05:00 UTC, заказы 13микро вчера в 10:00 — позже снимка
        c = sqlite3.connect(path)
        c.execute("ALTER TABLE snap_stock_cluster ADD COLUMN snapshot_at TEXT")
        c.execute("UPDATE snap_stock_cluster SET snapshot_at = date_msk || 'T05:00:00Z'")
        c.commit()
        c.close()
    return path


def test_zero_snapshot_but_ordered_after_it_stays():
    with tempfile.TemporaryDirectory() as d:
        r = PL.shop_plan(dict(PROF), CLS, today=T, path=_db(d, True))
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] == "g:13микро"
    it = {x["key"]: x for x in r["items"]}["g:13микро"]
    assert any("неполный" in w for w in it["warnings"])


def test_zero_snapshot_without_later_orders_is_gone():
    with tempfile.TemporaryDirectory() as d:
        r = PL.shop_plan(dict(PROF), CLS, today=T, path=_db(d, False))
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] == "g:12микро"
    assert "g:13микро" not in {x["key"] for x in r["items"]}


def test_selling_without_accepted_supply_is_current():
    """7сд продаётся с 14.12, а приёмка в «Статистике» ещё не подтверждена (акт не подписан) — партия в линейке
    текущая, а не «следующая создана». Партия без приёмки и без продаж за 7 дней — по-прежнему убрана."""
    import ozon_data_fixture as F
    gs = [dict(key="12микро", name=MICRO, vars=V6[:2], start=30, days=30, rate=4, stock=100),
          dict(key="13микро", name=MICRO, vars=V6[:2], start=2, days=2, rate=20, stock=200),
          dict(key="14микро", name=MICRO, vars=V6[:2], start=40, days=10, rate=20, stock=50)]
    with tempfile.TemporaryDirectory() as d:
        path = build(d, "Discon", gs, accepted=False)
        c = sqlite3.connect(path)
        old = [s for s, in c.execute("SELECT sku FROM sku_groups WHERE group_key = '12микро'")]
        c.close()
        for s in old:
            F.accept(path, "Discon", s, "2026-11-20")
        r = PL.shop_plan(dict(PROF), CLS, today=T, path=path)
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] == "g:13микро"
    assert "g:14микро" in {x["key"] for x in r["hidden"]}


def test_no_acceptance_detail():
    """Причина «нет подтверждённой приёмки» говорит, что видно в последней заявке."""
    import sqlite3
    import planning as PL
    from tests import ozon_data_fixture as F
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "o.db")
        sqlite3.connect(path).close()
        c = sqlite3.connect(path)
        c.executescript(F.SUPPLY_MIN_DDL)
        c.close()
        assert "нет ни одной заявки" in PL.no_acceptance_detail(sqlite3.connect(path), "Discon", ["111"])
        F.accept(path, "Discon", 111, "2026-12-02", qty_accepted=0)
        assert "принято 0 шт" in PL.no_acceptance_detail(sqlite3.connect(path), "Discon", ["111"])
        F.accept(path, "Discon", 222, None, state="IN_TRANSIT", qty_accepted=None)
        t = PL.no_acceptance_detail(sqlite3.connect(path), "Discon", ["222"])
        assert "«в пути», дата приёмки не записана" in t
