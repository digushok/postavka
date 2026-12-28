"""Расчёт распределения закупки по городам и разбиение на грузоместа.

Чистые функции без обращений к сети — их легко проверять тестами.
"""
import re
from fractions import Fraction

METHOD_REMAINDER_CITY = "remainder_city"   # весь остаток в один город
METHOD_FAIR = "fair"                       # по наибольшему остатку
METHOD_FLOOR = "floor"                     # округлить вниз, остаток не распределять

MAX_BOXES_PER_REQUEST = 30   # /v1/cargoes/create принимает не больше 30 коробок за раз


def unit_of(p):
    """Кратность товара, шт: multiple = True — целыми коробками (box_size), число — кратно ему (коробка до 20, кратно 5:
    грузоместа по 5, 10, 15 или 20 — 6.12.0), пусто — 1."""
    m = p.get("multiple")
    if not m:
        return 1
    return max(1, int((p.get("box_size") if m is True else m) or 1))


def _frac(x):
    return Fraction(str(x)) if x not in (None, "") else Fraction(0)


def distribute(products, cities, method=METHOD_REMAINDER_CITY, remainder_city=None):
    """Распределяет количество каждого товара по городам.

    products: [{sku, qty, box_size, multiple}]
    cities:   [{cluster_id, share}]  (доли в любых единицах, нормируются)
    remainder_city: cluster_id города для остатка (по умолчанию — с наибольшей долей)

    Если у товара задана кратность (unit_of: целая коробка или своё число), делим кратно ей,
    а «рассыпные» штуки (не набравшие кратность) отправляем в город для остатка.

    Возвращает (matrix, unassigned):
      matrix[cluster_id][sku] = количество,
      unassigned[sku] = нераспределённое количество (только для METHOD_FLOOR).
    """
    shares = [_frac(c.get("share")) for c in cities]
    total_share = sum(shares)
    matrix = {str(c["cluster_id"]): {} for c in cities}
    unassigned = {}
    if not cities:
        return matrix, {str(p["sku"]): int(p.get("qty") or 0) for p in products}

    ids = [str(c["cluster_id"]) for c in cities]
    if remainder_city is None or str(remainder_city) not in ids:
        best = max(range(len(cities)), key=lambda i: (shares[i], -i))
        rem_id = ids[best]
    else:
        rem_id = str(remainder_city)

    for p in products:
        sku = str(p["sku"])
        qty = int(p.get("qty") or 0)
        unit = unit_of(p)
        units_total, loose = divmod(qty, unit)

        if total_share <= 0:
            for cid in ids:
                matrix[cid][sku] = 0
            unassigned[sku] = qty
            continue

        exact = [units_total * s / total_share for s in shares]
        base = [int(e) for e in exact]          # floor для неотрицательных
        rem_units = units_total - sum(base)

        if method == METHOD_FAIR and rem_units:
            order = sorted(range(len(cities)),
                           key=lambda i: (-(exact[i] - base[i]), -shares[i], i))
            for i in order[:rem_units]:
                base[i] += 1
            rem_units = 0
        elif method == METHOD_REMAINDER_CITY and rem_units:
            base[ids.index(rem_id)] += rem_units
            rem_units = 0

        for i, cid in enumerate(ids):
            matrix[cid][sku] = base[i] * unit

        left = rem_units * unit + loose
        if left and method != METHOD_FLOOR:
            matrix[rem_id][sku] += left
            left = 0
        if left:
            unassigned[sku] = left
    return matrix, unassigned


def split_boxes(qty, box_size):
    """Разбивает количество на коробки: полные по box_size + одна с остатком.
    Без box_size — всё в одну коробку. Возвращает список количеств."""
    qty = int(qty or 0)
    box = int(box_size or 0)
    if qty <= 0:
        return []
    if box <= 0:
        return [qty]
    full, rest = divmod(qty, box)
    return [box] * full + ([rest] if rest else [])


LAYOUT_RE = re.compile(r"^(\d+)\s*([*xх×]|по)\s*(\d+)$", re.I)


def parse_layout(text):
    """Раскладка по коробкам: «24×10+14+10» = 10 коробок по 24, одна на 14, одна на 10.
    «A×B» (или A*B, AxB) — коробки по A шт, B штук коробок (как пишет пользователь: «30×2» — две по 30);
    «B по A» — B коробок по A шт; число без × — одна коробка.
    Возвращает [[коробок, шт], …] или None, если это просто число (делится по «В коробке, шт»)."""
    s = str(text or "").strip().replace(" ", "").replace("\u00a0", "")
    if not s or not re.search(r"[+*xх×]|по", s, re.I):
        return None
    out = []
    for part in s.split("+"):
        if not part:
            continue
        m = LAYOUT_RE.match(part)
        if m:
            a, b = int(m.group(1)), int(m.group(3))
            n, q = (a, b) if m.group(2).lower() == "по" else (b, a)
        elif part.isdigit():
            n, q = 1, int(part)
        else:
            raise ValueError(f"не понял «{part}» — пишите так: 24×10+14+10 (10 коробок по 24, одна на 14, одна на 10)")
        if n > 0 and q > 0:
            out.append([n, q])
    if not out:
        raise ValueError("в раскладке нет ни одной коробки")
    return out


