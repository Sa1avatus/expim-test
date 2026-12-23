import os
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app  # noqa: E402


def fresh():
    c = app.connect(":memory:")
    app.seed(c)
    return c


class FifoTests(unittest.TestCase):
    def test_reference_numbers(self):
        """Эталон из ТЗ: выручка 6900, себестоимость 4000, расходы 1290, прибыль 1610."""
        r = app.build_report(fresh())
        t = r["totals"]
        self.assertEqual(t["revenue"], 690000)
        self.assertEqual(t["cogs"], 400000)
        self.assertEqual(t["expenses"], 129000)
        self.assertEqual(t["profit"], 161000)
        self.assertEqual(t["margin"], 23.3)
        self.assertEqual(r["stock_value"], 280000)          # А: 1*1000, Б: 3*600
        self.assertEqual(r["warnings"], [])

    def test_fifo_layers_per_sale(self):
        sales = {s["id"]: s for s in app.build_report(fresh())["sales"]}
        ozon_a = sales[1]            # 2 шт: 1 по 800 + 1 по 1000
        self.assertEqual([(a["qty"], a["unit_cost"]) for a in ozon_a["allocations"]], [(1, 80000), (1, 100000)])
        self.assertEqual(ozon_a["cogs"], 180000)
        self.assertEqual(sales[2]["cogs"], 100000)           # WB, следующая по очереди партия по 1000

    def test_period_filter_keeps_fifo_history(self):
        """Период фильтрует продажи, но FIFO считается по всей истории: за 06.12 себестоимость WB = 1000, не 800."""
        r = app.build_report(fresh(), "2026-12-06", "2026-12-06")
        self.assertEqual(r["totals"]["cogs"], 100000)
        self.assertEqual(len(r["sales"]), 1)

    def test_new_purchase_and_sale_recalculate(self):
        c = fresh()
        app.add_purchase(c, {"date": "2026-12-08", "product": "Товар А", "qty": 2, "unit_cost": 1200})
        app.add_sale(c, {"date": "2026-12-09", "channel": "wb", "product": "Товар А", "qty": 2,
                         "unit_price": 1600, "commission": 100})
        r = app.build_report(c)
        new = r["sales"][-1]
        self.assertEqual(new["cogs"], 100000 + 120000)       # остаток 1000 + новая партия 1200
        self.assertEqual(r["stock"][0]["qty"], 1)            # было 1 + 2 купили - 2 продали
        self.assertEqual(r["stock"][0]["value"], 120000)

    def test_oversell_is_flagged(self):
        c = fresh()
        app.add_sale(c, {"date": "2026-12-10", "channel": "ozon", "product": "Товар Б", "qty": 10, "unit_price": 1000})
        r = app.build_report(c)
        self.assertEqual(len(r["warnings"]), 1)
        self.assertEqual(r["stock"][1]["qty"], 0)

    def test_validation(self):
        c = fresh()
        with self.assertRaises(app.ValidationError):
            app.add_purchase(c, {"date": "2026-12-08", "product": "Товар А", "qty": 0, "unit_cost": 10})
        with self.assertRaises(app.ValidationError):
            app.add_sale(c, {"date": "bad", "channel": "ozon", "product": "Товар А", "qty": 1, "unit_price": 10})


class SqlReportTests(unittest.TestCase):
    def test_sql_matches_python_engine(self):
        c = fresh()
        sql = (ROOT / "sql" / "report.sql").read_text(encoding="utf-8")
        rows = c.execute(sql, {"date_from": "2026-12-01", "date_to": "2026-12-31"}).fetchall()
        by = {(r["channel"], r["product"]): r for r in rows}
        py = {(x["channel"], x["product"]): x for x in app.build_report(c)["by_product_channel"]}
        self.assertEqual(set(by), set(py))
        for k, r in by.items():
            for f in ("revenue", "cogs", "expenses", "profit"):
                self.assertEqual(r[f], py[k][f], (k, f))


if __name__ == "__main__":
    unittest.main()
