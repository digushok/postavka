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
        assert any("первым кончился 128 ГБ — на 6-й день" in w for w in r["warnings"])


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


# как 11микро: спрос 16/26/32/14,5/7/4,7 %, 64 ГБ кончился на 11-й день (остатки ещё продаются понемногу),
# 32 ГБ, 512 ГБ и 1 ТБ потом распродавали со скидкой
MICRO = {"key": "2026-11-01", "start": date(2026, 11, 10), "days": 30,
         "variants": {"32 ГБ": 48, "64 ГБ": 78, "128 ГБ": 96, "256 ГБ": 43.5, "512 ГБ": 21, "1 ТБ": 14.1},
         "out": {"64 ГБ": 10, "256 ГБ": 17, "128 ГБ": 19}, "leftover": 0.08,
         "sale": {"32 ГБ": (13, 0.42, 2.5), "512 ГБ": (13, 0.42, 2.5), "1 ТБ": (14, 0.42, 2.5)}}
WANT = {"32 ГБ": 16, "64 ГБ": 26, "128 ГБ": 32, "256 ГБ": 14.5, "512 ГБ": 7, "1 ТБ": 4.7}
TODAY_M = date(2026, 12, 9)


def _micro(g, **kw):
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [g], **kw)
        return NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                       rules=NOCAL, today=TODAY_M, path=path)


def _check_shares(r, out_day=11):
    ref = r["refs"][0]
    assert ref["first_out"] == "64 ГБ"
    assert ref["variants"]["64 ГБ"]["out"] == out_day
    for v, x in WANT.items():
        assert abs(ref["shares"][v] - x) < 2.5, (v, ref["shares"])
    for v in ("32 ГБ", "512 ГБ", "1 ТБ"):
        assert ref["variants"][v]["sale"], v
    assert not ref["variants"]["128 ГБ"]["sale"]
    assert any("первым кончился 64 ГБ" in w and "увеличить" in w for w in r["warnings"])
    # распродажа на 14-й день при медиане концов 14,5 — обычный конец партии, если остатков не много (нет снимка)
    flag = ref["variants"]["32 ГБ"]["sale_flag"]
    assert flag == any("32 ГБ — хвост распродавался" in w and "уменьшить" in w for w in r["warnings"])
    days = ref["daily"]
    assert all(x["use"] for x in days[:out_day - 1]) and not any(x["use"] for x in days[out_day - 1:])
    assert days[out_day - 1]["why"] == "после окна"


def test_micro_shares_with_stock():
    r = _micro(MICRO)
    _check_shares(r)
    assert r["refs"][0]["variants"]["32 ГБ"]["sale_flag"]          # на старте распродажи остаток не тронут (>15%)


def test_micro_shares_without_stock():
    r = _micro(MICRO, with_stock=False)
    _check_shares(r)
    assert r["refs"][0]["variants"]["64 ГБ"]["out_how"] in ("заказы", "заказы_мало")
    assert not r["refs"][0]["variants"]["32 ГБ"]["sale_flag"]      # снимков нет, по дням — обычный конец
    assert any("снимков остатков по кластерам за дни образца нет" in w for w in r["warnings"])


def test_micro_shares_stock_late():
    """Снимки остатков начались позже старта: до них конец окна — по заказам."""
    r = _micro(dict(MICRO, stock_from=14))
    _check_shares(r)
    assert any("снимки остатков есть за" in w for w in r["warnings"])


def test_early_price_days_not_in_shares():
    g = dict(MICRO, early_price={"128 ГБ": (2, 1.2)})
    r = _micro(g)
    ref = r["refs"][0]
    assert [x["why"] for x in ref["daily"][:3]] == ["цена не как на старте", "цена не как на старте", ""]
    assert any("2 дн. с ценой объёма не как на старте" in w for w in r["warnings"])


def test_several_refs_average():
    g2 = dict(MICRO, key="2026-10-01", start=date(2026, 10, 10))
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [MICRO, g2])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL,
                    ["2026-11-01", "2026-10-01"], rules=NOCAL, today=TODAY_M, path=path)
    assert len(r["refs"]) == 2 and set(r["shares_avg"]) == set(WANT)
    assert abs(r["shares_avg"]["64 ГБ"] - 26) < 2.5