def layout_total(layout):
    return sum(int(n) * int(q) for n, q in layout or [])


def layout_boxes(layout):
    return [int(q) for n, q in layout for _ in range(int(n))]


def build_boxes(matrix, products, city_order, layouts=None):
    """Строит список грузомест по каждому городу.

    layouts — {cluster_id: {sku: [[коробок, шт], …]}}: раскладка, заданная вручную (используется,
    если её сумма равна количеству в ячейке). Возвращает {cluster_id: [{key, sku, qty}]} — в коробке один SKU.
    """
    info = {str(p["sku"]): p for p in products}
    result = {}
    for cid in city_order:
        cid = str(cid)
        boxes = []
        n = 0
        for p in products:
            sku = str(p["sku"])
            qty = matrix.get(cid, {}).get(sku, 0)
            lay = ((layouts or {}).get(cid) or {}).get(sku)
            qs = layout_boxes(lay) if lay and layout_total(lay) == int(qty or 0) else \
                split_boxes(qty, info[sku].get("box_size"))
            for q in qs:
                n += 1
                boxes.append({"key": f"b{n:03d}-{sku}-{q}", "sku": sku, "qty": q})
        result[cid] = boxes
    return result


def group_boxes(boxes_by_city, products, city_order, city_names=None):
    """Группирует одинаковые по составу коробки (SKU + количество).

    Возвращает список групп в порядке товаров, затем по убыванию количества в коробке:
      {id, sku, qty, name, total, cities: [{cluster_id, name, count}]}
    """
    city_names = city_names or {}
    pindex = {str(p["sku"]): i for i, p in enumerate(products)}
    pname = {str(p["sku"]): (p.get("short") or p.get("name") or str(p["sku"])) for p in products}
    groups = {}
    for cid in city_order:
        cid = str(cid)
        for b in boxes_by_city.get(cid, []):
            k = (b["sku"], b["qty"])
            g = groups.setdefault(k, {"sku": b["sku"], "qty": b["qty"], "name": pname.get(b["sku"], b["sku"]),
                                      "total": 0, "cities": {}})
            g["total"] += 1
            g["cities"][cid] = g["cities"].get(cid, 0) + 1
    out = []
    for (sku, qty), g in sorted(groups.items(), key=lambda kv: (pindex.get(kv[0][0], 9999), -kv[0][1])):
        out.append({
            "id": f"{sku}x{qty}",
            "sku": sku, "qty": qty, "name": g["name"], "total": g["total"],
            "cities": [{"cluster_id": c, "name": city_names.get(c, c), "count": n} for c, n in g["cities"].items()],
        })
    return out


def chunks(lst, size=MAX_BOXES_PER_REQUEST):
    return [lst[i:i + size] for i in range(0, len(lst), size)]


# Название партии (5.4.0): «категория товаров + дата создания», например «Карты памяти 21.12.2026».
# Вручную вписанное («Переименовать») — главнее; пустое — снова такое.
EXTRA_CATS = ((r"повербанк|power\s?bank|внешн\w* аккумулятор|\bpb\b", "Повербанки"),
              (r"геймпад|джойстик|gamepad", "Геймпады"), (r"видеоняня|радионяня|няня", "Видеоняни"),
              (r"регистратор", "Видеорегистраторы"), (r"камер", "Камеры"))


def item_category(name, cats=None, sku=None):
    """Категория товара для названия партии: по названию, иначе тип Озона из «Статистики Ozon», иначе None."""
    import newbatch as NB
    k = NB.kind_of(name)
    if k:
        return NB.KINDS[k].capitalize()
    n = str(name or "").lower().replace("ё", "е")
    for rx, cat in EXTRA_CATS:
        if re.search(rx, n):
            return cat
    return (cats or {}).get(str(sku)) if sku is not None else None


def batch_category(products, cats=None, kind=None):
    """Категория партии по её товарам: одна — «Карты памяти», две — «Карты памяти и флешки», больше — «Разные товары»."""
    import newbatch as NB
    found = []
    for x in products or []:
        c = item_category(x.get("name"), cats, x.get("sku")) or item_category(x.get("short"))
        if c and c not in found:
            found.append(c)
    if not found and kind in NB.KINDS:
        found = [NB.KINDS[kind].capitalize()]
    if not found:
        return "Товары"
    if len(found) == 1:
        return found[0]
    if len(found) == 2:
        return found[0] + " и " + found[1][:1].lower() + found[1][1:]
    return "Разные товары"


def auto_title(products, created, cats=None, kind=None):
    return f"{batch_category(products, cats, kind)} {str(created or '').split(' ')[0]}".strip()
