import os
import sys
import sqlite3
import tempfile

from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import newbatch as NB                  # noqa: E402
import ozon_data_fixture as F          # noqa: E402

CL = [{"id": i, "name": n} for i, n in F.CLUSTERS]
TODAY = date(2026, 12, 8)
NOCAL = {"sale_calendar": []}      # тестовые партии в ноябре: без 11.11 и «Чёрной пятницы», кроме теста календаря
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
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-10-01", "2026-11-01"], rules=NOCAL, today=TODAY, path=path)
        P = {p["sku"]: p for p in r["products"]}
        assert 50 < r["peak"] < 75
        assert P["2"]["qty"] % 10 == 0 and P["2"]["qty"] > P["1"]["qty"] > P["3"]["qty"] > 0
        assert all(sum(p["send"].values()) == p["qty"] for p in r["products"])
        assert any("первым кончился 128 ГБ" in w for w in r["warnings"])
        # заданное количество не меняется
        prods[0]["qty"] = 100
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-11-01"], rules=NOCAL, today=TODAY, path=path)
        assert r["products"][0]["qty"] == 100 and sum(r["products"][0]["send"].values()) == 100


def test_launch_date_override_and_exclusion():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        rules = NB.DM.check_rules({"launch_dates": {"2026-11-01": "2026-11-06"},
                                   "exclusions": [{"group": "2026-11-01", "from": "2026-11-06", "to": "2026-11-07"}]})
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=rules, today=TODAY, path=path)
        assert r["refs"][0]["start"] == "2026-11-06" and r["refs"][0]["start_how"] == "задан вручную"


# партия как 11микро: разгон 0,19 / 0,40 / 0,58, пик 3 дня, потом спад
CURVE = [0.19, 0.40, 0.58, 1, 1, 1, 0.8, 0.6, 0.45, 0.35, 0.3, 0.25, 0.2, 0.18, 0.15]


def test_size_follows_real_curve_not_plateau():
    with tempfile.TemporaryDirectory() as d:
        g = [{"key": "2026-11-01", "start": date(2026, 11, 4), "variants": {"64 ГБ": 700}, "curve": CURVE,
              "days": 30}]
        path = F.build_groups(d, TODAY, g)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY, path=path)
        real14 = 700 * sum(CURVE[:14])                     # ≈ 5 110 шт за 14 дней
        assert abs(r["sold_target"] - real14) / real14 < 0.03
        assert abs(r["size"] - real14 / 0.85) / (real14 / 0.85) < 0.03   # ≈ 6 000, а не ≈ 10 000 по плато
        assert r["size"] < 7000
        assert r["curve"][5] > r["curve"][9] > r["curve"][13]


def test_calendar_gap_stays_in_place():
    with tempfile.TemporaryDirectory() as d:
        g = [{"key": "2026-11-01", "start": date(2026, 11, 4), "variants": {"64 ГБ": 700}, "curve": CURVE,
              "days": 30}]
        path = F.build_groups(d, TODAY, g)
        rules = NB.DM.check_rules({"exclusions": [{"group": "2026-11-01", "from": "2026-11-09", "to": "2026-11-09"}],
                                   "sale_calendar": []})
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=rules, today=TODAY, path=path)
        c = r["refs"][0]["curve"]
        assert r["refs"][0]["filled"][:20].count(True) == 1 and r["refs"][0]["filled"][5]
        assert abs(c[6] - 700 * 0.8) < 3                     # день 6 на своём месте, не сдвинут
        assert abs(c[5] - (c[4] + c[6]) / 2) < 1              # выброшенный день 5 — между соседями


def test_fill_gaps():
    assert NB.fill_gaps([1, None, 3, None, None]) == [1, 2, 3, 2, 2]
    assert NB.fill_gaps([None, 4, None, 8]) == [4, 4, 6, 8]


def test_variant_out_when_most_clusters_empty():
    # 128 ГБ на 5-й день пропал из большинства кластеров (остаток ещё есть в одном) — для долей он «кончился»
    with tempfile.TemporaryDirectory() as d:
        g = [{"key": "2026-11-01", "start": date(2026, 11, 4), "variants": {"64 ГБ": 20, "128 ГБ": 30},
              "thin": {"128 ГБ": 5}}]
        path = F.build_groups(d, TODAY, g)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY, path=path)
        assert r["refs"][0]["first_out"] == "128 ГБ"
        assert any("первым кончился 128 ГБ — на д5" in w for w in r["warnings"])


def test_split_total():
    out = NB.split_total(1000, [("a", 0.43, 10), ("b", 0.57, 10)])
    assert out == {"a": 430, "b": 570}
    out = NB.split_total(1000, [("a", 0.333, 10), ("b", 0.333, 10), ("c", 0.334, 10)])
    assert sum(out.values()) == 1000 and all(v % 10 == 0 for v in out.values())
    out = NB.split_total(105, [("a", 0.5, 10), ("b", 0.5, 20)])
    assert sum(out.values()) == 105                 # 5 шт не делятся — товару с наибольшей долей


def test_total_split_by_shares_with_step():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        prods = [{"sku": "1", "qty": 0, "name": "64 ГБ"}, {"sku": "2", "qty": 0, "name": "128 ГБ"},
                 {"sku": "3", "qty": 0, "name": "256 ГБ"}]
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-11-01"], rules={"purchase_step": 10}, today=TODAY,
                    path=path, total=5333)
        P = {p["sku"]: p for p in r["products"]}
        assert r["total_in"] == 5330 and sum(p["qty"] for p in P.values()) == 5330
        assert all(p["qty"] % 10 == 0 for p in P.values()) and P["2"]["qty"] > P["1"]["qty"] > P["3"]["qty"]
        assert any("округлено до кратного 10" in w for w in r["warnings"])
        assert all(sum(p["send"].values()) == p["qty"] for p in P.values())
        # объём, поправленный вручную, не меняется — остальное делится между другими
        prods[0]["qty"] = 1000
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-11-01"], rules={"purchase_step": 10}, today=TODAY,
                    path=path, total=5330)
        P = {p["sku"]: p for p in r["products"]}
        assert P["1"]["qty"] == 1000 and sum(p["qty"] for p in P.values()) == 5330


def test_purchase_step_without_total():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY, GROUPS)
        prods = [{"sku": "1", "qty": 0, "name": "64 ГБ"}, {"sku": "2", "qty": 0, "name": "128 ГБ"}]
        r = NB.plan({"client_id": "123"}, prods, CL, ["2026-11-01"], rules={"purchase_step": 10}, today=TODAY,
                    path=path)
        assert all(p["qty"] % 10 == 0 and p["qty"] > 0 for p in r["products"])


