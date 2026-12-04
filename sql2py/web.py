"""Local web workbench for the compiler.

    python -m sql2py.web                         # loads every CSV in ./data into database 'main'
    python -m sql2py.web --csv my.csv --port 8080
    python -m sql2py.web --db-dir my_databases   # keep databases on disk between runs

Standard library only. The server listens on 127.0.0.1.
"""
import argparse
import glob
import json
import os
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ast_nodes import to_tree
from .catalog import Catalog
from .compiler import Result, compile_sql
from .errors import CompileError, SemanticErrors
from .lexer import tokenize
from .parser import Parser
from .statements import compile_statement
from .table import table_from_csv, table_from_text

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "static", "index.html")
ORDER = ["tokens", "ast", "semantic", "optimize", "tac", "python", "result"]
MAX_BODY = 8 * 1024 * 1024
MAX_RESULT_ROWS = 500
PREVIEW_ROWS = 100

STATE = {"catalog": None, "db_dir": None, "boot": None}
LOCK = threading.RLock()

EXAMPLES = [
    {"group": "Select and filter", "items": [
        ("Group, filter and sort", "SELECT dept, COUNT(*) AS headcount, AVG(salary) AS avg_salary\nFROM employees\nWHERE active = TRUE\nGROUP BY dept\nHAVING COUNT(*) >= 2\nORDER BY avg_salary DESC"),
        ("Operators and LIMIT", "SELECT name, city, salary\nFROM employees\nWHERE salary > 55000 AND city IN ('Mumbai', 'Pune')\nORDER BY salary DESC\nLIMIT 5"),
        ("BETWEEN, NULL, LIKE", "SELECT name, salary * 12 AS yearly\nFROM employees\nWHERE age BETWEEN 25 AND 40 AND bonus IS NOT NULL AND name LIKE '%a%'\nORDER BY yearly DESC"),
        ("DISTINCT, OFFSET", "SELECT DISTINCT city\nFROM employees\nORDER BY city\nLIMIT 3 OFFSET 1"),
        ("Optimizer demo", "SELECT name\nFROM employees\nWHERE NOT (age < 30) AND 1 = 1 AND dept IN ('HR')"),
    ]},
    {"group": "Joins", "items": [
        ("INNER JOIN", "SELECT e.name, d.head, d.floor\nFROM employees e\nJOIN departments d ON e.dept = d.dept_name\nORDER BY e.id"),
        ("LEFT JOIN + GROUP BY", "SELECT d.dept_name, COUNT(e.id) AS people, SUM(e.salary) AS payroll\nFROM departments d\nLEFT JOIN employees e ON e.dept = d.dept_name\nGROUP BY d.dept_name\nORDER BY d.dept_name"),
        ("RIGHT / FULL JOIN", "SELECT c.customer, o.order_id\nFROM orders o\nFULL JOIN customers c ON o.customer = c.customer\nORDER BY c.customer, o.order_id"),
        ("Three tables", "SELECT o.order_id, c.city, o.qty * o.price AS total\nFROM orders o\nJOIN customers c ON o.customer = c.customer\nWHERE c.tier = 'gold'\nORDER BY total DESC"),
        ("Self join", "SELECT a.name AS person, b.name AS colleague\nFROM employees a\nJOIN employees b ON a.dept = b.dept AND a.id < b.id\nORDER BY a.id, b.id"),
        ("CROSS JOIN", "SELECT d.dept_name, c.tier\nFROM departments d\nCROSS JOIN (SELECT DISTINCT tier FROM customers) c\nWHERE d.floor = 1"),
    ]},
    {"group": "Subqueries and CTEs", "items": [
        ("Scalar subquery", "SELECT name, salary\nFROM employees\nWHERE salary > (SELECT AVG(salary) FROM employees)\nORDER BY salary DESC"),
        ("IN / EXISTS", "SELECT dept_name, head\nFROM departments\nWHERE dept_name IN (SELECT dept FROM employees WHERE age > 40)\n  AND EXISTS (SELECT 1 FROM orders WHERE qty > 2)"),
        ("Derived table", "SELECT x.dept, x.n\nFROM (SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept) AS x\nWHERE x.n >= 3"),
        ("WITH (CTE)", "WITH by_dept AS (\n  SELECT dept, AVG(salary) AS avg_sal FROM employees GROUP BY dept\n)\nSELECT dept, ROUND(avg_sal, 0) AS avg_sal\nFROM by_dept\nWHERE avg_sal > (SELECT AVG(salary) FROM employees)\nORDER BY avg_sal DESC"),
    ]},
    {"group": "Set operations", "items": [
        ("UNION", "SELECT city FROM employees\nUNION\nSELECT city FROM customers\nORDER BY 1"),
        ("INTERSECT / EXCEPT", "SELECT dept FROM employees\nEXCEPT\nSELECT dept_name FROM departments\nWHERE floor > 3\nORDER BY 1"),
    ]},
    {"group": "Functions, CASE, CAST", "items": [
        ("Text functions", "SELECT UPPER(name) AS shout, LENGTH(name) AS len,\n       SUBSTR(name, 1, 3) || '...' AS short,\n       REPLACE(city, 'Mumbai', 'Bombay') AS old_city\nFROM employees\nLIMIT 5"),
        ("CASE and COALESCE", "SELECT name,\n       CASE WHEN salary >= 90000 THEN 'high'\n            WHEN salary >= 55000 THEN 'mid'\n            ELSE 'low' END AS band,\n       COALESCE(bonus, 0) AS bonus\nFROM employees\nORDER BY salary DESC"),
        ("Math and CAST", "SELECT name, ROUND(salary / 12, 2) AS monthly,\n       CAST(salary AS INT) AS whole, salary % 7 AS rem\nFROM employees\nWHERE ABS(age - 35) < 6"),
        ("No FROM clause", "SELECT 2 * (3 + 4) AS math, UPPER('compiler') AS word, 'a' || 'b' AS joined"),
    ]},
    {"group": "Databases and tables (scripts)", "items": [
        ("Create a database", "CREATE DATABASE IF NOT EXISTS shop;\nUSE shop;\nCREATE TABLE IF NOT EXISTS products (\n  id INT PRIMARY KEY,\n  name VARCHAR(30) NOT NULL,\n  price DECIMAL(8,2) DEFAULT 0,\n  stock INT\n);\nSHOW DATABASES;\nSHOW TABLES;\nDESCRIBE products;"),
        ("Insert, update, delete", "USE shop;\nDELETE FROM products;\nINSERT INTO products (id, name, price, stock) VALUES\n  (1, 'Pen', 1.5, 100),\n  (2, 'Notebook', 4.25, 40),\n  (3, 'Bag', 30, NULL);\nUPDATE products SET price = price * 1.1, stock = COALESCE(stock, 0) + 5 WHERE id <= 2;\nDELETE FROM products WHERE price > 25;\nSELECT * FROM products ORDER BY id;"),
        ("Alter and view", "USE shop;\nALTER TABLE products ADD COLUMN category TEXT DEFAULT 'misc';\nCREATE OR REPLACE VIEW cheap AS\n  SELECT name, price FROM products WHERE price < 5;\nSELECT * FROM cheap;\nSHOW CREATE TABLE products;"),
        ("Copy a table", "CREATE TABLE IF NOT EXISTS dept_summary AS\nSELECT dept, COUNT(*) AS n, AVG(salary) AS avg_salary\nFROM main.employees\nGROUP BY dept;\nSELECT * FROM dept_summary ORDER BY n DESC;"),
        ("Clean up", "USE main;\nDROP DATABASE IF EXISTS shop;\nDROP TABLE IF EXISTS dept_summary;\nSHOW DATABASES;"),
    ]},
    {"group": "Describe and explain", "items": [
        ("DESCRIBE", "USE main;\nDESCRIBE employees;"),
        ("EXPLAIN a query", "EXPLAIN\nSELECT e.name, d.head\nFROM employees e JOIN departments d ON e.dept = d.dept_name\nWHERE e.salary > (SELECT AVG(salary) FROM employees)\nORDER BY e.name"),
    ]},
    {"group": "Errors to try", "items": [
        ("Lexical error", "SELECT name FROM employees WHERE age > @"),
        ("Syntax error", "SELECT name FROM employees WHERE"),
        ("Unknown column", "SELECT nme FROM employees"),
        ("Type mismatch", "SELECT name FROM employees WHERE age > 'thirty'"),
        ("GROUP BY rule", "SELECT dept, name, COUNT(*) FROM employees GROUP BY dept"),
        ("Ambiguous column", "SELECT customer FROM orders o JOIN customers c ON o.customer = c.customer"),
        ("Constraint violation", "USE main;\nCREATE TABLE IF NOT EXISTS k (id INT PRIMARY KEY);\nINSERT INTO k VALUES (1);\nINSERT INTO k VALUES (1);"),
    ]},
]


