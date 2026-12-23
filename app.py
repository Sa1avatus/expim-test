"""Прототип управленческой аналитики: SQLite + FIFO-движок + HTTP API + статический UI.

Запуск:  python app.py            (http://127.0.0.1:8000)
Тесты:   python -m unittest discover -s tests -v
Только стандартная библиотека Python 3.9+.
Деньги хранятся в копейках (INTEGER), чтобы не копить ошибки округления.
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict, deque
from datetime import date as _date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).parent
DB_PATH = os.environ.get("EXPIM_DB", str(ROOT / "expim.db"))
CHANNELS = ("ozon", "wb")

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS product_listings (          -- разные ID одного товара на площадках
    product_id INTEGER NOT NULL REFERENCES products(id),
    channel TEXT NOT NULL CHECK (channel IN ('ozon','wb')),
    external_id TEXT NOT NULL,
    PRIMARY KEY (channel, external_id));
CREATE TABLE IF NOT EXISTS purchases (                 -- партии = FIFO-слои
    id INTEGER PRIMARY KEY, date TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_cost INTEGER NOT NULL CHECK (unit_cost >= 0));
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY, date TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('ozon','wb')),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price INTEGER NOT NULL CHECK (unit_price >= 0));
CREATE TABLE IF NOT EXISTS sale_expenses (             -- расходы, отнесённые к продаже
    sale_id INTEGER PRIMARY KEY REFERENCES sales(id) ON DELETE CASCADE,
    commission INTEGER NOT NULL DEFAULT 0,
    logistics INTEGER NOT NULL DEFAULT 0,
    ads INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_purchases ON purchases(product_id, date, id);
CREATE INDEX IF NOT EXISTS ix_sales ON sales(product_id, date, id);
"""


class ValidationError(ValueError):
    pass


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def kop(rub) -> int:
    """Рубли -> копейки (целое)."""
    return int(round(float(rub) * 100))


def seed(conn: sqlite3.Connection, path: Path | None = None) -> None:
    """Очищает данные и загружает тестовый набор (имитация ответов API)."""
    data = json.loads((path or ROOT / "data" / "seed.json").read_text(encoding="utf-8"))
    for t in ("sale_expenses", "sales", "purchases", "product_listings", "products"):
        conn.execute(f"DELETE FROM {t}")
    ids = {}
    for p in data["products"]:
        ids[p["name"]] = conn.execute("INSERT INTO products(name) VALUES (?)", (p["name"],)).lastrowid
        for ch, ext in p.get("listings", {}).items():
            conn.execute("INSERT INTO product_listings VALUES (?,?,?)", (ids[p["name"]], ch, ext))
    for r in data["purchases"]:
        conn.execute("INSERT INTO purchases(date,product_id,qty,unit_cost) VALUES (?,?,?,?)",
                     (r["date"], ids[r["product"]], r["qty"], kop(r["unit_cost"])))
    for r in data["sales"]:
        sid = conn.execute("INSERT INTO sales(date,channel,product_id,qty,unit_price) VALUES (?,?,?,?,?)",
                           (r["date"], r["channel"], ids[r["product"]], r["qty"], kop(r["unit_price"]))).lastrowid
        e = r.get("expenses", {})
        conn.execute("INSERT INTO sale_expenses VALUES (?,?,?,?)",
                     (sid, kop(e.get("commission", 0)), kop(e.get("logistics", 0)), kop(e.get("ads", 0))))
    conn.commit()


