"""Плашка о росте расхода на рекламу: alerts.json «Статистики Ozon» читается, старые дни отбрасываются."""
import json
import os
import tempfile
from datetime import datetime, timedelta

import adalerts


def test_load_filters_old_and_missing():
    d = tempfile.mkdtemp()
    p = adalerts.path_near(os.path.join(d, "ozon.db"))
    assert adalerts.load(p) == {"alerts": [], "ui_url": None}
    today = datetime.now(adalerts.MSK).date()
    old = (today - timedelta(days=3)).isoformat()
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"ui_url": "https://x:10000", "alerts": [
            {"id": "a", "date": today.isoformat(), "text": "Реклама birshop: 231 тыс. ₽"},
            {"id": "b", "date": old, "text": "старое"}]}, f)
    r = adalerts.load(p)
    assert r["ui_url"] == "https://x:10000"
    assert [a["id"] for a in r["alerts"]] == ["a"]