def jsonable(v):
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return str(v)
    return v


# ------------------------------------------------------------------- state
def boot_catalog(files, db_dir):
    cat = Catalog.load(db_dir) if db_dir and os.path.isdir(db_dir) else Catalog()
    if cat.find_db("main") is None:
        cat.create_database("main")
    if cat.current is None:
        cat.use("main")
    for f in files:
        t = table_from_csv(f, safe_name(f))
        if cat.get_table(t.name, "main") is None:
            cat.add_table(t, "main")
    return cat


def table_info(t, kind="table"):
    meta = [t.col_meta(c) for c in t.columns]
    return {"name": t.name, "kind": kind, "row_count": len(t.rows),
            "columns": [{"name": c, "type": t.columns[c], "sql_type": m["sql_type"],
                         "nullable": c in t.nullable, "pk": m["pk"]} for c, m in zip(t.columns, meta)],
            "preview": [[jsonable(r[c]) for c in t.columns] for r in t.rows[:PREVIEW_ROWS]]}


def view_info(cat, name):
    try:
        res = compile_sql(f"SELECT * FROM {name} LIMIT {PREVIEW_ROWS}", cat)
        out = res.execute()
        types = dict(res.compiled.outputs)
        return {"name": name, "kind": "view", "row_count": len(out.rows),
                "columns": [{"name": c, "type": types.get(c, "str"), "sql_type": types.get(c, "str").upper(),
                             "nullable": True, "pk": False} for c in out.columns],
                "preview": [[jsonable(r[c]) for c in out.columns] for r in out.rows]}
    except CompileError:
        return {"name": name, "kind": "view", "row_count": 0, "columns": [], "preview": []}


