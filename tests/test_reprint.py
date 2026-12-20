import io
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

import labels as L


class TestReprint(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ship = dict(order_id=1, name="Уфа", items={"12": 6},
                         boxes=[dict(key=i, sku="12", qty=3) for i in (1, 2)],
                         cargo_ids={"1": 100001, "2": 100002}, labels={"12x3": "raw.pdf"})
        self.batch = dict(shipments=[self.ship], groups=[dict(id="12x3", sku="12")],
                          files=dict(all="all.pdf"))
        self.pdf("raw.pdf", "100002", "100001")
        self.pdf("all.pdf", "100001", "100002")

    def pdf(self, name, *ids):
        c = Canvas(str(self.root / name), pagesize=(340, 213))
        for cid in ids:
            c.drawString(10, 140, "CARGO " + cid)
            c.showPage()
        c.save()

    def index(self):
        return L.reprint_index(self.batch, str(self.root))

    def test_order_and_stamp(self):
        index, pages = self.index()
        self.assertEqual(index["sources"][0]["ids"], ["100001", "100002"])
        data = L.reprint_pdf(index, pages, index["revision"], ["100002", "100001"])
        result = PdfReader(io.BytesIO(data)).pages
        self.assertEqual(len(result), 2)
        for page, cid in zip(result, ["100002", "100001"]):
            self.assertIn(cid, page.extract_text())
            self.assertIn("3 шт", page.extract_text())
            self.assertEqual(page.rotation, 180)

    def test_replaced_or_cancelled(self):
        old, _ = self.index()
        self.ship["cargo_ids"]["1"] = 100003
        current, pages = self.index()
        self.assertEqual(set(pages), {"100002"})
        for revision, ids in [(old["revision"], ["100002"]), (current["revision"], ["100003"]),
                              (current["revision"], ["100002"] * 2)]:
            with self.assertRaises(ValueError):
                L.reprint_pdf(current, pages, revision, ids)
        self.ship["cancelled"] = True
        self.assertFalse(self.index()[1])

    def test_legacy_merged_only(self):
        self.ship.pop("labels")
        index, pages = self.index()
        self.assertEqual(index["sources"], [dict(name="all.pdf", ids=["100001", "100002"])])
        self.assertEqual(len(pages), 2)

    def test_ambiguous_duplicate_or_unreadable(self):
        for ids in [("100001 100002",), ("100001", "100001"), ("?", "11000012"), ("999999 Order 100001",)]:
            self.pdf("raw.pdf", *ids)
            self.assertFalse(self.index()[1])
