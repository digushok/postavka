"""Сборка PDF этикеток по одинаковым грузоместам и лист сборки."""
import html
import os
import re

from pypdf import PdfReader, PdfWriter


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", str(s)).strip()
    return re.sub(r"\s+", " ", s)[:120] or "file"


def merge(paths, out_path):
    w = PdfWriter()
    pages = 0
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        r = PdfReader(p)
        for page in r.pages:
            w.add_page(page)
            pages += 1
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as f:
        w.write(f)
    return pages


def build_outputs(batch, bdir):
    """Собирает PDF по группам, общий PDF и лист сборки. Возвращает batch['files']."""
    groups = batch.get("groups") or []
    ships = [s for s in batch["shipments"] if not s.get("cancelled")]
    out_dir = os.path.join(bdir, "Этикетки")
    os.makedirs(out_dir, exist_ok=True)
    for f in os.listdir(out_dir):
        if f.lower().endswith(".pdf"):
            try:
                os.remove(os.path.join(out_dir, f))
            except OSError:
                pass

    files = {"groups": [], "all": None, "packing": None}
    all_paths = []
    for n, g in enumerate(groups, 1):
        paths = []
        missing = 0
        for s in ships:
            rel = (s.get("labels") or {}).get(g["id"])
            if rel:
                paths.append(os.path.join(bdir, rel))
            elif any(b["sku"] == g["sku"] and b["qty"] == g["qty"] for b in s.get("boxes", [])):
                missing += 1
        fname = safe_name(f"{n:02d} — {g['name']} × {g['qty']} шт — {g['total']} кор") + ".pdf"
        pages = merge(paths, os.path.join(out_dir, fname)) if paths else 0
        files["groups"].append({"id": g["id"], "file": f"Этикетки/{fname}" if paths else None,
                                "pages": pages, "missing": missing})
        all_paths += paths
    if all_paths:
        merge(all_paths, os.path.join(out_dir, "00 — Все этикетки.pdf"))
        files["all"] = "Этикетки/00 — Все этикетки.pdf"
    write_packing(batch, os.path.join(bdir, "Лист сборки.html"))
    files["packing"] = "Лист сборки.html"
    return files