def state_json():
    cat = STATE["catalog"]
    dbs = [{"name": n, "tables": list(d["tables"]), "views": list(d["views"])} for n, d in cat.dbs.items()]
    tables = []
    if cat.current:
        d = cat.dbs[cat.current]
        tables = [table_info(t) for t in d["tables"].values()] + [view_info(cat, v) for v in d["views"]]
    return {"current": cat.current, "databases": dbs, "tables": tables,
            "examples": [{"group": g["group"], "items": [{"label": a, "sql": b} for a, b in g["items"]]} for g in EXAMPLES]}


def persist():
    if STATE["db_dir"]:
        STATE["catalog"].save(STATE["db_dir"])


# --------------------------------------------------------------- pipeline
def errors_of(e):
    errs = e.errors if isinstance(e, SemanticErrors) else [e]
    return [{"phase": x.phase, "message": x.message,
             "line": x.pos[0] if x.pos else None, "col": x.pos[1] if x.pos else None} for x in errs]


def parse_steps(log):
    steps = []
    for line in log:
        rule, _, rest = line.partition(": ")
        before, arrow, after = rest.partition("  ->  ")
        steps.append({"rule": rule, "before": before, "after": after if arrow else ""})
    return steps


def tokens_json(tokens):
    return [{"kind": t.kind, "value": t.value, "line": t.line, "col": t.col} for t in tokens]