# ---------------- образцы по выгрузке заказов Озона (tests/real_batches.py) ----------------
import real_batches as RB    # noqa: E402

TODAY_R = date(2026, 12, 9)
EV_5SD = [("group", "5сд", "other", "2026-11-25 15:00", "сбой карточки + распродажа")]
EV_6SD = [("group", "6сд", "other", "2026-12-07 00:00", "эксперименты с ценами")]


def _real(groups, refs, rules=None, events=None, prices=None, vars_=None, **kw):
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, groups, events=events)
        prods = [{"sku": "~" + v, "qty": 0, "name": v, "price": (prices or {}).get(v)}
                 for v in vars_ or groups[0]["vars"]]
        return NB.plan({"client_id": "123"}, prods, RB.CL, refs, rules=rules or {}, today=TODAY_R, path=path, **kw)


def _ref(r, key):
    return next(x for x in r["refs"] if x["key"] == key)


def test_micro11_price_inversion_cuts_both_volumes():
    """Правило 1 (2.13.2): цены перевернулись — отсекаются оба объёма пары (покупатели одного уходят к соседу:
    на д8 128 ГБ взял 63% заказов оставшихся объёмов при обычных ~53%). 64 и 128 ГБ — с д7, 256 и 512 ГБ — с д8,
    причина у обоих одна. 32 ГБ 1359 → 1549 — не отсекается, только пометка «цена менялась»."""
    x = _ref(_real([RB.MICRO11], ["11микро"]), "11микро")
    v = x["variants"]
    for a, d, why in (("64 ГБ", 7, "64 ГБ 1950 ≥ 128 ГБ 1829"), ("128 ГБ", 7, "64 ГБ 1950 ≥ 128 ГБ 1829"),
                      ("256 ГБ", 8, "256 ГБ 2300 ≥ 512 ГБ 2039"), ("512 ГБ", 8, "256 ГБ 2300 ≥ 512 ГБ 2039")):
        assert v[a]["cut"] == d and v[a]["cut_why"] == "цены перевернулись: " + why, a
    assert v["32 ГБ"]["cut"] is None and v["32 ГБ"]["moved"] == 5
    assert v["1 ТБ"]["cut"] is None
    assert any(l["v"] == "32 ГБ" and "цена менялась: 1359 → 1549" in l["text"] for l in x["log"])


def test_micro11_batch_sale_from_d12():
    """Правило 2: распродажа партии с д12 (64/128/256 по 777, 1 ТБ 1200 — половина объёмов на 30%+ ниже старта).
    Цена при создании карточки (6 500+) — до старта, не распродажа."""
    x = _ref(_real([RB.MICRO11], ["11микро"]), "11микро")
    assert x["start"] == "2026-11-17"
    assert x["cut"] == 12 and x["cut_why"].startswith("распродажа партии")
    assert all(d["use"] for d in x["daily"][:12]) and not any(d["use"] for d in x["daily"][12:])


def test_micro11_shares_64_not_understated():
    """Доли ≈ 15,2 / 25,9 / 31,8 / 15,9 / 6,1 / 5,1 (ручной расчёт д1–6: 15,9 / 25,9 / 32,1 / 14,5 / 7,0 / 4,7).
    64 ГБ по заказам «кончился» не ставится — доли от правки «кончился» не меняются."""
    x = _ref(_real([RB.MICRO11], ["11микро"]), "11микро")
    sh = x["shares"]
    want = {"32 ГБ": 15.2, "64 ГБ": 25.9, "128 ГБ": 31.8, "256 ГБ": 15.9, "512 ГБ": 6.1, "1 ТБ": 5.1}
    for v, w in want.items():
        assert abs(sh[v] - w) < 0.3, (v, sh)
    assert all(i["out"] is None for i in x["variants"].values())


def test_micro10_1111_excluded_and_next_batch():
    """Правило 3: д3 = 11.11 (both) — не в долях и не в кривой. Д9 — старт 11микро: дальше не считаем.
    64 ГБ 1799 < 128 ГБ 2157 — не отсечён по цене; «кончился» по доле на д6 (обычная доля — по первым 5 дням окна).
    256 ГБ = 512 ГБ (2199) с д4 — «перевернулись»: отсекаются оба всегда, окно 3 дн. — «ненадёжно» (правило 6)."""
    r = _real([RB.MICRO10, RB.MICRO11], ["10микро"])
    x = _ref(r, "10микро")
    assert not x["daily"][3]["use"] and x["daily"][3]["why"] == "11.11" and x["filled"][3]
    assert x["next_batch"]["key"] == "11микро" and x["next_batch"]["day"] == 9
    v = x["variants"]
    assert v["64 ГБ"]["out"] == 6 and v["64 ГБ"]["out_how"] == "доля в дне 6.2% при обычной 24.1%"
    assert v["64 ГБ"]["cut"] == 6
    assert v["64 ГБ"]["moved"] == 4                         # цена 1499 → 1799 — только пометка
    for a in ("256 ГБ", "512 ГБ"):
        assert v[a]["cut"] == 4 and v[a]["unreliable"] and v[a]["days"] == 3, a
        assert any(a == l["v"] and "окно короткое" in l["text"] for l in x["log"])
    assert not any("не отсекаем" in l["text"] for l in x["log"])
    want = {"32 ГБ": 12.3, "64 ГБ": 23.7, "128 ГБ": 29.7, "256 ГБ": 20.7, "512 ГБ": 8.2, "1 ТБ": 5.4}
    for a, w in want.items():
        assert abs(x["shares"][a] - w) < 0.3, (a, x["shares"])


