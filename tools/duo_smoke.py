"""Проверка Duo на демо-магазине. Запуск из корня проекта: python tools/duo_smoke.py (Playwright и Chrome)."""
import os
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
SIZES = [(382, 580), (678, 340), (669, 825), (951, 543),
         (466, 678), (669, 951), (951, 669), (890, 626), (320, 540), (382, 580)]


def check(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    page.set_default_timeout(5000)
    # Дополнительная проверка при боковом расположении системных кнопок.
    page.add_style_tag(content="""
        @media (width:466px) { html.m { --right:84px; } }
        @media (width:951px) and (height:669px) { html.m { --right:72px; } }
    """)
    page.locator("#prodTable .m-row-btn").first.click()
    qty = page.locator(".p-qty").first
    qty.fill("301")
    qty.blur()
    page.locator("#dist .cls").first.click()
    page.locator("#dist .cluster-actions").first.wait_for()
    for width, height in SIZES:
        page.set_viewport_size(dict(width=width, height=height))
        page.wait_for_function("w => innerWidth === w", arg=width)
        assert qty.input_value() == "301"
        assert page.locator("#prodTable .p-short").first.is_visible()
        assert page.locator("#dist .cluster-actions").first.is_visible()
        assert page.locator(".top-in").evaluate(
            "e => e.querySelector('.shop').getBoundingClientRect().bottom <= e.getBoundingClientRect().bottom + 1")
        assert page.locator("#createBtn").evaluate(
            "e => e.getBoundingClientRect().right <= document.querySelector('main').getBoundingClientRect().right && e.getBoundingClientRect().bottom <= innerHeight")
        page.wait_for_function("""() => {
            const t = document.querySelector('#dist');
            const headers = [...t.tHead.rows[0].cells].filter(c => c.offsetWidth);
            return t.querySelector('.m-act td').colSpan === headers.length;
        }""")
        assert page.locator("#dist").evaluate("""t => {
            const head = [...t.tHead.rows[0].cells];
            const widths = head.slice(2, -3).map(c => c.offsetWidth);
            const rows = [t.querySelector('tr[data-k]'), t.querySelector('.f-dist')];
            return Math.min(...widths) >= 32 && Math.max(...widths) - Math.min(...widths) <= 1 &&
              rows.every(row => head.every((c, i) => c.offsetWidth === row.cells[i].offsetWidth)) &&
              Math.abs(t.tHead.rows[0].getBoundingClientRect().width -
                head.reduce((sum, c) => sum + c.getBoundingClientRect().width, 0)) < 1;
        }"""), width
        assert page.locator(".modes input:checked + span").evaluate("""el => {
            const dot = getComputedStyle(el, '::before');
            return dot.width === dot.height && dot.width === '16px' &&
              dot.boxSizing === 'border-box' && getComputedStyle(el).boxShadow === 'none';
        }""")
        assert page.locator(".step").evaluate_all(
            "els => els.length === 4 && els.every(e => e.offsetWidth === e.offsetHeight && e.offsetWidth === 24)")
        print("Поворот", width, height)
    page.evaluate("""() => { confirmBox('<h3>Проверка</h3>' + '<p>Строка</p>'.repeat(80) + '<input>'); }""")
    for width, height in SIZES:
        page.set_viewport_size(dict(width=width, height=height))
        page.wait_for_function("""h => {
            const box = document.querySelector('.modal-box');
            const r = box.getBoundingClientRect();
            return r.top >= -1 && r.bottom <= h + 1 && box.scrollHeight > box.clientHeight;
        }""", arg=height)
        page.locator("#modalYes").scroll_into_view_if_needed()
        assert page.locator("#modalYes").evaluate("e => e.getBoundingClientRect().bottom <= innerHeight + 1")
    page.locator("#modalNo").click()
    for tab in ("new", "batches", "plan", "prices", "settings"):
        page.locator(f'[data-tab="{tab}"]').click()
        page.locator("#tab-" + tab).wait_for()
        if tab == "prices":
            page.locator("#prEnd").wait_for()
        if tab == "settings":
            page.evaluate("document.querySelectorAll('.m-fold').forEach(e => e.classList.add('m-open'))")
        for width, height in SIZES:
            page.set_viewport_size(dict(width=width, height=height))
            page.wait_for_function("w => innerWidth === w && document.documentElement.scrollWidth <= w", arg=width)
            if tab == "prices":
                assert page.locator("#prEnd").evaluate("e => e.clientWidth >= 190")
            if tab == "new":
                assert page.locator("#createBtn").evaluate("e => e.offsetHeight >= 40")
                if width >= 600:
                    assert page.locator("#dist th").first.evaluate("e => e.offsetHeight <= 48")
        if tab == "prices":
            page.locator("#prApply").click()
            page.locator(".pr-apl").first.wait_for()
            for w, h in SIZES:
                page.set_viewport_size(dict(width=w, height=h))
                assert page.locator(".pr-apl").first.evaluate("""el => {
                    const box = el.querySelector('input');
                    return box.offsetWidth === box.offsetHeight && el.offsetHeight < 70;
                }"""), w
            page.locator("#modalNo").click()
        print("Вкладка", tab)
    assert not errors, errors


def main():
    with tempfile.TemporaryDirectory() as data, sync_playwright() as pw:
        os.environ["OZON_SUPPLIES_DATA"] = data
        import app
        app.api_profile_new({"name": "Демо-магазин с длинным названием для проверки", "demo": True})
        with app.ThreadingHTTPServer(("127.0.0.1", 0), app.H) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                browser = pw.chromium.launch(channel="chrome")
                page = browser.new_page(is_mobile=True, has_touch=True, viewport=dict(width=382, height=580))
                check(page, f"http://127.0.0.1:{server.server_port}/")
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