def count_nodes(tree):
    return 1 + sum(count_nodes(c["node"]) for c in tree["children"])


def skipped():
    return {k: {"status": "skipped"} for k in ORDER}


def statement_entry(index, stmt, text, toks, catalog, dry):
    """Compile (and maybe run) one statement -> JSON entry + whether the catalog changed."""
    phases = skipped()
    entry = {"index": index, "sql": text, "kind": None, "ok": False, "failed": None, "pending": False,
             "summary": "", "phases": phases}
    phases["tokens"] = {"status": "ok", "data": {"tokens": tokens_json(toks)}}
    tree = to_tree(stmt)
    phases["ast"] = {"status": "ok", "data": {"tree": tree, "nodes": count_nodes(tree)}}
    changed = False
    t0 = time.perf_counter()
    try:
        compiled = compile_statement(stmt, text, catalog)
    except CompileError as e:
        phases["semantic"] = {"status": "error", "errors": errors_of(e)}
        entry["failed"], entry["summary"] = "semantic", errors_of(e)[0]["message"]
        return entry, False
    compile_ms = (time.perf_counter() - t0) * 1000
    entry["kind"] = compiled.kind
    phases["semantic"] = {"status": "ok", "data": {
        "details": [[k, v] for k, v in compiled.details],
        "outputs": [{"name": n, "type": t} for n, t in compiled.outputs] if compiled.outputs else None,
        "normalized": compiled.normalized}}
    if compiled.listing is None and not compiled.opt_log:
        phases["optimize"] = {"status": "na"}
    else:
        phases["optimize"] = {"status": "ok", "data": {
            "steps": parse_steps(compiled.opt_log),
            "clauses": [{"name": a, "before": b, "after": c} for a, b, c in compiled.opt_clauses],
            "cse": compiled.cse, "query": compiled.normalized}}
    if compiled.listing is None:
        phases["tac"] = {"status": "na"}
    else:
        phases["tac"] = {"status": "ok", "data": {"listing": compiled.listing, "instructions": compiled.tac_stats[0],
                                                 "stages": compiled.tac_stats[1]}}
    phases["python"] = {"status": "ok", "data": {"code": compiled.code, "lines": compiled.code.count("\n") + 1}}

    result = Result(text, toks, stmt, compiled, catalog)
    if not compiled.readonly and dry:
        entry["pending"] = True
        phases["result"] = {"status": "pending", "data": {"message": "This statement changes data, so it only runs when you press Run query."}}
        entry["ok"], entry["summary"] = True, "ready to run"
        return entry, False
    try:
        t1 = time.perf_counter()
        out = result.execute()
        run_ms = (time.perf_counter() - t1) * 1000
    except CompileError as e:
        phases["result"] = {"status": "error", "errors": errors_of(e)}
        entry["failed"], entry["summary"] = "result", e.message
        return entry, False
    types = dict(compiled.outputs or [])
    cols = out.columns
    phases["result"] = {"status": "ok", "data": {
        "columns": cols, "types": [types.get(c, "str") for c in cols], "total": len(out.rows),
        "rows": [[jsonable(r[c]) for c in cols] for r in out.rows[:MAX_RESULT_ROWS]],
        "message": out.message, "affected": out.affected, "kind": out.kind,
        "compile_ms": round(compile_ms, 2), "run_ms": round(run_ms, 2)}}
    entry["ok"] = True
    entry["summary"] = out.message if out.message else f"{len(out.rows)} row(s)"
    return entry, not compiled.readonly