def test_sd5_journal_event_cuts_window_by_hour():
    """Правило 3: событие журнала «5 сд» с 25.11.2026 15:00 — окно долей 22.11 – 25.11 до 15:00 (≈1 650 заказов),
    д4 и дальше не в долях и не в размере. 256 ГБ 3599 ≥ 512 ГБ 3449 на д3 — оба отсечены с д3 (2.13.2), «ненадёжно».
    Доли ≈ 9,5 / 13,1 / 28,2 / 22,4 / 15,1 / 6,9 / 4,9% (до 2.13.2 д3 у 256/512 оставался: 9,8 / 13,4 / 28,9 / 21,0 …)."""
    r = _real([RB.SD5], ["5сд"], events=EV_5SD)
    x = _ref(r, "5сд")
    assert [d["use"] for d in x["daily"][:5]] == [True, True, True, True, False]
    assert 1550 < sum(d["total"] for d in x["daily"][:4]) < 1750
    want = {"32 ГБ": 9.5, "64 ГБ": 13.1, "128 ГБ": 28.2, "256 ГБ": 22.4, "512 ГБ": 15.1, "1 ТБ": 6.9, "2 ТБ": 4.9}
    for v, w in want.items():
        assert abs(x["shares"][v] - w) < 0.3, (v, x["shares"])
    for a in ("256 ГБ", "512 ГБ"):
        assert x["variants"][a]["cut"] == 3 and x["variants"][a]["unreliable"], a
    assert x["soldout"] == 3 and "исключение до конца образца" in x["soldout_why"]
    assert x["filled"][3:14] == [True] * 11


def test_sd5_exclusion_from_rules_by_group_name():
    """То же исключение из настроек (exclusions): группа по названию «5 сд», время «2026-11-25 15:00»."""
    rules = {"exclusions": [{"group": "5 сд", "from": "2026-11-25 15:00", "to": "2026-12-31",
                             "reason": "сбой карточки", "affects": "both"}]}
    x = _ref(_real([RB.SD5], ["5сд"], rules=rules), "5сд")
    assert [d["use"] for d in x["daily"][:5]] == [True, True, True, True, False]
    assert x["cut"] == 4


def test_sd5_size_grows_when_sale_days_cut():
    """Размер по 5сд: дни распродажи после сбоя — не продажи; кривая досчитана от уровня д0–д2 × 0,93 в день."""
    x = _ref(_real([RB.SD5], ["5сд"], events=EV_5SD), "5сд")
    level = (253 + 458 + 644) / 3                          # д0–д2; д3 — частично в исключении, тоже пропуск
    assert abs(x["curve"][3] - level * 0.93) < 2 and abs(x["curve"][4] - level * 0.93 ** 2) < 2
    assert x["curve"][4] < 642                             # распродажа д4 (642 шт) не берётся в размер


def test_black_friday_volume_only():
    """«Чёрная пятница» — affects volume: день не в кривой, но в долях. 11.11 — both."""
    rules = NB.DM.check_rules({})
    assert NB.black_friday(2026) == date(2026, 11, 27)
    assert NB.excluded(rules, "g", "1", "2026-11-28", "volume") == "Чёрная пятница"
    assert NB.excluded(rules, "g", "1", "2026-11-28", "shares") is None
    assert NB.excluded(rules, "g", "1", "2026-11-11", "shares") == "11.11"
    x = _ref(_real([RB.MICRO11], ["11микро"]), "11микро")   # 27–30.11 = д10–д13
    assert x["daily"][10]["use"] and x["filled"][10]


def test_unreliable_volume_weight_halved():
    """Правило 6: 2 ТБ у 5сд — 83 заказа в окне (< 100): «ненадёжно», вес в долях × 0,5."""
    x = _ref(_real([RB.SD5], ["5сд"], events=EV_5SD), "5сд")
    assert x["variants"]["2 ТБ"]["unreliable"] and x["variants"]["2 ТБ"]["cut"] is None


def test_out_by_share_needs_two_days():
    """Правило 5: 64 ГБ у 11микро на д10 — доля 3,3% (< 30% обычной), но на д11 — 6,5%, и на д10 менялась его
    цена (2300 → 1650): по заказам «кончился» не ставится (по снимкам остатков — может)."""
    x = _ref(_real([RB.MICRO11], ["11микро"]), "11микро")
    assert x["variants"]["64 ГБ"]["out"] is None


def test_several_refs_average_and_journal():
    r = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"])
    assert set(r["shares_avg"]) == set(RB.V6) and len(r["refs"]) == 2
    assert all(x["log"] for x in r["refs"])


def test_is_date_with_time():
    assert NB.DM._is_date("2026-11-25 15:00") and NB.DM._is_date("2026-11-25")
    assert not NB.DM._is_date("2026-11-25 25:00") and not NB.DM._is_date("25.11.2026")
    try:
        NB.DM.check_rules({"exclusions": [{"from": "2026-11-25", "to": "2026-11-26", "affects": "size"}]})
        assert False, "affects: size должно быть ошибкой"
    except NB.DM.DemandError:
        pass


def test_out_by_share_usual_from_first_5_days():
    """2.13.2: «обычная доля» для «кончился» без снимков — по первым 5 дням окна (не сползает вслед за падением),
    порог 30%. 10микро: 64 ГБ — на д6 (6,2% при обычной ~24%), а не на д8. С правками 1 и 3 вместе среднее
    11микро + 10микро: 64 ГБ ≈ 25% (было 22,0%)."""
    assert NB.DM.DEFAULT_RULES["variant_low_orders_pct"] == 30
    r = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"])
    assert _ref(r, "10микро")["variants"]["64 ГБ"]["out"] == 6
    assert abs(r["shares_avg"]["64 ГБ"] - 25) < 0.5, r["shares_avg"]


def test_volume_without_days_share_from_other_refs():
    """Правило 6 (2.13.2): у объёма после отсечения по цене 0 дней — его доля только из других образцов;
    других нет — «доля не посчитана, задайте вручную». (На реальных данных 0 дней почти не бывает — переворот
    виден не раньше второго дня окна, поэтому окно подменяем.)"""
    orig = NB.shares_window

    def fake(G, rules, key, *a, **k):
        sw = orig(G, rules, key, *a, **k)
        if key == "10микро":
            sw["info"]["256 ГБ"]["days"] = 0
        return sw

    NB.shares_window = fake
    try:
        r = _real([RB.MICRO10, RB.MICRO11], ["10микро"])
        assert "256 ГБ" not in r["shares_avg"]
        assert any("256 ГБ: доля не посчитана" in w and "вручную" in w for w in r["warnings"])
        r2 = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"])
        assert abs(r2["shares_avg"]["256 ГБ"] - _ref(r2, "11микро")["shares"]["256 ГБ"]) < 0.2
    finally:
        NB.shares_window = orig


