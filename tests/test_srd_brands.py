"""4.4.0: магазин SRD — две марки карт в одной партии (REMAX и BOROFONE), вид товара, общий срок магазина."""
import newbatch as NB
import planning as PL

R = "Карта памяти microSD {} / microSDXC REMAX {} / Карта расширения памяти"
B = "Карта памяти microSD {} / microSDXC BOROFONE {} / Карта расширения памяти"


def test_line_of_brands():
    assert NB.line_of(R.format("128 ГБ", "128 ГБ")) == "remax"
    assert NB.line_of(R.format("1ТБ", "1 ТБ")) == "remax"
    assert NB.line_of(B.format("64 ГБ", "64 ГБ")) == "borofone"


def test_ref_skus_main_brand():
    var = {"r64": "64 ГБ", "r128": "128 ГБ", "r256": "256 ГБ", "r512": "512 ГБ", "b64": "64 ГБ", "b128": "128 ГБ"}
    names = {"r64": R.format("64 ГБ", ""), "r128": R.format("128 ГБ", ""), "r256": R.format("256 ГБ", ""),
             "r512": R.format("512 ГБ", ""), "b64": B.format("64 ГБ", ""), "b128": B.format("128 ГБ", "")}
    # BOROFONE продаётся больше, но у REMAX больше объёмов — цены объёма по REMAX
    ref = NB.ref_skus(var, names, {"b64": 500, "b128": 500, "r64": 10})
    assert ref == {"64 ГБ": "r64", "128 ГБ": "r128", "256 ГБ": "r256", "512 ГБ": "r512"}


def _orders(rows):
    return [(sku, "2026-12-01", "2026-12-01", 1000, q, name, 0, "Москва", "Москва") for sku, name, q in rows]


def test_within_split_two_brands():
    prof = {"key": "6сд", "cluster_orders": _orders([("1", R.format("128 ГБ", ""), 300), ("2", B.format("128 ГБ", ""), 100),
                                                      ("3", R.format("64 ГБ", ""), 200)])}
    products = [{"sku": "n1", "name": R.format("128 ГБ", ""), "variant": "128 ГБ"},
                {"sku": "n2", "name": B.format("128 ГБ", ""), "variant": "128 ГБ"},
                {"sku": "n3", "name": R.format("64 ГБ", ""), "variant": "64 ГБ"}]
    w = []
    out = NB.within_split(products, [prof], {"6сд": 1.0}, {"128 ГБ": 0.6, "64 ГБ": 0.4}, w)
    assert abs(out["n1"] - 0.45) < 1e-9 and abs(out["n2"] - 0.15) < 1e-9 and out["n3"] == 0.4
    assert abs(sum(out.values()) - 1.0) < 1e-9          # раньше было 0,6 + 0,6 + 0,4 = 160%
    assert w and "по продажам марок" in w[0]


def test_within_split_unknown_brand_equal():
    products = [{"sku": "a", "name": "Карта памяти microSD 128 ГБ KINGSTON", "variant": "128 ГБ"},
                {"sku": "b", "name": "Карта памяти microSD 128 ГБ SANDISK", "variant": "128 ГБ"}]
    out = NB.within_split(products, [{"key": "x", "cluster_orders": []}], {"x": 1.0}, {"128 ГБ": 1.0}, [])
    assert out == {"a": 0.5, "b": 0.5}


def test_kind_of_not_router_or_charger():
    assert NB.kind_of("Роутер WIFI с сим картой+провод / Роутер wifi для дома") is None
    assert NB.kind_of("Пусковое устройство, USB выход") is None
    assert NB.kind_of("USB-флеш накопитель 64 ГБ / USB-Флешка 64 ГБ / Flash карта 3.0") == "flash"
    assert NB.kind_of("7сд") == "card" and NB.kind_of("10юсб") == "flash"


def test_guess_line_tools_not_powerbank():
    assert PL.guess_line(["Шуруповерт аккумуляторный бесщеточный, 2 АКБ"]) is None
    assert PL.guess_line(["Пусковое устройство, зарядное устройство для аккумуляторов автомобиля"]) is None
    assert PL.guess_line(["Power bank 20000 mAh, внешний аккумулятор"]) == "pb"


def test_default_line_rules_srd_names():
    rules = PL.DEFAULT_LINE_RULES if hasattr(PL, "DEFAULT_LINE_RULES") else None
    if rules is None:
        return
    assert PL.line_by_rule("6сд", rules) == "micro" and PL.line_by_rule("7юсб", rules) == "usb"


def test_lead_shop_fallback():
    rules = {"lead_time_days": 7}
    sup = {"lead": {"1": (3.0, 4)}, "lead_all": (5.0, 9)}
    assert PL.lead_for(sup, rules, "1") == (3.0, "по заявкам")
    assert PL.lead_for(sup, rules, "2") == (5.0, "по заявкам магазина")
    assert PL.lead_for({"lead": {}, "lead_all": None}, rules, "2") == (7.0, "настройка")