def run_pipeline(sql, catalog, dry=False):
    """Run the whole script phase by phase, keeping partial results so the UI can show where it failed."""
    out = {"ok": False, "statements": [], "phases": skipped(), "failed": None, "changed": False,
           "dry_skipped": False, "selected": 0}

    def fail(phase, e, tokens=None):
        out["phases"][phase] = {"status": "error", "errors": errors_of(e)}
        if tokens is not None:
            out["phases"]["tokens"] = {"status": "ok", "data": {"tokens": tokens_json(tokens)}}
        out["failed"] = phase
        return out

    try:
        tokens = tokenize(sql)
    except CompileError as e:
        return fail("tokens", e)
    try:
        parsed = Parser(tokens, sql).parse_script()
    except CompileError as e:
        return fail("ast", e, tokens)
    if dry and len(parsed) > 1:
        out["dry_skipped"], out["count"] = True, len(parsed)
        return out
    changed = False
    for i, (stmt, text, start) in enumerate(parsed):
        toks = [t for t in tokens if start <= t.offset < start + len(text)]
        entry, ch = statement_entry(i, stmt, text, toks, catalog, dry)
        changed = changed or ch
        out["statements"].append(entry)
        if entry["failed"]:
            break
    last = out["statements"][-1]
    out["phases"], out["failed"], out["selected"] = last["phases"], last["failed"], last["index"]
    out["ok"] = all(s["ok"] for s in out["statements"]) and len(out["statements"]) == len(parsed)
    out["changed"] = changed
    return out


def safe_name(filename):
    stem = os.path.splitext(os.path.basename(filename or "data"))[0]
    name = re.sub(r"\W", "_", stem).strip("_") or "data"
    return "t_" + name if name[0].isdigit() else name


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    server_version = "sql2py"

    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("Request is too large (limit 8 MB).")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(INDEX, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/state":
            with LOCK:
                self.send_json(state_json())
        else:
            self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            data = self.read_json()
            with LOCK:
                cat = STATE["catalog"]
                if path == "/api/compile":
                    res = run_pipeline(str(data.get("sql", "")), cat, bool(data.get("dry")))
                    if res["changed"]:
                        persist()
                    self.send_json(res)
                elif path == "/api/upload":
                    if cat.current is None:
                        if cat.find_db("main") is None:
                            cat.create_database("main")
                        cat.use("main")
                    t = table_from_text(str(data.get("text", "")), safe_name(data.get("name")))
                    d = cat.dbs[cat.current]["tables"]
                    d.pop(next((k for k in d if k.lower() == t.name.lower()), None), None)
                    cat.add_table(t)
                    persist()
                    self.send_json({"table": t.name, **state_json()})
                elif path == "/api/use":
                    cat.use(str(data.get("name", "")))
                    self.send_json(state_json())
                elif path == "/api/reset":
                    STATE["catalog"] = STATE["boot"]()
                    persist()
                    self.send_json(state_json())
                else:
                    self.send_json({"error": "Not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)


def make_server(port):
    last = None
    for p in range(port, port + 20):
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), Handler)
        except OSError as e:
            last = e
    raise last


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sql2py.web", description="SQL-to-Python compiler workbench")
    ap.add_argument("--csv", action="append", metavar="FILE", help="CSV file to load into database 'main' (repeatable); default: data/*.csv")
    ap.add_argument("--db-dir", metavar="DIR", help="keep databases in this folder (one sub-folder per database) between runs")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    files = args.csv or sorted(glob.glob(os.path.join(HERE, "..", "data", "*.csv")))
    STATE["db_dir"] = args.db_dir
    STATE["boot"] = lambda: boot_catalog(files, args.db_dir if False else None)
    STATE["catalog"] = boot_catalog(files, args.db_dir)
    persist()

    server = make_server(args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"SQL-to-Python workbench running at {url}   (Ctrl+C to stop)")
    if args.db_dir:
        print(f"Databases are stored in: {os.path.abspath(args.db_dir)}")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
