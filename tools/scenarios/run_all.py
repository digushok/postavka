"""Сценарные проверки на демо-Озоне (mock_ozon.py): каждая — отдельный процесс со своей временной папкой данных.

    python tools/scenarios/run_all.py              # все
    python tools/scenarios/run_all.py merge_clusters custom_boxes

Каждый сценарий печатает шаги «✓ / ✗ ОШИБКА» и последней строкой «ИТОГ: ошибок нет» или «ИТОГ: ошибок: N».
Занимают от 10 секунд до пары минут (демо-Озон имитирует ожидания и лимиты настоящего).
"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ALL = ["cargo_by_sku", "barcodes_live", "add_supply", "merge_clusters", "custom_boxes", "supply_items",
       "restart", "retry_after_404", "sync_cargoes", "supply_limit", "edit_supply", "fill_slots", "retry_all", "redirect_live",
       "swap_product"]


def main(names):
    bad = []
    for name in names or ALL:
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix=f"postavka-{name}-") as d:
            env = dict(os.environ, MOCK_REFUSE="", MOCK_DROP_SKU="", MOCK_NO_CONTENT_UPDATE="")
            r = subprocess.run([sys.executable, os.path.join(HERE, name + ".py"), d], env=env,
                               capture_output=True, text=True, timeout=1200)
        out = (r.stdout + r.stderr).strip().splitlines()
        last = next((l for l in reversed(out) if "ИТОГ" in l), out[-1] if out else "нет вывода")
        ok = r.returncode == 0 and "ошибок нет" in last
        print(f"{'OK ' if ok else 'ERR'} {name:16} {time.time() - t0:5.0f} с  {last}")
        if not ok:
            bad.append(name)
            print("\n".join("      " + l for l in out[-25:]))
    print("\nВсе сценарии прошли" if not bad else f"\nНе прошли: {', '.join(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
