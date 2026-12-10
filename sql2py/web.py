"""Local web workbench for the compiler.

    python -m sql2py.web                         # sign in / create an account, then work
    python -m sql2py.web --csv my.csv --port 8080
    python -m sql2py.web --data-dir my_workbench_data   # where accounts + saved databases live

Each account gets its own set of databases, saved to disk and restored the next time that
user logs in - signing in on another device/browser sees the same data.

Standard library only. The server listens on 127.0.0.1.
"""
import argparse
import json
import os
import re
import threading
import time
import webbrowser
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ast_nodes import to_tree
from .auth import AuthError, SESSION_COOKIE, SESSION_MAX_AGE, Users
from .catalog import Catalog
from .compiler import Result, compile_sql
from .errors import CompileError, SemanticErrors
from .lexer import tokenize
from .parser import Parser
from .statements import compile_statement
from .table import table_from_csv, table_from_text

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "static", "index.html")
LOGIN_PAGE = os.path.join(HERE, "static", "login.html")
LANDING_PAGE = os.path.join(HERE, "static", "landing.html")
ORDER = ["tokens", "ast", "semantic", "optimize", "tac", "python", "result"]
MAX_BODY = 8 * 1024 * 1024
MAX_RESULT_ROWS = 500
PREVIEW_ROWS = 100
DEFAULT_DATA_DIR = os.path.join(os.path.expanduser("~"), ".sql2py_workbench")

# CONFIG holds everything shared across requests/threads; CATALOGS caches one
# Catalog per signed-in user so repeated requests don't reload from disk.
CONFIG = {"files": None, "data_dir": None, "users": None}
ACTIVITY = {"signups": [], "logins": [], "queries": []}
ACTIVITY_PATH = None
CATALOGS = {}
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
def user_dir(username):
    """Folder each user's databases are saved in and reloaded from."""
    return os.path.join(CONFIG["data_dir"], "users", Users.safe_dirname(username))


def boot_catalog(files, db_dir):
    """Load a user's saved databases, or start with an empty `main` database.

    CSV files are only imported when explicitly supplied with --csv.
    """
    cat = Catalog.load(db_dir) if db_dir and os.path.isdir(db_dir) else Catalog()
    if cat.find_db("main") is None:
        cat.create_database("main")
    if cat.current is None:
        cat.use("main")
    for f in files or []:
        t = table_from_csv(f, safe_name(f))
        if cat.get_table(t.name, "main") is None:
            cat.add_table(t, "main")
    return cat


def get_catalog(username):
    """The signed-in user's Catalog: cached in memory, loaded from (or seeded onto) disk."""
    cat = CATALOGS.get(username)
    if cat is None:
        cat = boot_catalog(CONFIG["files"], user_dir(username))
        CATALOGS[username] = cat
        persist(username)
    return cat


def reset_catalog(username):
    """Clear the signed-in user's workspace and recreate an empty main database."""
    cat = Catalog()
    cat.create_database("main")
    cat.use("main")
    CATALOGS[username] = cat
    persist(username)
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


def state_json(username, cat):
    dbs = [{"name": n, "tables": list(d["tables"]), "views": list(d["views"])} for n, d in cat.dbs.items()]
    tables = []
    if cat.current:
        d = cat.dbs[cat.current]
        tables = [table_info(t) for t in d["tables"].values()] + [view_info(cat, v) for v in d["views"]]
    return {"user": username, "current": cat.current, "databases": dbs, "tables": tables,
            "examples": [{"group": g["group"], "items": [{"label": a, "sql": b} for a, b in g["items"]]} for g in EXAMPLES]}


def persist(username):
    CATALOGS[username].save(user_dir(username))


