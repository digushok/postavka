"""4.1.0: срок поставки — от «принято на точке отгрузки» до появления в продаже; у партии — когда в продаже бо́льшая
часть штук (мелкие Калининград/Новосибирск почти не влияют); у карт и флешек — среднее по всем магазинам."""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demand as DM                    # noqa: E402
import planning as PL                  # noqa: E402
import ozon_data_fixture as F          # noqa: E402
import test_plan_lines as TL           # noqa: E402

T = TL.T                               # 2026-12-11
EXTRA_DDL = """
    CREATE TABLE IF NOT EXISTS hist_supply_order_state (shop TEXT, order_id INTEGER, state TEXT,
        state_updated_at TEXT, seen_at TEXT, collected_at TEXT, PRIMARY KEY (shop, order_id, state));
    CREATE TABLE IF NOT EXISTS supply_arrival (shop TEXT, order_id INTEGER, supply_id INTEGER, sku INTEGER,
        offer_id TEXT, order_number TEXT, state TEXT, cluster_id INTEGER, cluster_name TEXT,
        storage_warehouse_id INTEGER, storage_warehouse_name TEXT, acceptance_started_at TEXT,
        acceptance_started_date TEXT, acceptance_started_source TEXT, qty_declared INTEGER, qty_accepted INTEGER,
        qty_expected INTEGER, stock_before_date TEXT, stock_before INTEGER, first_rise_date TEXT, stocked_date TEXT,
        stock_rise INTEGER, sold_since INTEGER, stock_rise_share REAL, days_to_stock INTEGER, overlap_orders TEXT,
        status TEXT, computed_at TEXT, PRIMARY KEY (shop, order_id, supply_id, sku));
"""
_ID = [500000]


def trip(path, shop, cluster, qty, start, end, how="state", created="2026-11-01", rise=True, src="state_acceptance",
         rise_src="ozon_state_time"):
    """Поставка: отгружена (принята на точке отгрузки) start, в продаже с end. how: state — статус с временем UTC
    (вечер накануне по UTC = start по Москве), slot — статус не застали, есть только таймслот."""
    c = sqlite3.connect(path)
    c.executescript(F.SUPPLY_MIN_DDL + EXTRA_DDL)
    _ID[0] += 1
    oid = _ID[0]
    c.execute("INSERT INTO hist_supply_order (shop, order_id, supply_id, order_number, created_date_msk, state, "
              "supply_state, cluster_id, cluster_name, timeslot_from, accepted_date, accepted_source, qty_declared, "
              "is_closed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
              (shop, oid, oid, f"Z{oid}", created, "COMPLETED", "COMPLETED", int(cluster), "",
               start + "T10:00:00" if how == "slot" else None, end, src, qty))
    c.execute("INSERT INTO hist_supply_order_item (shop, order_id, supply_id, sku, qty_declared) VALUES (?,?,?,?,?)",
              (shop, oid, oid, 1, qty))
    if how == "state":
        prev = PL._add(start, -1)
        c.execute("INSERT INTO hist_supply_order_state (shop, order_id, state, state_updated_at) VALUES (?,?,?,?)",
                  (shop, oid, "ACCEPTED_AT_SUPPLY_WAREHOUSE", prev + "T22:00:00Z"))
    if rise:
        c.execute("INSERT INTO supply_arrival (shop, order_id, supply_id, sku, first_rise_date, "
                  "acceptance_started_source) VALUES (?,?,?,?,?,?)", (shop, oid, oid, 1, end, rise_src))
    c.commit()
    c.close()


def _two_shops(d):
    path = TL.discon(d)
    msk, ekb = "4039", "4040"
    # Discon: Москва и Екб — 3–4 дня, Калининград/Новосибирск (здесь — малые поставки в Екб) — 11–12 дней
    trip(path, "Discon", msk, 1000, "2026-12-01", "2026-12-04")
    trip(path, "Discon", ekb, 500, "2026-12-01", "2026-12-05", how="slot")
    trip(path, "Discon", ekb, 40, "2026-11-01", "2026-11-12")
    trip(path, "Discon", ekb, 50, "2026-12-01", "2026-12-13")          # ещё не в продаже к T — не берётся
    trip(path, "Discon", ekb, 50, "2026-10-25", "2026-11-06")
    trip(path, "Discon", ekb, 50, "2026-10-26", "2026-11-07")
    trip(path, "Discon", msk, 3000, "2026-11-20", "2026-12-08")        # очереди распродаж — не берётся
    for i in range(3):                                                 # birshop: всё по 5 дней
        trip(path, "birshop", msk, 800, f"2026-12-0{i + 1}", f"2026-12-0{i + 6}")
    return path