def test_soldout_level_not_above_last_full_day():
    """Досчёт после «распродан»: уровень = min(последний полный день, среднее трёх последних) × soldout_decay.
    11микро: д7–9 = 720 / 461 / 371 → д10 = 371 × 0,93 ≈ 345 (было 481); размер при target_days 11 ≈ 5 900 (было 6 064)."""
    r = _real([RB.MICRO11], ["11микро"], rules={"target_days": 11})
    x = _ref(r, "11микро")
    assert x["soldout"] == 10 and abs(x["curve"][10] - 371 * 0.93) < 1
    assert all(x["curve"][k + 1] <= x["curve"][k] for k in range(9, 13))
    assert 5850 < r["size"] < 6000
    assert r["size_rules"]["target_days"] == {"value": 11, "src": "настройка магазина"}
    assert r["size_rules"]["sell_through"]["src"] == "по умолчанию"


# ---------------- 2.13.3: образцы разного состава, карточка без продаж ----------------
SD4X = dict(RB.SD5, key="4сд", start=date(2026, 11, 12), vars=RB.V6,
           rows=[(r[0][:6], r[1][:6]) for r in RB.SD5["rows"]])      # та же карта SD, но без 2 ТБ


def _real_db(groups, refs, prods_vars, patch=None):
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, groups)
        if patch:
            c = sqlite3.connect(path)
            patch(c)
            c.commit()
            c.close()
        prods = [{"sku": "~" + v, "qty": 0, "name": v} for v in prods_vars]
        return NB.plan({"client_id": "123"}, prods, RB.CL, refs, rules={}, today=TODAY_R, path=path)


def test_group_sku_without_sales_no_crash():
    """В группе образца карточка без продаж (объём не узнать по названию) — раньше «not enough values to unpack»."""
    def add(c):
        c.execute("INSERT INTO sku_groups VALUES ('birshop', 3999999999, 'X-1', '4сд', 'auto', '')")
        c.execute("INSERT INTO sku_groups VALUES ('birshop', 3999999998, 'SD-2TB', '4сд', 'auto', '')")
    r = _real_db([RB.SD5, SD4X], ["5сд", "4сд"], RB.V7, add)
    assert any("3999999999" in w and "не учитываются" in w for w in r["warnings"])
    assert set(r["shares_avg"]) == set(RB.V7)
    assert NB.vol_key("3999999999") == 1e18 and NB.vol_key("1 ТБ") > NB.vol_key("512 ГБ")


def test_refs_with_different_volumes():
    """Образец без 2 ТБ: его доли остальных объёмов × (1 − доля 2 ТБ в других образцах), 2 ТБ — по образцу, где был.
    Новая партия без 2 ТБ — доли нормируются на её объёмы. Только образец без 2 ТБ — 2 ТБ «задайте вручную»."""
    r = _real_db([RB.SD5, SD4X], ["5сд", "4сд"], RB.V7)
    sd5 = _ref(r, "5сд")["shares"]
    assert abs(r["shares_avg"]["2 ТБ"] - sd5["2 ТБ"]) < 0.05
    assert abs(sum(r["shares_avg"].values()) - 100) < 1          # без поправки сумма была бы больше 100
    assert any("4сд: в образце не было 2 ТБ" in w for w in r["warnings"])
    p = {x["variant"]: x for x in r["products"]}
    assert p["2 ТБ"]["qty"] > 0 and abs(sum(x["share"] for x in p.values()) - 100) < 0.5
    r6 = _real_db([RB.SD5, SD4X], ["5сд", "4сд"], RB.V6)               # новая партия без 2 ТБ
    assert not any("в образце не было" in w for w in r6["warnings"])
    assert abs(sum(x["share"] for x in r6["products"]) - 100) < 0.5
    r1 = _real_db([RB.SD5, SD4X], ["4сд"], RB.V7)                      # 2 ТБ нет ни в одном образце
    p1 = {x["variant"]: x for x in r1["products"]}
    assert p1["2 ТБ"]["qty"] == 0 and any("2 ТБ нет в образцах" in w and "вручную" in w for w in r1["warnings"])


def test_young_batch_volume_without_orders():
    """Свежая партия (ещё в продаже): 2 ТБ пока не продавался вовсе (карточка без заказов) — не падает,
    его доля берётся из других образцов (а не 0%), с одним образцом — «задайте вручную»."""
    young = dict(RB.SD5, key="6сд", start=date(2026, 12, 6),
                 rows=[(r[0][:6] + (0,), r[1]) for r in RB.SD5["rows"]])
    def no_2tb_orders(c):     # у карточки 2 ТБ нет даже заказов до старта
        c.execute("DELETE FROM hist_posting_item WHERE sku = (SELECT MAX(sku) FROM sku_groups WHERE group_key = '6сд')")
    r = _real_db([RB.SD5, young], ["6сд", "5сд"], RB.V7, no_2tb_orders)
    assert abs(r["shares_avg"]["2 ТБ"] - _ref(r, "5сд")["shares"]["2 ТБ"]) < 0.05
    r1 = _real_db([young], ["6сд"], RB.V7, no_2tb_orders)
    p1 = {x["variant"]: x for x in r1["products"]}
    assert p1["2 ТБ"]["qty"] == 0 and any("2 ТБ" in w and "вручную" in w for w in r1["warnings"])


# ---------------- 2.14.0: birshop 3сд–6сд ----------------
BIR = [RB.SD3, RB.SD4, RB.SD5, RB.SD6]
BIR_REFS = ["3сд", "4сд", "5сд", "6сд"]
P7 = dict(zip(RB.V7, (1899, 2199, 2549, 3399, 3599, 3649, 3899)))


def test_out_always_cut_even_short_window():
    """П.1: «кончился» режется всегда. 4сд: 128 ГБ кончился на д4 (146 → 111 → 12) — отсечён, окно 3 дн. (д1 = 11.11),
    доля ≈ 22% (284 из 1 278), «ненадёжно»; «не отсекаем» больше нет."""
    x = _ref(_real([RB.SD4], ["4сд"]), "4сд")
    v = x["variants"]["128 ГБ"]
    assert v["cut"] == 4 and v["cut_why"].startswith("кончился") and v["unreliable"]
    assert abs(x["shares"]["128 ГБ"] - 22) < 1.5
    assert not any("не отсекаем" in l["text"] for l in x["log"])