def write_packing(batch, path):
    e = html.escape
    groups = batch.get("groups") or []
    ships = [s for s in batch["shipments"] if not s.get("cancelled")]
    rows = []
    for n, g in enumerate(groups, 1):
        cities = ", ".join(f"{e(c['name'])}{' ×' + str(c['count']) if c['count'] > 1 else ''}" for c in g["cities"])
        rows.append(f"<tr><td class=n>{n:02d}</td><td><b>{e(g['name'])}</b><div class=m>SKU {e(g['sku'])}</div></td>"
                    f"<td class=r><b>{g['qty']}</b> шт</td><td class=r><b>{g['total']}</b></td><td>{cities}</td>"
                    f"<td class=chk></td></tr>")
    city_rows = []
    for s in ships:
        nb = len(s.get("boxes", []))
        units = sum(b["qty"] for b in s.get("boxes", []))
        city_rows.append(f"<tr><td>{e(s['name'])}</td><td>{e(str(s.get('order_number') or s.get('order_id') or '—'))}</td>"
                         f"<td class=r>{nb}</td><td class=r>{units}</td><td class=chk></td></tr>")
    kits_html = ""
    kits = batch.get("kits")
    if kits and kits.get("defs"):
        prods = batch.get("products") or []
        pname = {p["sku"]: (p.get("short") or p.get("name") or p["sku"]) for p in prods}
        head = "".join(f"<th class=r>{e(pname.get(p['sku'], p['sku']))}</th>" for p in prods)
        krows = []
        for d in kits["defs"]:
            n = sum(int((a or {}).get(d["id"]) or 0) for a in kits["alloc"].values())
            cells = "".join(f"<td class=r>{int(d['items'].get(p['sku']) or 0)}</td>" for p in prods)
            krows.append(f"<tr><td><b>Набор {e(d['id'])}</b></td>{cells}<td class=r><b>{n}</b></td></tr>")
        names = {(s.get("key") or s["cluster_id"]): s["name"] for s in ships}
        crows = []
        for cid, a in kits["alloc"].items():
            if cid in names and any(int(v or 0) for v in (a or {}).values()):
                txt = " + ".join(f"{int(v)} × {e(k)}" for k, v in (a or {}).items() if int(v or 0))
                crows.append(f"<tr><td>{e(names[cid])}</td><td>{txt}</td><td class=chk></td></tr>")
        kits_html = (f"<h2>Наборы</h2><table><tr><th>Набор</th>{head}<th class=r>Наборов</th></tr>{''.join(krows)}</table>"
                     f"<table><tr><th>Кластер</th><th>Наборы</th><th>✓</th></tr>{''.join(crows)}</table>")
    slot = batch.get("chosen_slot_human") or ""
    doc = f"""<!doctype html><html lang=ru><meta charset=utf-8><meta name="viewport" content="width=device-width, initial-scale=1"><title>Лист сборки {e(batch['id'])}</title>
<style>body{{font:13px/1.4 system-ui,Segoe UI,Arial;margin:24px;color:#111}}h1{{font-size:18px;margin:0 0 4px}}
.m{{color:#666;font-size:11px}}table{{border-collapse:collapse;width:100%;margin:12px 0 24px}}
td,th{{border:1px solid #bbb;padding:6px 8px;text-align:left;vertical-align:top}}th{{background:#f2f2f2;font-weight:600}}
.r{{text-align:right;white-space:nowrap}}.n{{width:28px;color:#666}}.chk{{width:40px}}h2{{font-size:15px;margin:16px 0 0}}
@media screen and (max-width:1000px){{
body{{margin:10px;overflow-wrap:anywhere}}table{{display:block;overflow-x:auto}}
td,th{{padding:5px;overflow-wrap:normal}}td:first-child,th:first-child{{position:sticky;left:0;background:#f2f2f2;max-width:32vw;overflow-wrap:anywhere}}
}}
@media print{{body{{margin:8mm}}}}</style>
<h1>Лист сборки — партия {e(batch['id'])}</h1>
<div class=m>Точка отгрузки: {e((batch.get('dropoff') or {}).get('name') or '—')} · Таймслот: {e(slot)}</div>
{kits_html}
<h2>Коробки по составу</h2>
<table><tr><th>№</th><th>Товар</th><th class=r>В коробке</th><th class=r>Коробок</th><th>Города</th><th>✓</th></tr>
{''.join(rows)}</table>
<h2>По городам</h2>
<table><tr><th>Город</th><th>Заявка</th><th class=r>Коробок</th><th class=r>Штук</th><th>✓</th></tr>
{''.join(city_rows)}</table></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)


# ================================================================ ПРОВЕРКА ЭТИКЕТОК
import hashlib  # noqa: E402


def cargo_ids_on_page(page, ids):
    """Какие из номеров грузомест напечатаны на странице (целым числом, не частью другого)."""
    try:
        raw = page.extract_text() or ""
    except Exception:
        raw = ""
    flat = re.sub(r"\s+", "", raw)
    out = []
    for c in ids:
        pat = rf"(?<!\d){int(c)}(?!\d)"
        if re.search(pat, raw) or re.search(pat, flat):
            out.append(int(c))
    return sorted(set(out))


def page_hash(page):
    """«Отпечаток» страницы: содержимое и картинки (штрихкод). Разные этикетки — разные отпечатки."""
    h = hashlib.sha1()
    try:
        data = page.get_contents()
        h.update(data.get_data() if data is not None else b"")
    except Exception:
        pass
    try:
        xo = (page.get("/Resources") or {}).get("/XObject") or {}
        for name in sorted(xo.keys()):
            try:
                h.update(xo[name].get_object().get_data())
            except Exception:
                h.update(str(name).encode())
    except Exception:
        pass
    return h.hexdigest()


def verify_outputs(batch, bdir):
    """Итоговая проверка файлов этикеток: каждая этикетка ровно один раз, в файле своего состава,
    страниц столько же, сколько грузомест."""
    ships = [s for s in batch["shipments"] if not s.get("cancelled") and s.get("status") == "done"]
    expected = {}          # номер грузоместа -> (состав, поставка)
    for s in ships:
        for b in s["boxes"]:
            cid = (s.get("cargo_ids") or {}).get(str(b["key"]))
            if cid:
                expected[int(cid)] = (f"{b['sku']}x{b['qty']}", s)
    all_ids = list(expected)
    groups = {g["id"]: g for g in batch.get("groups") or []}
    files = [f for f in (batch.get("files") or {}).get("groups") or [] if f.get("file")]
    problems, bad_ships = [], set()
    seen, hashes, pages_total, readable = {}, {}, 0, 0
    for f in files:
        gname = groups.get(f["id"], {}).get("name", f["id"])
        gqty = groups.get(f["id"], {}).get("qty", "")
        for n, page in enumerate(PdfReader(os.path.join(bdir, f["file"])).pages, 1):
            pages_total += 1
            where = f"«{gname} × {gqty} шт», стр. {n}"
            hp = page_hash(page)
            if hp in hashes:
                problems.append(f"{where}: такая же страница уже есть ({hashes[hp]})")
            hashes.setdefault(hp, where)
            ids = cargo_ids_on_page(page, all_ids)
            if not ids:
                continue
            readable += 1
            if len(ids) > 1:
                problems.append(f"{where}: на странице несколько номеров грузомест")
                continue
            c = ids[0]
            if c in seen:
                problems.append(f"{where}: этикетка грузоместа {c} повторяется (уже была: {seen[c]})")
                bad_ships.add(expected[c][1].get("key") or expected[c][1]["cluster_id"])
            seen.setdefault(c, where)
            if expected[c][0] != f["id"]:
                problems.append(f"{where}: этикетка грузоместа {c} не из этого состава")
                bad_ships.add(expected[c][1].get("key") or expected[c][1]["cluster_id"])
    if pages_total != len(expected):
        problems.insert(0, f"страниц {pages_total}, а грузомест {len(expected)}")
    if readable:
        for c, (gid, s) in expected.items():
            if c not in seen:
                g = groups.get(gid, {})
                problems.append(f"нет этикетки грузоместа {c} ({s['name']}, {g.get('name', gid)} × {g.get('qty', '')} шт)")
                bad_ships.add(s.get("key") or s["cluster_id"])
    how = "по номерам грузомест" if readable else "по изображению страниц (номера не читаются)"
    ok = not problems
    summary = (f"{len(expected)} этикеток — все разные, по одной на каждое грузоместо (проверено {how})" if ok
               else f"найдено проблем: {len(problems)}")
    return {"ok": ok, "summary": summary, "problems": problems[:50], "bad_ships": sorted(bad_ships),
            "boxes": len(expected), "pages": pages_total, "at": __import__("time").strftime("%d.%m %H:%M")}


# ---------------- штрихкоды товаров (этикетка товара из кабинета Озона)
def _failed(s):
    """Заявки в Озоне пока нет (не удалась, ещё создаётся или ждёт повтора) — в штрихкоды и грузоместа
    город не входит. Как только заявка создана — входит; файлы собираются заново при каждом скачивании."""
    return not s.get("order_id")


def failed_cities(batch, sku):
    """Города с этим товаром, которых пока нет в файлах, потому что заявка ещё не создана."""
    sku = str(sku)
    return [s.get("name") or "" for s in batch.get("shipments") or []
            if not s.get("cancelled") and _failed(s) and int((s.get("items") or {}).get(sku) or 0) > 0]


def plan_sig(plan):
    """Короткая подпись плана штрихкодов — чтобы заметить, что состав изменился после отметки «Готово»."""
    return ";".join(f"{c}:{q}" for c, q in plan)


def _ships_of_sku(batch, sku):
    """Поставки, в которых есть товар: [(поставка, шт)], по возрастанию количества (при равенстве — как в таблице).
    Отменённые и те, заявку по которым создать не удалось, не входят — иначе штрихкоды напечатаются для города,
    куда товар не едет, и порядок пачек разойдётся с этикетками грузомест."""
    sku = str(sku)
    out = []
    for n, s in enumerate(batch.get("shipments") or []):
        if s.get("cancelled") or _failed(s):
            continue
        q = int((s.get("items_plan") or s.get("items") or {}).get(sku) or 0)   # items_plan — Озон пустил не всё,
                                                                            # а штрихкоды — по плану
        if q > 0:
            out.append((q, n, s))
    return [(s, q) for q, _, s in sorted(out, key=lambda x: (x[0], x[1]))]


def barcode_plan(batch, sku):
    """Сколько штук товара едет в каждый город: [(город, шт)], по возрастанию количества."""
    return [(s.get("name") or "", q) for s, q in _ships_of_sku(batch, sku)]


def _box_order(batch, s, sku, plan=False):
    """Коробки товара в поставке в том порядке, в каком их этикетки идут в файле «Грузоместа».
    plan=True — запланированные коробки (Озон пустил не всё, а штрихкоды печатаются по плану)."""
    gids = [g["id"] for g in batch.get("groups") or [] if str(g["sku"]) == sku]
    src = s.get("boxes_plan") if plan and s.get("items_plan") else s.get("boxes")
    mine = [b for b in src or [] if str(b["sku"]) == sku]
    gid = lambda b: f"{b['sku']}x{b['qty']}"  # noqa: E731
    return sorted(mine, key=lambda b: gids.index(gid(b)) if gid(b) in gids else len(gids))


def barcode_box_plan(batch, sku):
    """Пачки штрихкодов по коробкам: [(город, шт, № коробки, коробок в городе)] — в том же порядке,
    что и этикетки грузомест, чтобы пачка штрихкодов совпадала со своим грузоместом: по размеру коробки
    (по возрастанию, в файле — обратный порядок, большие сверху), при равенстве — по городам, как раньше."""
    sku = str(sku)
    out = []
    for s, q in _ships_of_sku(batch, sku):
        boxes = _box_order(batch, s, sku, plan=True)
        qs = [int(b["qty"]) for b in boxes] if sum(int(b["qty"]) for b in boxes) == q else [q]
        out += [(s.get("name") or "", x, i, len(qs)) for i, x in enumerate(qs, 1)]
    return sorted(out, key=lambda r: r[1])         # по размеру коробки (в файле — от большей), как cargo_plan


def cargo_sizes(batch, sku):
    """Какие грузоместа у товара во всей партии: [(штук в грузоместе, сколько таких)], большие сверху — как в файле
    «Грузоместа». По настоящим коробкам заявок (Озон пустил не всё — без непринятых)."""
    sku = str(sku)
    n = {}
    for s, _ in _ships_of_sku(batch, sku):
        for b in _box_order(batch, s, sku):
            n[int(b["qty"])] = n.get(int(b["qty"]), 0) + 1
    return sorted(n.items(), reverse=True)


def cargo_plan(batch, bdir, sku):
    """Этикетки грузомест одного товара — файлы Озона по городам в том же порядке, что и штрихкоды.
    Возвращает ([(путь к PDF, штук товара в каждом грузоместе этого файла)], сколько поставок ещё без этикеток)."""
    sku = str(sku)
    gids = [g["id"] for g in batch.get("groups") or [] if str(g["sku"]) == sku]
    paths, missing = [], 0
    for s, _ in _ships_of_sku(batch, sku):
        mine = [g for g in gids if any(str(b["sku"]) == sku and f"{b['sku']}x{b['qty']}" == g
                                       for b in s.get("boxes") or [])]
        have = [(os.path.join(bdir, s["labels"][g]), int(g.rsplit("x", 1)[1])) for g in mine
                if (s.get("labels") or {}).get(g) and os.path.exists(os.path.join(bdir, s["labels"][g]))]
        if len(have) < len(mine):
            missing += 1
        paths += have
    # по размеру коробки: в файле (порядок обратный) сначала самые большие грузоместа всех городов, при равенстве —
    # как раньше (город с большим количеством выше); тот же порядок — у пачек штрихкодов (barcode_box_plan)
    return sorted(paths, key=lambda x: x[1]), missing


def check_label_pdf(path):
    """Загруженный файл — PDF хотя бы с одной страницей. Возвращает размер страницы в мм."""
    r = PdfReader(path)
    if not r.pages:
        raise ValueError("в файле нет страниц")
    box = r.pages[0].mediabox
    return round(float(box.width) / 72 * 25.4), round(float(box.height) / 72 * 25.4)


_FONT = None


def _font():
    """Шрифт с кириллицей для информационных этикеток (лежит в программе: fonts/)."""
    global _FONT
    if _FONT is None:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        import sys
        root = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
        pdfmetrics.registerFont(TTFont("DejaVuBold", os.path.join(root, "fonts", "DejaVuSans-Bold.ttf")))
        _FONT = "DejaVuBold"
    return _FONT


def info_page(width, height, lines, u=None):
    """Информационная этикетка размером с этикетку товара: строки крупно, по центру.
    lines — [(текст, доля высоты этикетки)]. u — направление строк, как у текста этикеток в файле
    (Озон кладёт горизонтальную этикетку и на вертикальную страницу, повёрнутой). Возвращает страницу pypdf."""
    import io
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    font = _font()
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width, height))
    if u and abs(u[1]) > abs(u[0]):                   # строки идут вдоль высоты страницы
        if u[1] < 0:
            c.transform(0, -1, 1, 0, 0, height)
        else:
            c.transform(0, 1, -1, 0, width, 0)
        width, height = height, width
    elif u and u[0] < 0:
        c.transform(-1, 0, 0, -1, width, height)
    pad = min(width, height) * 0.07
    sizes = []
    for text, share in lines:
        size = height * share
        tw = stringWidth(text, font, size)
        if tw > width - 2 * pad:                   # длинное — уменьшаем, чтобы влезло по ширине
            size *= (width - 2 * pad) / tw
        sizes.append(size)
    gap = height * 0.05
    total = sum(sizes) + gap * (len(lines) - 1)
    y = (height + total) / 2
    for (text, _), size in zip(lines, sizes):
        y -= size
        c.setFont(font, size)
        c.drawCentredString(width / 2, y + size * 0.18, text)
        y -= gap
    c.showPage()
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]


def _cargo_row(page):
    """Где на этикетке Озона строка с ID грузового места. Ищем подпись «ID ГРУЗОВОГО МЕСТА» и номер под ней
    по самому тексту страницы — так работает при любом повороте этикетки (Озон отдаёт и горизонтальные,
    и повёрнутые на вертикальной странице). Возвращает {u, v, base, end, fs} в координатах страницы:
    u — направление строки, v — «вверх» строки, base — начало строки номера, end — где номер кончается."""
    import math
    from reportlab.pdfbase.pdfmetrics import stringWidth
    items = []

    def visit(text, cm, tm, fd, fs):
        t = (text or "").strip()
        if not t:
            return
        a, b, c, d, e, f = [float(x) for x in tm]
        A, B, C, D, E, F = [float(x) for x in cm]
        m = (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
             e * A + f * C + E, e * B + f * D + F)              # tm × cm — куда текст попадает на странице
        sx, sy = math.hypot(m[0], m[1]), math.hypot(m[2], m[3])
        if not sx or not sy:
            return
        items.append({"t": t, "u": (m[0] / sx, m[1] / sx), "v": (m[2] / sy, m[3] / sy),
                      "p": (m[4], m[5]), "fs": float(fs or 0) * sy, "w": float(fs or 0) * sx})
    try:
        page.extract_text(visitor_text=visit)
    except Exception:
        return None
    head = next((x for x in items if "ГРУЗОВ" in x["t"].upper()), None)
    if not head:
        return None
    u, v = head["u"], head["v"]
    dot = lambda p, q: p[0] * q[0] + p[1] * q[1]
    hv = dot(head["p"], v)
    row = [x for x in items if abs(dot(x["u"], u) - 1) < 0.01 and x["t"].replace(" ", "").isdigit()
           and 4 < hv - dot(x["p"], v) < 45]
    if not row:
        return None
    low = max(dot(x["p"], v) for x in row)                 # ближайшая строка под подписью
    row = [x for x in row if abs(dot(x["p"], v) - low) < 6]
    main = min(row, key=lambda x: dot(x["p"], u))
    end = max(dot(x["p"], u) + stringWidth(x["t"], _font(), x["w"]) * 0.95 for x in row)
    # подпись под штрихкодом (номер грузоместа цифрами) — штрихкод рядом с ней, по ходу строки — дальше номера
    cap = [dot(x["p"], u) for x in items if x not in row and x["t"].replace(" ", "").isdigit()
           and len(x["t"].replace(" ", "")) >= 12 and dot(x["p"], u) > end]
    return {"u": u, "v": v, "base": main["p"], "end": end, "fs": max(x["fs"] for x in row),
            "barcode": max(cap) if cap else None}


def _stamp_qty(page, qty):
    """Дописывает «32 шт» на свободное место этикетки грузоместа Озона — в строке ID грузового места,
    сразу за номером, до рамки со штрихкодом. Место находится по тексту этикетки (см. _cargo_row);
    если текста нет (картинка) — по раскладке горизонтальной этикетки 120×75 мм."""
    import io
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    from pypdf import Transformation
    font = _font()
    box = page.mediabox
    x0, y0, w, h = float(box.left), float(box.bottom), float(box.width), float(box.height)
    text = f"{qty} шт"
    r = _cargo_row(page)
    if r:
        u, v = r["u"], r["v"]
        dot = lambda p, q: p[0] * q[0] + p[1] * q[1]
        corners = [(x0, y0), (x0 + w, y0), (x0, y0 + h), (x0 + w, y0 + h)]
        start = min(dot(c, u) for c in corners)
        length = max(dot(c, u) for c in corners) - start
        right = start + length * 0.835                     # рамка со штрихкодом справа (по ходу строки)
        if r.get("barcode") is not None:
            right = min(right, r["barcode"] - length * 0.17)   # штрихкод — полоса шириной ~1/6 этикетки у подписи
        left = r["end"] + 10
        room = right - left
        base_u = dot(r["base"], u)
        size = min(r["fs"] * 1.5, max(room, 1) / max(stringWidth(text, font, 1), 1))
        tx = right - base_u                                 # правый край надписи от начала строки
        org = r["base"]
    else:                                                   # этикетка без текста — горизонтальная раскладка
        u, v = (1.0, 0.0), (0.0, 1.0)
        size = min(h * 0.105, w * 0.32 / stringWidth(text, font, 1))
        org, tx = (x0, y0 + h * 0.185), w * 0.825
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(x0 + w, y0 + h))
    c.transform(u[0], u[1], v[0], v[1], org[0], org[1])     # оси строки: x — вдоль, y — вверх
    c.setFont(font, size)
    c.drawRightString(tx, 0, text)
    c.showPage()
    c.save()
    buf.seek(0)
    over = PdfReader(buf).pages[0]
    page = PdfWriter().add_page(page)             # pypdf 7: дорисовывать можно только на странице в файле
    page.merge_transformed_page(over, Transformation())
    return page


def _write_reversed(pages, out_path):
    """Страницы в обратном порядке (первая — последней, вторая — предпоследней и т. д.),
    каждая повёрнута на 180° — вверх ногами."""
    from pypdf.generic import NameObject, NumberObject
    w = PdfWriter()
    for page in reversed(pages):
        rot = (int(page.get("/Rotate", 0) or 0) + 180) % 360      # поворот исходной страницы + 180°
        w.add_page(page)[NameObject("/Rotate")] = NumberObject(rot)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as f:
        w.write(f)
    return len(pages)


def build_cargo(items, out_path, short):
    """Этикетки грузомест одного товара: информационный лист с коротким именем товара
    (размером с этикетку грузоместа) и этикетки Озона, на каждой дописано, сколько штук в грузоместе.
    items — [(путь к PDF, штук в грузоместе)]. Порядок страниц обратный:
    в файле сначала последний город, информационный лист — последней страницей. Возвращает число страниц."""
    pages = []
    for p, qty in items:
        for page in PdfReader(p).pages:
            if not pages:
                box = page.mediabox
                row = _cargo_row(page)
                pages.append(info_page(float(box.width), float(box.height), [(short, 0.16)], row and row["u"]))
            page = _stamp_qty(page, qty)
            pages.append(page)
    return _write_reversed(pages, out_path)


def build_barcodes(label_pdf, plan, out_path, short=""):
    """Этикетка товара (первая страница файла) × количество для каждой коробки (plan — barcode_box_plan;
    можно и [(город, шт)]), перед каждой пачкой — информационная этикетка того же размера: товар коротко,
    сколько штук, город и номер коробки, если их в городе несколько.
    Порядок страниц обратный: в файле сначала последний город, его информационная этикетка —
    после его штрихкодов. Возвращает число страниц."""
    page = PdfReader(label_pdf).pages[0]
    w_, h_ = float(page.mediabox.width), float(page.mediabox.height)
    pages = []
    for row in plan:
        city, q = row[0], row[1]
        if len(row) > 3 and row[3] > 1:
            city = f"{city} · кор. {row[2]}/{row[3]}"
        pages.append(info_page(w_, h_, [(short, 0.26), (f"{q} шт", 0.26), (city, 0.17)] if short
                               else [(f"{q} шт", 0.30), (city, 0.20)]))
        pages += [page] * q
    return _write_reversed(pages, out_path)


def reprint_index(batch, bdir):
    """Привязка только по действующему номеру, без предположений о порядке коробок."""
    import json
    from collections import Counter

    products = {str(p["sku"]): p for p in batch.get("products") or []}
    rows, owners, paths = {}, {}, {}
    counts = Counter()
    for ship in batch["shipments"]:
        if ship.get("cancelled") or _failed(ship):
            continue
        for box in ship.get("boxes") or []:
            cid = str((ship.get("cargo_ids") or {}).get(str(box["key"])) or "")
            if not cid.isdigit() or int(cid) <= 0:
                continue
            sku, qty = str(box["sku"]), int(box["qty"])
            gid = f"{sku}x{qty}"
            p = products.get(sku, {})
            counts[cid] += 1
            rows[cid] = dict(id=cid, sku=sku, qty=qty, city=ship.get("name", ""),
                             name=p.get("short") or p.get("name") or sku, full=p.get("name", ""),
                             offer=p.get("offer_id", ""), order=str(ship.get("order_number") or ship["order_id"]),
                             orderId=str(ship["order_id"]), group=gid)
            rel = (ship.get("labels") or {}).get(gid)
            owners[cid] = os.path.join(bdir, rel) if rel else None


    pages, hashes, sources = {}, {}, []
    bad = set()
    files = batch.get("files") or {}
    # В старых партиях иногда остались только объединённые PDF.
    groups = {g["id"]: os.path.join(bdir, g["file"]) for g in files.get("groups") or [] if g.get("file")}
    common = os.path.join(bdir, files["all"]) if files.get("all") else None
    for cid, path in owners.items():
        if not path or not os.path.isfile(path):
            group = groups.get(rows[cid]["group"])
            owners[cid] = group if group and os.path.isfile(group) else common

    def read(path):
        try:
            return list(PdfReader(path).pages)
        except Exception:
            return []

    for path in set(filter(None, owners.values())):
        order = []
        for page in read(path):
            try:
                raw = page.extract_text() or ""
            except Exception:
                raw = ""
            hits = rows.keys() & set(re.findall(r"\d+", raw) + re.findall(r"\d+", re.sub(r"\s+", "", raw)))
            cid = next(iter(hits)) if len(hits) == 1 else None
            # Не принимать совпадение с номером заявки за ID заменённого места.
            field = re.search(r"(?:ID\s+ГРУЗОВОГО\s+МЕСТА|CARGO)\s*[:№]?\s*([0-9 ]+)", raw, re.I)
            if field and field[1].replace(" ", "") != cid:
                cid = None
            order.append(cid)
            if not cid or owners[cid] != path or counts[cid] != 1 or cid in pages:
                bad.update(hits)
                continue
            pages[cid] = page
            hashes[cid] = page_hash(page)
        paths[path] = order
    for cid in bad:
        pages.pop(cid, None)
    for cid, row in rows.items():
        row["ready"] = cid in pages

    def source(name, ids):
        if ids and set(ids) <= pages.keys() and len(set(ids)) == len(ids):
            sources.append(dict(name=name, ids=ids))

    for sku in dict.fromkeys(r["sku"] for r in rows.values()):
        plan, _ = cargo_plan(batch, bdir, sku)
        ids = [cid for path, _ in plan for cid in paths.get(path) or []]
        if ids and all(paths.get(path) for path, _ in plan):
            p = products.get(sku, {})
            source("По товарам · Грузоместа — " + (p.get("short") or p.get("name") or sku), ids[::-1])

    # У готовых файлов читаем фактический порядок, включая старые версии программы.
    by_hash = {hashes[c]: c for c in pages}
    for gid, path in [*groups.items(), (None, common)]:
        if path:
            ids = [by_hash.get(page_hash(p)) for p in read(path)]
            if not gid or all(c and rows[c]["group"] == gid for c in ids):
                source(os.path.basename(path), ids)
    revision = hashlib.sha256(json.dumps([rows, sorted(hashes.items()), sources]).encode()).hexdigest()
    return dict(rows=list(rows.values()), sources=sources, revision=revision), pages


def reprint_pdf(index, pages, revision, ids):
    """Печатаем в порядке выбора, без титульных страниц и повторного чтения файлов."""
    import io
    if (revision != index["revision"] or not isinstance(ids, list) or not ids
            or any(not isinstance(c, str) or c not in pages for c in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Этикетки изменились или не подтверждены. Откройте партию заново.")
    qty = {r["id"]: r["qty"] for r in index["rows"]}
    writer = PdfWriter()
    for cid in ids:
        writer.add_page(_stamp_qty(pages[cid], qty[cid])).rotate(180)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