def test_transit_weighted_by_units_and_skip_sales():
    with tempfile.TemporaryDirectory() as d:
        path = _two_shops(d)
        c = sqlite3.connect(path)
        sd = PL.supply_data(c, "Discon", T, TL.CLS)
        com = PL.common_lead(c, T, TL.CLS)
        c.close()
    days = sorted(t["days"] for t in sd["trips"])
    assert days == [3, 4, 11, 12, 12]                 # МСК-день статуса и таймслот; 20.11 и «ещё едет» — нет
    assert sd["lead_how"] == "transit" and sd["lead_all"][0] == 4       # 80% штук — Москва и Екб, 4 дня
    assert sd["lead"]["4040"][0] == 11.5                                 # по кластеру — медиана его поставок
    assert com == {"days": 4.5, "shops": {"Discon": 4, "birshop": 5}}
    with tempfile.TemporaryDirectory() as d:
        c = sqlite3.connect(_two_shops(d))
        assert PL.supply_data(c, "Discon", T, TL.CLS, pct=50)["lead_all"][0] == 3     # половина штук — Москва
        c.close()


def test_micro_and_usb_lines_use_common_lead():
    with tempfile.TemporaryDirectory() as d:
        path = _two_shops(d)
        r = PL.shop_plan(TL.NOTOP, TL.CLS, today=T, path=path)
    li = {it["line"]: it for it in r["items"] if it["kind"] == "batch" and PL.visible(it)}
    for ln in ("micro", "usb"):
        assert li[ln]["lead"]["days"] == 4.5 and li[ln]["lead"]["src"] == "общий по магазинам"
        if li[ln]["arrive"]:
            assert li[ln]["arrive"] == PL._add(max(li[ln]["order_by"], T.isoformat()), 5)


def test_no_sale_date_uses_exact_acceptance_not_completed():
    """Нет даты «в продаже» (supply_arrival пуст, как сейчас у настоящей базы) — конец = точная приёмка; поставки,
    которые программа сбора застала уже завершёнными (accepted_source state_completed), не берутся."""
    with tempfile.TemporaryDirectory() as d:
        path = TL.discon(d)
        for i in range(3):
            trip(path, "birshop", "4039", 500, f"2026-12-0{i + 1}", f"2026-12-0{i + 4}", how="slot", rise=False)
            trip(path, "birshop", "4039", 900, f"2026-12-0{i + 1}", f"2026-12-{i + 11}", how="slot", rise=False,
                 src="state_completed")
        c = sqlite3.connect(path)
        sd = PL.supply_data(c, "birshop", T, TL.CLS)
        c.close()
    assert len(sd["trips"]) == 3 and {t["end_how"] for t in sd["trips"]} == {"acceptance"}
    assert sd["lead_all"][0] == 3


def test_without_supply_arrival_old_way():
    """Нет ни даты «в продаже», ни отгрузки (таймслота) — как раньше (от создания заявки до приёмки)."""
    with tempfile.TemporaryDirectory() as d:
        path = TL.discon(d)
        c = sqlite3.connect(path)
        sd = PL.supply_data(c, "Discon", T, TL.CLS)
        assert sd["trips"] == [] and sd["lead_how"] == "created" and PL.common_lead(c, T, TL.CLS) is None
        c.close()


def test_skip_rule_checked():
    assert DM.check_rules({})["plan_lead_skip"] == [{"from": "11-11", "to": "11-30"}]
    assert DM.check_rules({})["plan_lead_arrive_pct"] == 80
    try:
        DM.check_rules({"plan_lead_skip": [{"from": "11.11"}]})
        assert False
    except DM.DemandError:
        pass


def test_rise_from_later_state_not_used():
    """4.4.1: у Discon поставки 03–06.12 без точного начала приёмки (later_state) «появились в продаже» 15.12 —
    такой рост не берётся (точной приёмки нет — поставка вовсе не в сроке), срок остаётся 4 дня."""
    with tempfile.TemporaryDirectory() as d:
        path = TL.discon(d)
        for i in range(3):
            trip(path, "Discon", "4039", 500, f"2026-12-0{i + 1}", f"2026-12-0{i + 5}")
        for i in range(3):
            trip(path, "Discon", "4039", 900, f"2026-12-0{i + 1}", "2026-12-10", rise_src="later_state",
                 src="state_completed")
        c = sqlite3.connect(path)
        sd = PL.supply_data(c, "Discon", T, TL.CLS)
        c.close()
    assert sorted(t["days"] for t in sd["trips"]) == [4, 4, 4]
    assert sd["lead_all"][0] == 4