def test_soldout_when_out_volumes_share_40():
    """П.2: «распродан» и когда кончившиеся объёмы вместе ≥ soldout_out_share (40%) долей. 4сд: к д6 кончились
    128 + 64 + 256 ГБ (заказы дня 566 → 182, но 1 ТБ и 2 ТБ продаются как обычно — не общий провал) — распродан на д6;
    уровень = min(566, среднее д3–д5 ≈ 596) = 566, д6 ≈ 526. 3сд — как было: д7 (продано > 80%), уровень 510."""
    x = _ref(_real([RB.SD4], ["4сд"]), "4сд")
    assert x["soldout"] == 6 and "кончились" in x["soldout_why"]
    for v in ("64 ГБ", "256 ГБ"):
        assert x["variants"][v]["out"] == 6, v
    assert abs(x["curve"][6] - 566 * 0.93) < 1
    y = _ref(_real([RB.SD3], ["3сд"]), "3сд")
    assert y["soldout"] == 7 and "продано" in y["soldout_why"] and abs(y["curve"][7] - 510 * 0.93) < 1


def test_start_prices_weight_refs_by_price_gaps():
    """П.3: цены новой партии (п7) вписаны — вес образца в долях по разницам цен соседних объёмов: 6сд (почти те же
    цены) весит больше 3сд и 4сд; без цен — как раньше (6сд урезан до 40% из-за «цены не как у других»)."""
    r = _real(BIR, BIR_REFS, events=EV_5SD + EV_6SD, prices=P7, vars_=RB.V7, rules={"target_days": 9})
    wt = {x["key"]: x["weight"] for x in r["refs"]}
    assert wt["6сд"] > wt["3сд"] and wt["6сд"] > wt["4сд"]
    assert _ref(r, "6сд")["gap_bad"] == [] and len(_ref(r, "3сд")["gap_bad"]) == 2
    assert r["prices_new"]["128 ГБ"] == 2549
    r0 = _real(BIR, BIR_REFS, events=EV_5SD + EV_6SD, vars_=RB.V7, rules={"target_days": 9})
    assert _ref(r0, "6сд")["share_k"] == 0.4 and _ref(r0, "3сд")["share_k"] == 0.75
    assert {x["key"]: x["weight"] for x in r0["refs"]}["6сд"] < wt["6сд"]


def test_size_refs_separate_from_share_refs():
    """П.4: 11микро (доли + размер) + 10микро (только доли) → доли как по обоим, размер как по одной 11микро."""
    r = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"], rules={"target_days": 11}, size_refs=["11микро"])
    want = {"32 ГБ": 13.8, "64 ГБ": 24.8, "128 ГБ": 30.8, "256 ГБ": 17.4, "512 ГБ": 6.8, "1 ТБ": 5.2}
    for v, w in want.items():
        assert abs(r["shares_avg"][v] - w) < 0.3, (v, r["shares_avg"])
    assert r["size"] == 5904 and r["size_refs"] == ["11микро"]
    assert _ref(r, "10микро")["size_weight"] is None and _ref(r, "10микро")["weight"]


def test_filled_days_weigh_less_in_curve():
    """П.4: досчитанный день образца весит × filled_curve_weight (0,3) от реального. 11микро + 10микро: д8 —
    у 11микро реальный (461), у 10микро досчитан → среднее ближе к 461, чем при равных весах."""
    r = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"], rules={"target_days": 11})
    a, b = _ref(r, "11микро"), _ref(r, "10микро")
    assert not a["filled"][8] and b["filled"][8]
    eq = _real([RB.MICRO11, RB.MICRO10], ["11микро", "10микро"], rules={"target_days": 11, "filled_curve_weight": 1})
    assert abs(r["curve"][8] - 461) < abs(eq["curve"][8] - 461)
    assert r["size"] > eq["size"]


def test_journal_events_only_own_group_in_warning():
    """П.5: в предупреждении «события журнала в дни образца» — только события магазина и этой группы."""
    r = _real([RB.SD4, RB.SD5, RB.SD6], ["4сд", "5сд", "6сд"], events=EV_5SD + EV_6SD, vars_=RB.V7)
    w = [x for x in r["warnings"] if "события журнала" in x]
    assert not any(x.startswith("Группа 4сд") for x in w)
    assert not any(x.startswith("Группа 5сд") and "эксперименты с ценами" in x for x in w)
    assert any(x.startswith("Группа 6сд") and "эксперименты с ценами" in x for x in w)


# ---------------- 2.15.0: авто-подбор образцов, «На сколько дней», черновик без карточек ----------------
def _auto(groups, vars_, days=None, prices=None, events=None, today=TODAY_R, kind="card", prods=None, total=None,
          patch=None):
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, groups, events=events, today=today)
        if patch:
            c = sqlite3.connect(path)
            patch(c)
            c.commit()
            c.close()
        prods = prods or [{"sku": "~" + v, "qty": 0, "name": v, "price": (prices or {}).get(v)} for v in vars_]
        return NB.plan({"client_id": "123"}, prods, RB.CL, [], rules={}, today=today, path=path, days=days,
                       kind=kind, total=total)


def _why(r, key):
    return next(x for x in r["auto"]["report"] if x["key"] == key)["why"]


def test_auto_refs_birshop():
    """Образцы сами: для долей — все четыре; для размера — 3сд (7 дней до «распродан») и 4сд (6, с д1 = 11.11:
    праздник — в счёт); 5сд (3) и 6сд (4) — только в доли. 9 дней → 5 040 шт, 11 → 5 987."""
    r = _auto(BIR, RB.V7, days=9, prices=P7, events=EV_5SD + EV_6SD)
    assert sorted(r["share_refs"]) == BIR_REFS and sorted(r["size_refs"]) == ["3сд", "4сд"]
    assert [p["qty"] for p in r["products"]] == [675, 809, 1570, 806, 492, 388, 300] and r["size"] == 5040
    assert "в кривой 3 реальных дн." in _why(r, "5сд") and "в кривой 4 реальных дн." in _why(r, "6сд")
    assert {x["key"]: x["days"] for x in r["auto"]["report"]} == {"3сд": 7, "4сд": 6, "5сд": 3, "6сд": 4}
    assert r["size_rules"]["target_days"] == {"value": 9, "src": "введено"}
    r11 = _auto(BIR, RB.V7, days=11, prices=P7, events=EV_5SD + EV_6SD)
    assert r11["size"] == 5987 and r11["shares_avg"] == r["shares_avg"]          # дни меняют размер, не доли


def test_auto_refs_total_given_days():
    """«Всего» 5 000 (уже купили) — 80% / 90% продастся к ≈ 9 / 10 дню."""
    r = _auto(BIR, RB.V7, days=9, prices=P7, events=EV_5SD + EV_6SD, total=5000)
    assert r["total"] == 5000 and r["days80"] == 9 and r["days90"] == 10


