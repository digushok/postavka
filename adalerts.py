"""Плашка «Резкий рост расхода на рекламу»: уведомления считает «Статистика Ozon» (ozon_data) и кладёт в свою
папку данных alerts.json. Здесь файл только читается (папка ozon_data подключена к контейнеру); страница
получает его через GET /api/ad_alerts и показывает static/adalerts.js. Нет файла — нет плашки."""
import json
import os
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))


def load(path):
    """path — alerts.json «Статистики» → {"alerts": [...] за сегодня и вчера, "ui_url": адрес «Статистики»}."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {"alerts": [], "ui_url": None}
    since = (datetime.now(MSK).date() - timedelta(days=1)).isoformat()
    alerts = [a for a in (d.get("alerts") or []) if isinstance(a, dict) and str(a.get("date") or "") >= since]
    return {"alerts": alerts, "ui_url": d.get("ui_url")}


def path_near(db_path):
    """alerts.json лежит рядом с базой ozon.db."""
    return os.path.join(os.path.dirname(db_path or ""), "alerts.json")