def test_early_tail_sale_flagged():
    """Распродажа 32 ГБ на 2+ дня раньше медианы концов — «долю уменьшить» и без снимков остатков."""
    r = _micro(dict(MICRO, sale=dict(MICRO["sale"], **{"32 ГБ": (6, 0.42, 2.5)})), with_stock=False)
    v = r["refs"][0]["variants"]
    assert v["32 ГБ"]["sale"] == 7 and v["32 ГБ"]["sale_flag"]
    assert not v["512 ГБ"]["sale_flag"]
    assert any("32 ГБ — хвост распродавался" in w for w in r["warnings"])


SD = {"key": "2026-11-01", "start": date(2026, 11, 10), "days": 20, "variants": {"64 ГБ": 300},
      "curve": [0.5, 0.8, 1, 1, 1, 1, 0.58, 0.29, 0.1, 0.05, 0.02]}


def test_soldout_days_filled_by_decay():
    """Как 3 сд / 4 сд: с 7-го дня продажи падают — кончился товар. По остаткам: снимок < 20% наибольшего."""
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [dict(SD, out={"64 ГБ": 6})])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert ref["soldout"] == 6 and ref["filled"][6:] == [True] * (len(ref["filled"]) - 6)
    c = ref["curve"]
    assert abs(c[6] - 300 * 0.93) < 6 and abs(c[7] - 300 * 0.93 ** 2) < 6
    assert any("образец распродан на 7-й день" in w and "д6…д13" in w for w in r["warnings"])
    # размер больше, чем продал образец: 14 дн. досчитаны, а не обрезаны распродажей
    assert r["sold_target"] > 1.3 * ref["sold"]


def test_soldout_by_sold_share_without_stock():
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [SD], with_stock=False)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert ref["soldout"] is not None and 5 <= ref["soldout"] <= 7
    assert any("больше 80%" in w for w in r["warnings"])


def test_short_share_window_less_weight():
    g1 = dict(MICRO, out=dict(MICRO["out"], **{"64 ГБ": 3}))
    g2 = dict(MICRO, key="2026-10-01", start=date(2026, 10, 10))
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [g1, g2])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL,
                    ["2026-11-01", "2026-10-01"], rules=NOCAL, today=TODAY_M, path=path)
    k = {x["key"]: x["share_k"] for x in r["refs"]}
    assert k["2026-11-01"] == 0.6 and k["2026-10-01"] == 1
    assert any("окно всего 3 дн." in w and "60%" in w for w in r["warnings"])


def test_price_differs_from_other_refs():
    g1 = dict(MICRO, early_price={"32 ГБ": (30, 1.25)})     # 32 ГБ в этом образце на 25% дороже
    g2 = dict(MICRO, key="2026-10-01", start=date(2026, 10, 10))
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [g1, g2])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL,
                    ["2026-11-01", "2026-10-01"], rules=NOCAL, today=TODAY_M, path=path)
    v = {x["key"]: x["variants"] for x in r["refs"]}
    assert "+25%" in v["2026-11-01"]["32 ГБ"]["price_note"] and "у другого образца" in v["2026-11-01"]["32 ГБ"]["price_note"]
    assert "-20%" in v["2026-10-01"]["32 ГБ"]["price_note"]
    assert "price_note" not in v["2026-11-01"]["64 ГБ"]
    assert all(x["share_k"] == 0.75 for x in r["refs"])           # предупреждение о цене — вес в долях ×0,75
    assert any("32 ГБ продавался по" in w and "искажена ценой" in w for w in r["warnings"])



def test_sale_calendar_days_are_gaps():
    """11.11 (2-й день образца) и «Чёрная пятница» — не обычный спрос: пропуск, досчёт по соседним."""
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [MICRO])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules={}, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert ref["daily"][1]["date"] == "2026-11-11" and not ref["daily"][1]["use"]
    assert ref["filled"][1] and not ref["filled"][0]
    assert NB.black_friday(2026) == date(2026, 11, 27)
    assert NB.sale_event(NB.DM.check_rules({}), "2026-11-29") == "Чёрная пятница"
    assert NB.sale_event(NB.DM.check_rules({}), "2026-12-01") is None