def test_auto_refs_discon_weak_batch_only_shares():
    """10микро слабее (пик 371 — 55% от 677 у 11микро) и старше — только в доли; размер по 11микро: 11 дн. → 5 904."""
    r = _auto([RB.MICRO11, RB.MICRO10], RB.V6, days=11)
    assert sorted(r["share_refs"]) == ["10микро", "11микро"] and r["size_refs"] == ["11микро"]
    assert "слабая партия: пик 371 — 55% от 677" in _why(r, "10микро")
    assert r["size"] == 5904
    want = {"32 ГБ": 13.8, "64 ГБ": 24.8, "128 ГБ": 30.8, "256 ГБ": 17.4, "512 ГБ": 6.8, "1 ТБ": 5.2}
    for v, w in want.items():
        assert abs(r["shares_avg"][v] - w) < 0.3


def test_auto_refs_weak_but_freshest_kept():
    """Слабая партия — самая свежая (10микро на месяц позже): не отсекаем (спрос мог упасть в целом), предупреждение."""
    late = dict(RB.MICRO10, start=date(2026, 12, 8))
    today = date(2027, 1, 8)
    r = _auto([RB.MICRO11, late], RB.V6, days=11, today=today)
    assert sorted(r["size_refs"]) == ["10микро", "11микро"]
    assert any("самая свежая партия 10микро слабее" in w for w in r["warnings"])


def test_auto_refs_skips_other_kind_and_old():
    """Флешки при новой партии карт — не кандидат; партия со стартом 70 дней назад — «старше 60 дн.»."""
    flash = dict(RB.MICRO11, key="флешки", name="USB-флешка Discon", start=date(2026, 11, 20))
    old = dict(RB.MICRO10, key="старая", start=TODAY_R - timedelta(days=70))
    r = _auto([RB.MICRO11, flash, old], RB.V6, days=11)
    assert _why(r, "флешки") == "другой вид товара" and "старше 60 дн." in _why(r, "старая")
    assert r["share_refs"] == ["11микро"] and r["size_refs"] == ["11микро"]
    assert NB.kind_of("USB-флешка 64 ГБ") == "flash" and NB.kind_of("Карта памяти microSD 64 ГБ") == "card"


NEW7 = [(3100000000 + i, v) for i, v in enumerate(RB.V7)]


def _add_7sd(c, vars_=RB.V7):
    for sku, v in NEW7:
        if v in vars_:
            c.execute("INSERT INTO sku_groups VALUES ('birshop', ?, ?, '7сд', 'auto', '2026-12-08 10:00')",
                      (sku, "SD-" + v.replace(" ГБ", "GB").replace(" ТБ", "TB")))


def test_draft_without_sku_same_as_with_sku():
    """Черновик без карточек (временные SKU, вид «карты», цены п7, 9 дн.) = тот же расчёт с SKU карточек 7сд
    (карточки созданы, продаж ещё нет — сама новая партия не образец)."""
    r0 = _auto(BIR, RB.V7, days=9, prices=P7, events=EV_5SD + EV_6SD, patch=_add_7sd)
    prods = [{"sku": str(sku), "qty": 0, "name": v, "full_name": f"Карта памяти SD birshop {v}", "price": P7[v]}
             for sku, v in NEW7]
    r1 = _auto(BIR, RB.V7, days=9, events=EV_5SD + EV_6SD, kind=None, prods=prods, patch=_add_7sd)
    assert r1["kind"] == "card" and r1["size"] == r0["size"] == 5040
    assert [p["qty"] for p in r1["products"]] == [p["qty"] for p in r0["products"]]


def test_draft_save_open_same_numbers():
    """Черновик сохранили → открыли → те же числа (данные формы на сервере как есть)."""
    import storage as ST
    r = _auto(BIR, RB.V7, days=9, prices=P7, events=EV_5SD + EV_6SD)
    data = {"products": [{"sku": "~" + p["variant"], "qty": p["qty"], "short": p["variant"]} for p in r["products"]],
            "nb_days": 9, "nb_kind": "card", "nb_prices": {"~" + v: x for v, x in P7.items()}}
    with tempfile.TemporaryDirectory() as d:
        old = ST.DATA
        ST.DATA = d
        try:
            sv = ST.save_draft("p1", {"title": "7сд", "data": data})
            back = ST.load_draft("p1", sv["id"])["data"]
        finally:
            ST.DATA = old
    assert back == data
    prods = [{"sku": p["sku"], "qty": 0, "name": p["short"], "price": back["nb_prices"][p["sku"]]}
             for p in back["products"]]
    r2 = _auto(BIR, RB.V7, days=back["nb_days"], events=EV_5SD + EV_6SD, kind=back["nb_kind"], prods=prods)
    assert [p["qty"] for p in r2["products"]] == [p["qty"] for p in back["products"]]


def test_bind_group_to_draft():
    """Привязать SKU: группа с 7 SKU — все объёмы сопоставились (по артикулу «SD-64GB»); группа без 2 ТБ —
    2 ТБ не привязан (создать поставки нельзя, пока он с временным SKU)."""
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, BIR, events=EV_5SD + EV_6SD)
        c = sqlite3.connect(path)
        _add_7sd(c)
        c.commit()
        c.close()
        gs = NB.groups({"client_id": "123"}, path, with_empty=True)["groups"]
        assert NB.groups({"client_id": "123"}, path)["groups"][0]["key"] != "7сд"   # без продаж — не образец
    g7 = next(g for g in gs if g["key"] == "7сд")
    b = NB.bind_group(RB.V7, g7["items"])
    assert b["missing"] == [] and b["pick"] == {v: str(sku) for sku, v in NEW7}
    b6 = NB.bind_group(RB.V7, [x for x in g7["items"] if x["variant"] != "2 ТБ"])
    assert b6["missing"] == ["2 ТБ"] and len(b6["pick"]) == 6


# --- аудит 10.12.2026 ---
def _tb_group(vars_):
    """Образец 128 ГБ / 1 ТБ / 2 ТБ: спрос 80 / 15 / 5 шт в день, цены по возрастанию, 14 дней."""
    return {"key": "тб", "shop": "birshop", "name": "Карта памяти microSD", "start": date(2026, 11, 20),
            "vars": vars_, "rows": [((80, 15, 5), (1500, 3000, 5000))] * 14}


def _tb_plan(ref_vars, new_names, today=TODAY_R):
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [_tb_group(ref_vars)], today=today)
        prods = [{"sku": "~" + n, "qty": 0, "name": n} for n in new_names]
        return NB.plan({"client_id": "123"}, prods, RB.CL, ["тб"], rules={"sale_calendar": []}, today=today,
                       path=path, days=10)