# ---------------------------------------------------------------- FIFO-движок
def build_report(conn: sqlite3.Connection, date_from: str | None = None, date_to: str | None = None) -> dict:
    """Считает отчёт за период. FIFO идёт по всей истории до date_to, период только фильтрует продажи.

    События упорядочены по (дата, приход раньше расхода, id): товар, пришедший в день продажи, доступен.
    Если на момент продажи остатка не хватает — непокрытое количество получает себестоимость 0 и
    попадает в warnings (отчёт при этом остаётся честным: прибыль помечена как завышенная).
    """
    date_to = date_to or "9999-12-31"
    date_from = date_from or "0000-01-01"
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id,name FROM products")}
    events = []
    for r in conn.execute("SELECT * FROM purchases WHERE date <= ?", (date_to,)):
        events.append((r["date"], 0, r["id"], "p", dict(r)))
    exp = {r["sale_id"]: dict(r) for r in conn.execute("SELECT * FROM sale_expenses")}
    for r in conn.execute("SELECT * FROM sales WHERE date <= ?", (date_to,)):
        events.append((r["date"], 1, r["id"], "s", dict(r)))
    events.sort(key=lambda e: e[:3])

    layers: dict[int, deque] = defaultdict(deque)       # product_id -> [остаток, цена, purchase]
    sales_out, warnings = [], []
    for _, _, _, kind, r in events:
        if kind == "p":
            layers[r["product_id"]].append({"left": r["qty"], "unit_cost": r["unit_cost"],
                                            "purchase_id": r["id"], "date": r["date"]})
            continue
        need, cogs, allocs = r["qty"], 0, []
        q = layers[r["product_id"]]
        while need > 0 and q:
            layer = q[0]
            take = min(need, layer["left"])
            allocs.append({"purchase_id": layer["purchase_id"], "date": layer["date"], "qty": take,
                           "unit_cost": layer["unit_cost"], "amount": take * layer["unit_cost"]})
            cogs += take * layer["unit_cost"]
            layer["left"] -= take
            need -= take
            if layer["left"] == 0:
                q.popleft()
        if need:
            warnings.append(f"Продажа #{r['id']} ({names[r['product_id']]}, {r['date']}): "
                            f"не хватает {need} шт. на складе, себестоимость этих штук принята за 0")
        e = exp.get(r["id"], {})
        ex = {k: e.get(k, 0) for k in ("commission", "logistics", "ads")}
        revenue = r["qty"] * r["unit_price"]
        total_ex = sum(ex.values())
        sales_out.append({
            "id": r["id"], "date": r["date"], "channel": r["channel"], "product_id": r["product_id"],
            "product": names[r["product_id"]], "qty": r["qty"], "unit_price": r["unit_price"],
            "revenue": revenue, "cogs": cogs, "expenses": ex, "expenses_total": total_ex,
            "profit": revenue - cogs - total_ex, "allocations": allocs, "shortage": need})

    in_period = [s for s in sales_out if date_from <= s["date"] <= date_to]

    def agg(rows):
        a = {"units": 0, "revenue": 0, "cogs": 0, "commission": 0, "logistics": 0, "ads": 0}
        for s in rows:
            a["units"] += s["qty"]; a["revenue"] += s["revenue"]; a["cogs"] += s["cogs"]
            for k in ("commission", "logistics", "ads"):
                a[k] += s["expenses"][k]
        a["expenses"] = a["commission"] + a["logistics"] + a["ads"]
        a["profit"] = a["revenue"] - a["cogs"] - a["expenses"]
        a["margin"] = round(a["profit"] / a["revenue"] * 100, 1) if a["revenue"] else None
        return a

    def group(key):
        buckets = defaultdict(list)
        for s in in_period:
            buckets[s[key]].append(s)
        return [{"key": k, **agg(v)} for k, v in sorted(buckets.items())]

    stock = []
    for pid, q in layers.items():
        live = [l for l in q if l["left"] > 0]
        qty = sum(l["left"] for l in live)
        value = sum(l["left"] * l["unit_cost"] for l in live)
        stock.append({"product_id": pid, "product": names[pid], "qty": qty, "value": value,
                      "avg_cost": round(value / qty) if qty else 0, "layers": live})
    for pid, n in names.items():                       # товары без движений тоже показываем
        if pid not in layers:
            stock.append({"product_id": pid, "product": n, "qty": 0, "value": 0, "avg_cost": 0, "layers": []})
    stock.sort(key=lambda s: s["product"])

    purchases = [dict(r, product=names[r["product_id"]], amount=r["qty"] * r["unit_cost"])
                 for r in conn.execute("SELECT * FROM purchases WHERE date BETWEEN ? AND ? ORDER BY date,id",
                                       (date_from, date_to))]
    by_pc = defaultdict(list)
    for s in in_period:
        by_pc[(s["product"], s["channel"])].append(s)
    return {
        "period": {"from": None if date_from == "0000-01-01" else date_from,
                   "to": None if date_to == "9999-12-31" else date_to},
        "totals": agg(in_period),
        "stock_value": sum(s["value"] for s in stock),
        "by_product": group("product"), "by_channel": group("channel"),
        "by_product_channel": [{"product": p, "channel": c, **agg(v)} for (p, c), v in sorted(by_pc.items())],
        "sales": sorted(in_period, key=lambda s: (s["date"], s["id"])),
        "purchases": purchases, "stock": stock, "warnings": warnings,
    }