def load_activity(path):
    """Load lightweight product-usage events from the temporary data directory."""
    global ACTIVITY, ACTIVITY_PATH
    ACTIVITY_PATH = os.path.join(path, "activity.json")
    try:
        with open(ACTIVITY_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            ACTIVITY = {k: data.get(k, []) for k in ("signups", "logins", "queries")}
    except (OSError, json.JSONDecodeError):
        ACTIVITY = {"signups": [], "logins": [], "queries": []}


def record_activity(kind, **fields):
    """Append a minimal event; never store passwords, session tokens, or SQL text."""
    if kind not in ACTIVITY:
        return
    ACTIVITY[kind].append({"timestamp": time.time(), **fields})
    # Keep the dashboard bounded on a small ephemeral instance.
    ACTIVITY[kind] = ACTIVITY[kind][-5000:]
    if ACTIVITY_PATH:
        tmp = ACTIVITY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ACTIVITY, f)
        os.replace(tmp, ACTIVITY_PATH)


def admin_username():
    return (os.environ.get("SQL2PY_ADMIN_USERNAME") or "").strip().lower()


def is_admin(username):
    configured = admin_username()
    return bool(configured and username and username.lower() == configured)


def admin_stats():
    users = CONFIG["users"].users
    now = time.time()
    active_sessions = [row for row in CONFIG["users"].sessions.values()
                       if now - row.get("created", 0) <= SESSION_MAX_AGE]
    signups = sorted(ACTIVITY["signups"], key=lambda x: x["timestamp"], reverse=True)
    logins = sorted(ACTIVITY["logins"], key=lambda x: x["timestamp"], reverse=True)
    queries = sorted(ACTIVITY["queries"], key=lambda x: x["timestamp"], reverse=True)
    last_login = {}
    for event in logins:
        last_login.setdefault(event["username"].lower(), event["timestamp"])
    user_rows = []
    for key, row in users.items():
        username = row.get("name", key)
        user_rows.append({"username": username, "created": row.get("created"),
                          "last_login": last_login.get(key),
                          "active_sessions": sum(1 for x in active_sessions if x.get("user", "").lower() == key)})
    user_rows.sort(key=lambda x: x.get("created") or 0, reverse=True)
    workspace_root = os.path.join(CONFIG["data_dir"], "users")
    workspaces = sum(1 for x in user_rows if os.path.isdir(os.path.join(workspace_root, Users.safe_dirname(x["username"]))))
    return {"total_users": len(users), "active_sessions": len(active_sessions),
            "query_executions": len(queries), "workspaces": workspaces,
            "users": user_rows, "signups": signups[:100], "logins": logins[:100],
            "queries": queries[:100], "storage_notice": "Temporary instance storage: records can be lost when Cloud Run replaces an instance. Multiple instances do not share this JSON file."}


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

    # ------------------------------------------------------------- session
    def session_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = http_cookies.SimpleCookie()
        jar.load(raw)
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def current_user(self):
        token = self.session_token()
        return CONFIG["users"].user_for_session(token) if token else None

    def set_session_cookie(self, token):
        secure = "; Secure" if os.environ.get("K_SERVICE") else ""
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age={SESSION_MAX_AGE}")

    def clear_session_cookie(self):
        secure = "; Secure" if os.environ.get("K_SERVICE") else ""
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax{secure}; Max-Age=0")

    def send_html_file(self, path, status=200):
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        path = self.path.split("?")[0]
        user = self.current_user()
        if path == "/":
            self.send_html_file(LANDING_PAGE)
        elif path == "/login":
            if user:
                self.redirect("/app")
            else:
                self.send_html_file(LOGIN_PAGE)
        elif path in ("/app", "/index.html"):
            if not user:
                self.redirect("/login")
            else:
                self.send_html_file(INDEX)
        elif path == "/api/me":
            self.send_json({"user": user})
        elif path == "/admin":
            if not user:
                self.redirect("/login")
            elif not is_admin(user):
                self.send_json({"error": "Admin access required."}, 403)
            else:
                self.send_html_file(os.path.join(HERE, "static", "admin.html"))
        elif path == "/api/admin/stats":
            if not user:
                self.send_json({"error": "Sign in first."}, 401)
            elif not is_admin(user):
                self.send_json({"error": "Admin access required."}, 403)
            else:
                with LOCK:
                    self.send_json(admin_stats())
        elif path == "/api/state":
            if not user:
                self.send_json({"error": "Sign in first."}, 401)
                return
            with LOCK:
                self.send_json(state_json(user, get_catalog(user)))
        else:
            self.send_json({"error": "Not found"}, 404)

    # --------------------------------------------------------------- POST
    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            data = self.read_json()
            if path == "/api/signup":
                self.handle_signup(data)
                return
            if path == "/api/login":
                self.handle_login(data)
                return
            if path == "/api/logout":
                self.handle_logout()
                return

            user = self.current_user()
            if not user:
                self.send_json({"error": "Sign in first."}, 401)
                return
            with LOCK:
                cat = get_catalog(user)
                if path == "/api/compile":
                    res = run_pipeline(str(data.get("sql", "")), cat, bool(data.get("dry")))
                    # The editor sends dry-run requests while the user types. Count only
                    # explicit Run query requests as query executions.
                    if str(data.get("sql", "")).strip() and not bool(data.get("dry")):
                        record_activity("queries", username=user, ok=bool(res.get("ok")),
                                        statements=len(res.get("statements", [])))
                    if res["changed"]:
                        persist(user)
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
                    persist(user)
                    self.send_json({"table": t.name, **state_json(user, cat)})
                elif path == "/api/use":
                    cat.use(str(data.get("name", "")))
                    self.send_json(state_json(user, cat))
                elif path == "/api/reset":
                    cat = reset_catalog(user)
                    self.send_json(state_json(user, cat))
                else:
                    self.send_json({"error": "Not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    # ----------------------------------------------------------- accounts
    def handle_signup(self, data):
        try:
            with LOCK:
                name = CONFIG["users"].register(str(data.get("username", "")), str(data.get("password", "")))
                token = CONFIG["users"].create_session(name)
                record_activity("signups", username=name)
                record_activity("logins", username=name)
                cat = get_catalog(name)
                body = json.dumps({"user": name, **state_json(name, cat)}).encode()
            self.send_response(200)
            self.set_session_cookie(token)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except AuthError as e:
            self.send_json({"error": str(e)}, 400)

    def handle_login(self, data):
        try:
            with LOCK:
                name = CONFIG["users"].verify(str(data.get("username", "")), str(data.get("password", "")))
                token = CONFIG["users"].create_session(name)
                record_activity("logins", username=name)
                cat = get_catalog(name)
                body = json.dumps({"user": name, **state_json(name, cat)}).encode()
            self.send_response(200)
            self.set_session_cookie(token)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except AuthError as e:
            self.send_json({"error": str(e)}, 401)

    def handle_logout(self):
        token = self.session_token()
        if token:
            CONFIG["users"].end_session(token)
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.clear_session_cookie()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(port, host="0.0.0.0"):
    # Cloud Run routes traffic to the container on PORT. Binding to loopback
    # (127.0.0.1) would make the service unreachable from the platform proxy.
    return ThreadingHTTPServer((host, port), Handler)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sql2py.web", description="SQL-to-Python compiler workbench")
    ap.add_argument("--csv", action="append", metavar="FILE", help="optionally preload a CSV file for new accounts (repeatable); no files are loaded by default")
    ap.add_argument("--data-dir", metavar="DIR", default=DEFAULT_DATA_DIR,
                    help=f"where accounts and each user's saved databases live (default: {DEFAULT_DATA_DIR})")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    files = args.csv or []
    os.makedirs(args.data_dir, exist_ok=True)
    CONFIG["files"] = files
    CONFIG["data_dir"] = args.data_dir
    CONFIG["users"] = Users(args.data_dir)
    load_activity(args.data_dir)

    host = "0.0.0.0" if os.environ.get("K_SERVICE") else "127.0.0.1"
    server = make_server(args.port, host=host)
    url = f"http://{host}:{server.server_address[1]}"
    print(f"SQL-to-Python workbench listening on {host}:{server.server_address[1]}   (Ctrl+C to stop)")
    print(f"Accounts and saved databases are stored in: {os.path.abspath(args.data_dir)}")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