def test_tb_rename_keeps_shares_and_qty():
    """Образец «1024 ГБ 1 ТБ» / «2048 ГБ 2 ТБ», новая партия «1 ТБ» / «2 ТБ» — доли и количества те же."""
    new = ["Карта памяти 128 ГБ", "Карта памяти 1 ТБ", "Карта памяти 2 ТБ"]
    base = _tb_plan(["128 ГБ", "1 ТБ", "2 ТБ"], new)
    r = _tb_plan(["128 ГБ", "1024 ГБ 1 ТБ", "2048 ГБ 2 ТБ"], new)
    q = [p["qty"] for p in r["products"]]
    assert q[1] > 0 and q[2] > 0, f"старшие объёмы обнулены: {q}"
    assert q == [p["qty"] for p in base["products"]]
    assert [p["share"] for p in r["products"]] == [p["share"] for p in base["products"]]
    assert [round(p["share"]) for p in r["products"]] == [80, 15, 5]
    # одна строка «1024 ГБ 1 ТБ» — один объём, не два
    assert NB.variant("Карта памяти microSD 1024 ГБ 1 ТБ") == NB.variant("Карта памяти 1 ТБ")
    assert sorted(r["shares_avg"], key=NB.vol_key) == ["128 ГБ", "1 ТБ", "2 ТБ"]


def test_tb_new_names_in_gb_and_bind():
    """Новая партия названа «1024 ГБ», образец «1 ТБ» — то же самое; привязка карточек по ёмкости."""
    a = _tb_plan(["128 ГБ", "1 ТБ", "2 ТБ"], ["Карта 128 ГБ", "Карта 1024 ГБ", "Карта 2048GB"])
    b = _tb_plan(["128 ГБ", "1 ТБ", "2 ТБ"], ["Карта 128 ГБ", "Карта 1 ТБ", "Карта 2 ТБ"])
    assert [p["qty"] for p in a["products"]] == [p["qty"] for p in b["products"]]
    items = [{"sku": "1", "variant": NB.variant("Карта памяти microSD 1024 ГБ 1 ТБ")},
             {"sku": "2", "variant": NB.variant("Карта 2048 ГБ")}, {"sku": "3", "variant": "128 ГБ"}]
    res = NB.bind_group(["128 ГБ", "1 ТБ", "2048 ГБ"], items)
    assert res["missing"] == [] and res["pick"]["1 ТБ"] == "1" and res["pick"]["2048 ГБ"] == "2"


def test_unknown_volume_warned_not_silent():
    """Объём новой карточки не распознан — предупреждение, остальные доли не раздуваются молча."""
    r = _tb_plan(["128 ГБ", "1 ТБ", "2 ТБ"], ["Карта памяти 128 ГБ", "Карта памяти 1 ТБ", "Карта памяти без объёма"])
    assert any("не понят" in w or "не распозна" in w for w in r["warnings"])
    P = r["products"]
    assert P[2]["qty"] == 0 and P[2].get("no_share")
    # 128 ГБ и 1 ТБ — свои доли образца (80 и 15), а не перенормированные 84 / 16
    assert [round(p["share"]) for p in P[:2]] == [80, 15]


