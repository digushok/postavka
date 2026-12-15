"""«Планирование» 3.8: только товары, принятые на склад Озона за 2 последних календарных месяца; «Убрать из
планирования» / «Вернуть»."""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import newbatch as NB                  # noqa: E402
import ozon_data_fixture as F          # noqa: E402
import planning as PL                  # noqa: E402
from test_plan_lines import CLS, MICRO, PROF, T, V6, build  # noqa: E402

OLD, NEW, TOP, NEXT = 7100000001, 7100000002, 7100000003, 7100000004


def _db(d):
    """Discon на 11.12.2026: 12микро (принята 10.10 — старая), 13микро (принята 11.10 — ещё входит); товары:
    OLD (последняя приёмка 10.10, вчера продался), NEW (11.10), TOP (продаётся лучше всех, приёмка 01.09),
    NEXT (второй по продажам, приёмка 01.12). Все продавались вчера."""
    gs = [dict(key="12микро", name=MICRO, vars=V6[:2], start=70, days=80, rate=4, stock=100),
          dict(key="13микро", name=MICRO, vars=V6[:2], start=50, days=60, rate=6, stock=300)]
    cards = [(OLD, "Видеорегистратор старый", 5, 100), (NEW, "Камера новая", 4, 100),
             (TOP, "Геймпад лучший", 30, 500), (NEXT, "Геймпад второй", 20, 500)]
    path = build(d, "Discon", gs, cards, accepted=False)
    c = sqlite3.connect(path)
    grp = {}
    for sku, k in c.execute("SELECT sku, group_key FROM sku_groups"):
        grp.setdefault(k, []).append(sku)
    c.close()
    for s in grp["12микро"]:
        F.accept(path, "Discon", s, "2026-10-10")
    for s in grp["13микро"]:
        F.accept(path, "Discon", s, "2026-10-11")
    F.accept(path, "Discon", OLD, "2026-10-10", offer_id="REG-OLD")
    F.accept(path, "Discon", OLD, "2026-12-01", state="CANCELLED")           # отменённая — не поставка
    F.accept(path, "Discon", OLD, "2026-12-02", qty_accepted=0)              # по акту 0 шт — не поставка
    F.accept(path, "Discon", NEW, "2026-08-01")
    F.accept(path, "Discon", NEW, "2026-10-11", offer_id="CAM-NEW")
    F.accept(path, "Discon", TOP, "2026-09-01")
    F.accept(path, "Discon", NEXT, "2026-12-01", offer_id="PAD-2")
    return path, grp


def _prof(**kw):
    return dict(PROF, products={str(OLD): {"in_plan": True}, str(NEW): {"in_plan": True}}, **kw)


def test_months_back_calendar():
    assert PL.months_back(date(2026, 12, 11), 2) == date(2026, 10, 11)
    assert PL.months_back(date(2026, 4, 30), 2) == date(2026, 2, 28)
    assert PL.months_back(date(2026, 1, 31), 2) == date(2025, 11, 30)


def test_two_months_border_everywhere():
    """11.12.2026: поставка 10.10 — уже нет (ни в списке, ни в линейке, ни в «Что сделать»), 11.10 — есть."""
    with tempfile.TemporaryDirectory() as d:
        path, grp = _db(d)
        r = PL.shop_plan(_prof(), CLS, today=T, path=path)
    keys = {it["key"] for it in r["items"]}
    assert "s:%d" % NEW in keys and "s:%d" % OLD not in keys
    assert "g:13микро" in keys and "g:12микро" not in keys                 # 12микро не стала и хвостом
    li = {x["key"]: x for x in r["lines"]}
    assert li["micro"]["current"] == "g:13микро" and li["micro"]["tails"] == []
    todo = PL.todo([r], T)
    assert all(str(OLD) not in t["key"] and "12микро" not in t["key"] for t in todo)
    hid = {x["key"]: x for x in r["hidden"]}
    assert "10.10.2026" in hid["s:%d" % OLD]["reason"] and not hid["s:%d" % OLD]["manual"]
    assert hid["s:%d" % OLD]["offer_id"] == "REG-OLD" and hid["s:%d" % OLD]["last_supply"] == "2026-10-10"
    assert "10.10.2026" in hid["g:12микро"]["reason"]
    new = {it["key"]: it for it in r["items"]}["s:%d" % NEW]
    assert new["last_supply"] == "2026-10-11" and new["offer_id"] == "CAM-NEW"
    g = {it["key"]: it for it in r["items"]}["g:13микро"]
    assert g["last_supply"] == "2026-10-11" and g["offer_id"]
    assert r["supply_cut"] == "2026-10-11"


def test_yesterday_sale_and_cancel_do_not_extend():
    """OLD вчера продался, у него отменённая заявка 01.12 и принятая с 0 шт 02.12 — всё равно последняя поставка 10.10."""
    with tempfile.TemporaryDirectory() as d:
        path, _ = _db(d)
        c = sqlite3.connect(path)
        sold = c.execute("SELECT SUM(quantity) FROM hist_posting_item WHERE sku = ? AND date_msk = ?",
                         (OLD, (T - timedelta(days=1)).isoformat())).fetchone()[0]
        acc = PL.last_acceptance(c, "Discon", T)
        c.close()
    assert sold > 0 and acc[str(OLD)] == "2026-10-10" and acc[str(NEW)] == "2026-10-11"