# ---------------------------------------------------------------- ввод данных
def _check_date(v) -> str:
    try:
        return _date.fromisoformat(str(v)).isoformat()
    except ValueError:
        raise ValidationError("Дата должна быть в формате ГГГГ-ММ-ДД")


def _pos_int(v, name) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValidationError(f"{name}: нужно целое число")
    if n <= 0:
        raise ValidationError(f"{name}: должно быть больше нуля")
    return n


def _money(v, name) -> int:
    try:
        k = kop(v if v not in (None, "") else 0)
    except (TypeError, ValueError):
        raise ValidationError(f"{name}: нужно число")
    if k < 0:
        raise ValidationError(f"{name}: не может быть отрицательной")
    return k


def _product_id(conn, name) -> int:
    name = (name or "").strip()
    if not name:
        raise ValidationError("Укажите товар")
    row = conn.execute("SELECT id FROM products WHERE name=?", (name,)).fetchone()
    return row["id"] if row else conn.execute("INSERT INTO products(name) VALUES (?)", (name,)).lastrowid


def add_purchase(conn, d: dict) -> int:
    row = (_check_date(d.get("date")), _product_id(conn, d.get("product")),
           _pos_int(d.get("qty"), "Количество"), _money(d.get("unit_cost"), "Цена закупки"))
    cur = conn.execute("INSERT INTO purchases(date,product_id,qty,unit_cost) VALUES (?,?,?,?)", row)
    conn.commit()
    return cur.lastrowid


def add_sale(conn, d: dict) -> int:
    channel = d.get("channel")
    if channel not in CHANNELS:
        raise ValidationError("Площадка: ozon или wb")
    pid = _product_id(conn, d.get("product"))
    cur = conn.execute("INSERT INTO sales(date,channel,product_id,qty,unit_price) VALUES (?,?,?,?,?)",
                       (_check_date(d.get("date")), channel, pid, _pos_int(d.get("qty"), "Количество"),
                        _money(d.get("unit_price"), "Цена")))
    conn.execute("INSERT INTO sale_expenses VALUES (?,?,?,?)",
                 (cur.lastrowid, _money(d.get("commission"), "Комиссия"),
                  _money(d.get("logistics"), "Логистика"), _money(d.get("ads"), "Реклама")))
    conn.commit()
    return cur.lastrowid


def delete_row(conn, table: str, row_id: int) -> None:
    if table not in ("purchases", "sales"):
        raise ValidationError("Неизвестная таблица")
    conn.execute(f"DELETE FROM {table} WHERE id=?", (row_id,))
    conn.commit()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/report":
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            with connect() as c:
                try:
                    return self._json(build_report(c, qs.get("from") or None, qs.get("to") or None))
                except ValidationError as e:
                    return self._json({"error": str(e)}, 400)
        if u.path == "/api/products":
            with connect() as c:
                return self._json([r["name"] for r in c.execute("SELECT name FROM products ORDER BY name")])
        f = ROOT / "static" / ("index.html" if u.path in ("/", "") else u.path.lstrip("/"))
        if f.is_file() and ROOT / "static" in f.resolve().parents:
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if f.suffix == ".html" else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            with connect() as c:
                if self.path == "/api/purchases":
                    return self._json({"id": add_purchase(c, self._body())}, 201)
                if self.path == "/api/sales":
                    return self._json({"id": add_sale(c, self._body())}, 201)
                if self.path == "/api/reset":
                    seed(c)
                    return self._json({"ok": True})
        except ValidationError as e:
            return self._json({"error": str(e)}, 400)
        self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        parts = urlparse(self.path).path.strip("/").split("/")     # api/sales/3
        try:
            if len(parts) == 3 and parts[0] == "api":
                with connect() as c:
                    delete_row(c, parts[1], int(parts[2]))
                return self._json({"ok": True})
        except (ValidationError, ValueError) as e:
            return self._json({"error": str(e)}, 400)
        self._json({"error": "not found"}, 404)

    def log_message(self, *a):
        pass


def main():
    with connect() as c:
        if not c.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            seed(c)
    port = int(os.environ.get("PORT", 8000))
    print(f"Open http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