def _timed_db(d, key, shop, start, vars_, orders, prices, today=TODAY_R, events=None):
    """База с заказами по точному времени: orders — [(объём, "ГГГГ-ММ-ДД ЧЧ:ММ" МСК, отменён)]. Перед стартом —
    по заказу по цене создания карточки (как в RB.build)."""
    path = RB.build(d, [{"key": key, "shop": shop, "name": "Карта памяти", "start": start, "vars": vars_,
                         "rows": []}], today=today, events=events)
    c = sqlite3.connect(path)
    sku = {v: 3000000001 + i for i, v in enumerate(vars_)}
    for n, (v, ts, canc) in enumerate(orders):
        t = NB.datetime.strptime(ts, "%Y-%m-%d %H:%M")
        st = "cancelled" if canc else "delivered"
        c.execute("INSERT INTO hist_posting VALUES (?,?,?,?,?,?,?)", (shop, f"T{n}", "FBO", ts[:10], st,
                                                                      "Москва, МО и Дальние регионы", "Казань"))
        c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (shop, "FBO", f"T{n}", sku[v], ts[:10], st, 1, prices[v], f"Карта памяти {v}",
                   (t - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    c.commit()
    c.close()
    return path


def _spread(units, t0, t1, cancel_every=17):
    """Заказы объёмов равномерно по времени [t0, t1); каждый cancel_every-й — отменён."""
    a, b = NB.datetime.strptime(t0, "%Y-%m-%d %H:%M"), NB.datetime.strptime(t1, "%Y-%m-%d %H:%M")
    out, n = [], 0
    for v, k in units.items():
        for i in range(k):
            n += 1
            ts = a + (b - a) * (i + 0.5) / k
            out.append((v, ts.strftime("%Y-%m-%d %H:%M"), n % cancel_every == 0))
    return out


MIC11_CTRL = dict(zip(RB.V6, (468, 768, 952, 430, 211, 136)))
SD5_CTRL = dict(zip(RB.V7, (156, 228, 489, 350, 250, 116, 83)))
PR7 = dict(zip(RB.V7, (1399, 1649, 1999, 2299, 2599, 2899, 3299)))


def _ctrl_plan(path, key, vars_, rules):
    prods = [{"sku": "~" + v, "qty": 0, "name": v} for v in vars_]
    return NB.plan({"client_id": "123"}, prods, RB.CL, [key], rules=dict({"sale_calendar": []}, **rules),
                   today=TODAY_R, path=path, days=9)


def test_control_shares_micro11_with_cancelled():
    """Discon 11микро, 18–23.11 включительно, заказы с отменами: доли = штуки / все штуки."""
    orders = _spread(MIC11_CTRL, "2026-11-18 00:00", "2026-11-24 00:00")
    assert sum(1 for x in orders if x[2]) > 100                     # отмены есть — и они в спросе
    with tempfile.TemporaryDirectory() as d:
        path = _timed_db(d, "11микро", "Discon", date(2026, 11, 18), RB.V6, orders, PR7)
        r = _ctrl_plan(path, "11микро", RB.V6, {"launch_dates": {"11микро": "2026-11-18"}})
    ref = _ref(r, "11микро")
    tot = sum(MIC11_CTRL.values())
    for v, k in MIC11_CTRL.items():
        assert abs(ref["shares"][v] - round(100 * k / tot, 1)) <= 0.05, (v, ref["shares"][v], 100 * k / tot)
    w = ref["window"]
    assert (w["from"], w["to"]) == ("2026-11-18 00:00", "2026-11-23 23:59")
    assert w["units"] == MIC11_CTRL and w["orders"] == tot and w["cancelled"] > 100


def test_control_shares_sd5_until_25_11_14h():
    """birshop 5сд, с 22.11 до 25.11 14:00 МСК (граница исключена): 9,33 / 13,64 / 29,25 / 20,93 / 14,95 / 6,94 / 4,96 %."""
    orders = _spread(SD5_CTRL, "2026-11-22 00:00", "2026-11-25 14:00")
    junk = _spread({"32 ГБ": 300, "2 ТБ": 5}, "2026-11-25 14:00", "2026-11-26 00:00", cancel_every=10 ** 9)
    with tempfile.TemporaryDirectory() as d:
        path = _timed_db(d, "5сд", "birshop", date(2026, 11, 22), RB.V7, orders + junk, PR7)
        r = _ctrl_plan(path, "5сд", RB.V7, {"launch_dates": {"5сд": "2026-11-22"},
                                             "exclusions": [{"group": "5сд", "from": "2026-11-25 14:00",
                                                             "to": "2026-12-09", "reason": "сбой"}]})
    ref = _ref(r, "5сд")
    want = (9.33, 13.64, 29.25, 20.93, 14.95, 6.94, 4.96)
    for v, x in zip(RB.V7, want):
        assert abs(ref["shares"][v] - x) <= 0.06, (v, ref["shares"][v], x)
    assert ref["window"]["units"] == SD5_CTRL and ref["window"]["to"] == "2026-11-25 13:59"


def test_dirty_hours_excluded_morning_kept():
    """Сбой у 5сд после 25.11 15:00 МСК: часы после 15:00 не берутся, утро 25.11 — в расчёте."""
    morning = _spread({v: 10 for v in RB.V7}, "2026-11-25 00:00", "2026-11-25 15:00", cancel_every=10 ** 9)
    base = _spread(SD5_CTRL, "2026-11-22 00:00", "2026-11-25 00:00")
    junk = _spread({"32 ГБ": 300}, "2026-11-25 15:00", "2026-11-26 00:00", cancel_every=10 ** 9)
    ev = [("group", "5сд", "other", "2026-11-25 15:00", "сбой карточки")]
    with tempfile.TemporaryDirectory() as d:
        path = _timed_db(d, "5сд", "birshop", date(2026, 11, 22), RB.V7, base + morning + junk, PR7, events=ev)
        r = _ctrl_plan(path, "5сд", RB.V7, {"launch_dates": {"5сд": "2026-11-22"}})
        path2 = _timed_db(d + "/x", "5сд", "birshop", date(2026, 11, 22), RB.V7, base + morning + junk, PR7)
        dirty = _ctrl_plan(path2, "5сд", RB.V7, {"launch_dates": {"5сд": "2026-11-22"}})
    w = _ref(r, "5сд")["window"]
    assert w["units"] == {v: SD5_CTRL[v] + 10 for v in RB.V7}        # утро 25.11 взято, вечер — нет
    assert w["to"] == "2026-11-25 14:59"
    assert _ref(dirty, "5сд")["shares"]["32 ГБ"] > _ref(r, "5сд")["shares"]["32 ГБ"] + 3   # без исключения — грязно


def test_dirty_hours_only_by_rules_next_day_kept():
    """Исключение в настройках только на часы (25.11 15:00–23:59): вечер не берётся, утро 25.11 и 26.11 — в расчёте."""
    morning = _spread({v: 10 for v in RB.V7}, "2026-11-25 00:00", "2026-11-25 15:00", cancel_every=10 ** 9)
    base = _spread(SD5_CTRL, "2026-11-22 00:00", "2026-11-25 00:00")
    junk = _spread({"32 ГБ": 300}, "2026-11-25 15:00", "2026-11-26 00:00", cancel_every=10 ** 9)
    day = {v: k // 3 for v, k in SD5_CTRL.items()}            # 26.11 — обычный день (те же доли)
    nxt = _spread(day, "2026-11-26 00:00", "2026-11-27 00:00", cancel_every=10 ** 9)
    with tempfile.TemporaryDirectory() as d:
        path = _timed_db(d, "5сд", "birshop", date(2026, 11, 22), RB.V7, base + morning + junk + nxt, PR7)
        r = _ctrl_plan(path, "5сд", RB.V7, {"launch_dates": {"5сд": "2026-11-22"},
                                             "exclusions": [{"group": "5сд", "from": "2026-11-25 15:00",
                                                             "to": "2026-11-25 23:59", "reason": "сбой"}]})
    w = _ref(r, "5сд")["window"]
    assert w["units"] == {v: SD5_CTRL[v] + 10 + day[v] for v in RB.V7}
    assert w["partial"][0]["date"] == "2026-11-25" and w["partial"][0]["from"] == "2026-11-25 15:00"


def test_top_skus_without_cards_and_flash():
    """Подсказка SKU в шаге 1: самые продаваемые за 30 дней, без карт памяти и флешек; по убыванию продаж."""
    with tempfile.TemporaryDirectory() as d:
        path = RB.build(d, [RB.SD6])                                   # карты памяти — не в подсказке
        c = sqlite3.connect(path)
        for n, (sku, name, k) in enumerate([(5001, "Фен черный 2000 Вт", 40), (5002, "Фен синий", 15),
                                            (5003, "Флешка USB 64 ГБ", 99)]):
            for i in range(k):
                c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",
                          ("birshop", "FBO", f"F{n}-{i}", sku, "2026-12-01", "delivered", 1, 1000, name,
                           "2026-12-01T10:00:00Z"))
        c.execute("INSERT INTO hist_posting_item VALUES (?,?,?,?,?,?,?,?,?,?)",          # старый — не в окне
                  ("birshop", "FBO", "OLD", 5004, "2026-09-01", "delivered", 500, 1000, "Фен старый", ""))
        c.commit()
        c.close()
        r = NB.top_skus({"client_id": "123"}, path=path, today=TODAY_R)
    assert [x["sku"] for x in r["items"]] == ["5001", "5002"]
    assert r["items"][0]["units"] == 40 and r["items"][0]["name"] == "Фен черный 2000 Вт"