def test_top_n_skips_old_and_manual():
    """Топ-1: TOP продаётся лучше всех, но принят 01.09 — пропущен (в скрытых «топ продаж»), берётся NEXT;
    NEXT убран вручную — топ его не возвращает."""
    with tempfile.TemporaryDirectory() as d:
        path, _ = _db(d)
        r = PL.shop_plan(_prof(calc_rules={"plan_top_count": 1}), CLS, today=T, path=path)
        cards = {it["key"] for it in r["items"] if it["kind"] == "card"}
        assert cards == {"s:%d" % NEW, "s:%d" % NEXT}
        hid = {x["key"]: x for x in r["hidden"]}
        assert hid["s:%d" % TOP]["src"] == "топ продаж" and "01.09.2026" in hid["s:%d" % TOP]["reason"]
        prof = _prof(calc_rules={"plan_top_count": 1}, plan_hidden={"s:%d" % NEXT: {"at": "2026-12-11"}})
        r = PL.shop_plan(prof, CLS, today=T, path=path)
    cards = {it["key"] for it in r["items"] if it["kind"] == "card"}
    assert "s:%d" % NEXT not in cards
    hid = {x["key"]: x for x in r["hidden"]}
    assert hid["s:%d" % NEXT]["manual"] and hid["s:%d" % NEXT]["reason"] == "убрано вручную"
    assert hid["s:%d" % NEXT]["offer_id"] == "PAD-2" and hid["s:%d" % NEXT]["title"] == "Геймпад второй"


def test_manual_hide_kept_and_returned():
    """«Убрать из планирования» хранится в магазине: переживает пересчёт (отпечаток меняется — считается заново)
    и перезапуск; «Вернуть» — снова в плане. Убранная партия остаётся образцом для «Новой партии»."""
    os.environ.setdefault("OZON_SUPPLIES_DATA", tempfile.mkdtemp())
    import app as A
    import storage as ST
    with tempfile.TemporaryDirectory() as d:
        path, _ = _db(d)
        p = ST.new_profile("Скрытие")
        p.update(ozon_data_db=path, ozon_data_shop="Discon", products={str(NEW): {"in_plan": True}},
                 calc_rules={"plan_top_count": 0})
        ST.save_profile(p)
        sig0 = A._plan_sig(p, T)
        orig, started = A.start_plan_job, []
        A.start_plan_job = lambda pids, why, queue=True: started.append((pids, why))
        try:
            A.api_plan_hide({"profile_id": p["id"], "key": "g:13микро", "title": "13микро"})
            A.api_plan_hide({"profile_id": p["id"], "key": "s:%d" % NEW})
        finally:
            A.start_plan_job = orig
        assert started and started[0][0] == [p["id"]]
        p2 = next(x for x in ST.load_profiles()["profiles"] if x["id"] == p["id"])     # как после перезапуска
        assert set(p2["plan_hidden"]) == {"g:13микро", "s:%d" % NEW}
        assert A._plan_sig(p2, T) != sig0
        for _ in range(2):                                                  # и второй пересчёт не вернёт
            r = PL.shop_plan(p2, CLS, today=T, path=path)
            assert not r["items"] and {x["key"] for x in r["hidden"] if x["manual"]} == {"g:13микро", "s:%d" % NEW}
        assert "13микро" in {g["key"] for g in NB.groups({"client_id": None}, path, _shop="Discon")["groups"]}
        A.start_plan_job = lambda pids, why, queue=True: None
        try:
            A.api_plan_hide({"profile_id": p["id"], "key": "g:13микро", "hide": False})
        finally:
            A.start_plan_job = orig
        p3 = next(x for x in ST.load_profiles()["profiles"] if x["id"] == p["id"])
        r = PL.shop_plan(p3, CLS, today=T, path=path)
        assert "g:13микро" in {it["key"] for it in r["items"]}


def test_no_supply_tables_hidden_with_reason():
    with tempfile.TemporaryDirectory() as d:
        path = build(d, "Discon", [], [(NEW, "Камера", 4, 100)], accepted=False)
        r = PL.shop_plan(_prof(), CLS, today=T, path=path)
    assert r["items"] == [] and any("нет заявок на поставку" in w for w in r["warnings"])
    assert {x["key"]: x["reason"] for x in r["hidden"]}["s:%d" % NEW] == "нет данных о поставках в «Статистике Ozon»"


def test_shops_counted_separately():
    """Discon и birshop: один SKU, у каждого магазина своя последняя приёмка."""
    with tempfile.TemporaryDirectory() as d:
        path = build(d, "Discon", [], [(NEW, "Камера", 4, 100)], accepted=False)
        F.accept(path, "Discon", NEW, "2026-11-20")
        F.accept(path, "birshop", NEW, "2026-09-01")
        c = sqlite3.connect(path)
        assert PL.last_acceptance(c, "Discon", T) == {str(NEW): "2026-11-20"}
        assert PL.last_acceptance(c, "birshop", T) == {str(NEW): "2026-09-01"}
        c.close()