def test_out_when_few_units_left_in_clusters():
    """Объём «кончился», когда в большинстве кластеров осталось по 3 шт (меньше 5), а не 0."""
    with tempfile.TemporaryDirectory() as d:
        g = [{"key": "2026-11-01", "start": date(2026, 10, 14), "variants": {"64 ГБ": 20, "128 ГБ": 30},
              "thin": {"128 ГБ": 5}, "thin_left": 3}]
        path = F.build_groups(d, TODAY, g)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY, path=path)
    assert r["refs"][0]["first_out"] == "128 ГБ" and r["refs"][0]["variants"]["128 ГБ"]["out"] == 6


def test_window_closes_at_tail_sale():
    g = dict(MICRO, out={}, sale={"32 ГБ": (6, 0.42, 2.5)})
    r = _micro(g)
    ref = r["refs"][0]
    assert ref["cut"] == 7 and ref["cut_why"] == "распродажа 32 ГБ"
    assert ref["share_days"] == 6


def test_next_batch_start_inside_sample():
    nxt = dict(MICRO, key="2026-11-20", start=date(2026, 11, 16), out={}, sale={})
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [dict(MICRO, out={}, sale={}), nxt])
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert ref["next_batch"] == {"key": "2026-11-20", "start": "2026-11-16", "day": 6}
    assert ref["soldout"] == 6 and "следующей партии" in ref["soldout_why"]
    assert ref["cut"] == 7 and ref["cut_why"] == "старт следующей партии"
    assert any("стартовала следующая партия 2026-11-20" in w for w in r["warnings"])



def test_price_moved_from_start_ends_window():
    """Цена 128 ГБ с 6-го дня на 15% выше стартовой — дальше объём пропуск, окно долей кончается."""
    r = _micro(dict(MICRO, price_from={"128 ГБ": (5, 1.15)}))
    ref = r["refs"][0]
    assert ref["variants"]["128 ГБ"]["moved"] == 6
    assert ref["cut"] == 6 and ref["cut_why"] == "цена 128 ГБ +15% к стартовой"
    assert ref["variants"]["128 ГБ"]["usual"] == ref["variants"]["128 ГБ"]["start_price"]   # цена образца — по окну


def test_low_orders_out_without_stock():
    """Заказов 64 ГБ в день меньше 15% среднего — «кончился» на д10 (11-й день), а не когда продажи кончатся совсем."""
    r = _micro(MICRO, with_stock=False)
    v = r["refs"][0]["variants"]["64 ГБ"]
    assert v["out"] == 11 and v["out_how"] == "заказы_мало"


def test_journal_events_from_statistics():
    """Ручные события журнала «Статистики Ozon»: 11.11 по магазину — день пропуск; событие по группе 15.11 15:00 —
    конец окна долей; «Распродажа остатков» — конец кривой."""
    ev = [("shop", None, None, "other", "2026-11-11 00:00", "11.11"),
          ("group", None, "2026-11-01", "other", "2026-11-15 15:00", "5 сд — смена цены")]
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [MICRO], events=ev)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert not ref["daily"][1]["use"] and ref["filled"][1]                 # 11.11
    assert ref["cut"] == 6 and ref["cut_why"].startswith("событие: 5 сд — смена цены (15.11.2026 15:00")
    assert any("события журнала" in w and "11.11.2026 11.11" in w for w in r["warnings"])
    ev2 = [("group", None, "2026-11-01", "clearance", "2026-11-17 10:00", "Распродажа остатков")]
    with tempfile.TemporaryDirectory() as d:
        path = F.build_groups(d, TODAY_M, [dict(MICRO, out={})], events=ev2)
        r = NB.plan({"client_id": "123"}, [{"sku": "1", "qty": 0, "name": "64 ГБ"}], CL, ["2026-11-01"],
                    rules=NOCAL, today=TODAY_M, path=path)
    ref = r["refs"][0]
    assert ref["soldout"] == 7 and "Распродажа остатков" in ref["soldout_why"]
