"""DDL / DML / utility statements, scripts, persistence."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sql2py import Catalog, CompileError, run_script, table_from_csv  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "..", "data")


def fresh():
    cat = Catalog()
    cat.create_database("main")
    cat.use("main")
    cat.add_table(table_from_csv(os.path.join(DATA, "employees.csv")))
    return cat


def run(script, cat=None, dry=False):
    cat = cat or fresh()
    return run_script(script, cat, dry=dry), cat


def last_rows(steps):
    o = steps[-1].outcome
    return [tuple(r[c] for c in o.columns) for r in o.rows]


def error_of(script, cat=None):
    steps, _ = run(script, cat)
    assert steps[-1].error is not None, "expected an error"
    return steps[-1].error


class DatabaseTests(unittest.TestCase):
    def test_create_use_show_drop(self):
        steps, cat = run("CREATE DATABASE shop; USE shop; SHOW DATABASES; SHOW TABLES;")
        self.assertEqual(cat.current, "shop")
        self.assertEqual(sorted(r[0] for r in last_rows(steps[2:3])), ["main", "shop"])
        self.assertEqual(last_rows(steps), [])
        run("DROP DATABASE shop", cat)
        self.assertIsNone(cat.find_db("shop"))

    def test_if_exists_variants_and_errors(self):
        steps, cat = run("CREATE DATABASE d; CREATE DATABASE IF NOT EXISTS d; DROP DATABASE IF EXISTS nope;")
        self.assertTrue(all(s.error is None for s in steps))
        self.assertIn("already exists", str(error_of("CREATE DATABASE d", cat)))
        self.assertIn("Unknown database", str(error_of("USE nope")))
        self.assertIn("Unknown database", str(error_of("DROP DATABASE nope")))

    def test_cross_database_query_and_isolation(self):
        steps, cat = run("CREATE DATABASE a; USE a; CREATE TABLE t (x INT); INSERT INTO t VALUES (1), (2);"
                         " USE main; SELECT COUNT(*) FROM a.t; SELECT * FROM t")
        self.assertEqual(steps[-2].outcome.rows[0]["COUNT(*)"], 2)
        self.assertIn("Unknown table 't'", str(steps[-1].error))

    def test_no_database_selected(self):
        cat = fresh()
        run("DROP DATABASE main", cat)
        self.assertIn("No database selected", str(error_of("SELECT 1 FROM employees", cat)))
        self.assertIn("No database selected", str(error_of("CREATE TABLE t (a INT)", cat)))


class TableTests(unittest.TestCase):
    SETUP = ("CREATE TABLE p (id INT PRIMARY KEY, name VARCHAR(20) NOT NULL, price DECIMAL(8,2) DEFAULT 0, "
             "stock INT, sku TEXT UNIQUE);")

    def test_create_describe_show_create(self):
        steps, cat = run(self.SETUP + " DESCRIBE p; SHOW CREATE TABLE p; SHOW TABLES")
        d = {r[0]: r for r in last_rows(steps[1:2])}
        self.assertEqual(d["id"][1:4], ("INT", "NO", "PRI"))
        self.assertEqual(d["price"][1], "DECIMAL(8,2)")
        self.assertEqual(d["sku"][3], "UNI")
        self.assertIn("PRIMARY KEY (id)", steps[2].outcome.rows[0]["Create Table"])

    def test_insert_defaults_and_column_lists(self):
        steps, cat = run(self.SETUP + " INSERT INTO p (id, name) VALUES (1, 'Pen'); INSERT INTO p VALUES (2, 'Book', 9.5, 3, 'B1');"
                         " SELECT id, price, stock FROM p ORDER BY id")
        self.assertEqual(last_rows(steps), [(1, 0.0, None), (2, 9.5, 3)])

    def test_constraint_violations(self):
        cat = fresh()
        run(self.SETUP + " INSERT INTO p VALUES (1, 'Pen', 1, 1, 'S1')", cat)
        self.assertIn("Duplicate entry 1 for PRIMARY KEY", str(error_of("INSERT INTO p (id, name) VALUES (1, 'x')", cat)))
        self.assertIn("Duplicate entry 'S1' for UNIQUE", str(error_of("INSERT INTO p VALUES (2, 'a', 1, 1, 'S1')", cat)))
        self.assertIn("cannot be NULL", str(error_of("INSERT INTO p (id, name) VALUES (3, NULL)", cat)))
        self.assertIn("no default value", str(error_of("INSERT INTO p (id) VALUES (3)", cat)))
        self.assertEqual(len(cat.table("p").rows), 1)          # failed inserts changed nothing

    def test_insert_is_atomic(self):
        cat = fresh()
        run(self.SETUP, cat)
        err = error_of("INSERT INTO p (id, name) VALUES (1, 'a'), (2, 'b'), (1, 'c')", cat)
        self.assertIn("Duplicate", str(err))
        self.assertEqual(cat.table("p").rows, [])

    def test_insert_semantic_errors(self):
        cat = fresh()
        run(self.SETUP, cat)
        for sql, frag in [("INSERT INTO p VALUES (1, 'a')", "value(s)"),
                          ("INSERT INTO p (id, nme) VALUES (1, 'a')", "Unknown column 'nme'"),
                          ("INSERT INTO p (id, name) VALUES ('x', 'a')", "Cannot insert str into column 'id'"),
                          ("INSERT INTO nope VALUES (1)", "Unknown table"),
                          ("INSERT INTO p (id, id, name) VALUES (1, 2, 'a')", "listed twice"),
                          ("INSERT INTO p (id, name) VALUES (id, 'a')", "cannot refer to columns")]:
            self.assertIn(frag, str(error_of(sql, cat)), sql)

    def test_update_and_delete(self):
        steps, cat = run(self.SETUP + " INSERT INTO p (id, name, stock) VALUES (1,'a',5),(2,'b',NULL),(3,'c',7);"
                         " UPDATE p SET stock = COALESCE(stock, 0) + 10, name = UPPER(name) WHERE id < 3;"
                         " DELETE FROM p WHERE stock > 14; SELECT id, name, stock FROM p ORDER BY id")
        self.assertEqual(last_rows(steps), [(2, "B", 10), (3, "c", 7)])
        self.assertEqual(steps[2].outcome.affected, 2)

    def test_decimal_scale_is_applied(self):
        steps, _ = run("CREATE TABLE m (p DECIMAL(8,2)); INSERT INTO m VALUES (1.5); UPDATE m SET p = p * 1.1; SELECT p FROM m")
        self.assertEqual(last_rows(steps), [(1.65,)])

    def test_update_without_where_and_swap_semantics(self):
        steps, cat = run("CREATE TABLE s (a INT, b INT); INSERT INTO s VALUES (1, 2), (3, 4);"
                         " UPDATE s SET a = b, b = a; SELECT a, b FROM s ORDER BY a")
        self.assertEqual(last_rows(steps), [(2, 1), (4, 3)])            # SET uses the OLD row values

    def test_update_violating_primary_key_changes_nothing(self):
        cat = fresh()
        run("CREATE TABLE k (id INT PRIMARY KEY); INSERT INTO k VALUES (1), (2), (3)", cat)
        err = error_of("UPDATE k SET id = 9", cat)
        self.assertEqual(err.phase, "Runtime")
        self.assertEqual(sorted(r["id"] for r in cat.table("k").rows), [1, 2, 3])

    def test_dml_with_subquery(self):
        steps, cat = run("CREATE TABLE t (x INT); INSERT INTO t VALUES (1), (2), (3), (4);"
                         " DELETE FROM t WHERE x > (SELECT AVG(x) FROM t); SELECT x FROM t ORDER BY x")
        self.assertEqual(last_rows(steps), [(1,), (2,)])

    def test_update_delete_semantic_errors(self):
        cat = fresh()
        for sql, frag in [("UPDATE employees SET salry = 1", "Unknown column 'salry'"),
                          ("UPDATE employees SET salary = 'x'", "Cannot assign str"),
                          ("UPDATE employees SET salary = 1, salary = 2", "assigned twice"),
                          ("DELETE FROM employees WHERE salary", "must be boolean"),
                          ("DELETE FROM employees WHERE COUNT(*) > 1", "not allowed in WHERE"),
                          ("UPDATE nope SET a = 1", "Unknown table")]:
            self.assertIn(frag, str(error_of(sql, cat)), sql)

    def test_insert_select_and_create_table_as(self):
        steps, cat = run("CREATE TABLE top (name TEXT, salary DOUBLE); "
                         "INSERT INTO top SELECT name, salary FROM employees WHERE salary > 90000; "
                         "CREATE TABLE by_dept AS SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept; "
                         "SELECT * FROM by_dept ORDER BY dept")
        self.assertEqual(last_rows(steps)[0], ("Engineering", 3))
        self.assertEqual(len(cat.table("top").rows), 2)

    def test_truncate_drop_and_if_exists(self):
        steps, cat = run("CREATE TABLE t (x INT); INSERT INTO t VALUES (1); TRUNCATE TABLE t; SELECT COUNT(*) FROM t;"
                         " DROP TABLE t; DROP TABLE IF EXISTS t; CREATE TABLE IF NOT EXISTS employees (a INT)")
        self.assertTrue(all(s.error is None for s in steps))
        self.assertIn("Unknown table", str(error_of("DROP TABLE t", cat)))
        self.assertIn("already exists", str(error_of("CREATE TABLE employees (a INT)", cat)))

    def test_alter_table(self):
        steps, cat = run("CREATE TABLE t (a INT, b TEXT); INSERT INTO t VALUES (1, 'x');"
                         " ALTER TABLE t ADD COLUMN c INT DEFAULT 7; ALTER TABLE t RENAME COLUMN b TO bee;"
                         " ALTER TABLE t DROP COLUMN a; ALTER TABLE t RENAME TO u; SELECT * FROM u")
        self.assertEqual(last_rows(steps), [("x", 7)])
        self.assertIn("Unknown column", str(error_of("ALTER TABLE u DROP COLUMN zzz", cat)))
        self.assertIn("already exists", str(error_of("ALTER TABLE u ADD COLUMN c INT", cat)))

    def test_create_table_errors(self):
        for sql, frag in [("CREATE TABLE t (a INT, a INT)", "defined twice"),
                          ("CREATE TABLE t (a INT, PRIMARY KEY (b))", "not defined"),
                          ("CREATE TABLE t (a INT DEFAULT 'x')", "does not match"),
                          ("CREATE TABLE t (a INT PRIMARY KEY, b INT PRIMARY KEY)", "Multiple PRIMARY KEY")]:
            self.assertIn(frag, str(error_of(sql)), sql)

    def test_composite_primary_key(self):
        cat = fresh()
        run("CREATE TABLE c (a INT, b INT, PRIMARY KEY (a, b)); INSERT INTO c VALUES (1, 1), (1, 2)", cat)
        self.assertIn("Duplicate", str(error_of("INSERT INTO c VALUES (1, 2)", cat)))

    def test_views(self):
        steps, cat = run("CREATE VIEW rich AS SELECT name, salary FROM employees WHERE salary > 90000;"
                         " SELECT COUNT(*) FROM rich; SHOW TABLES; CREATE OR REPLACE VIEW rich AS SELECT name FROM employees;"
                         " SELECT * FROM rich LIMIT 1; DROP VIEW rich; DROP VIEW IF EXISTS rich")
        self.assertEqual(steps[1].outcome.rows[0]["COUNT(*)"], 2)
        self.assertEqual(steps[2].outcome.rows[-1]["Table_type"], "VIEW")
        self.assertTrue(all(s.error is None for s in steps))
        self.assertIn("Unknown table", str(error_of("SELECT * FROM rich", cat)))

    def test_explain(self):
        steps, _ = run("EXPLAIN SELECT dept, COUNT(*) FROM employees GROUP BY dept")
        plan = "\n".join(r[0] for r in last_rows(steps))
        self.assertIn("GROUP BY dept", plan)
        self.assertIn("SCAN employees", plan)


class ScriptTests(unittest.TestCase):
    def test_syntax_error_prevents_everything(self):
        cat = fresh()
        with self.assertRaises(CompileError):
            run_script("CREATE TABLE t (a INT); SELEKT 1", cat)
        self.assertIsNone(cat.get_table("t"))

    def test_runtime_error_stops_the_script(self):
        steps, _ = run("CREATE TABLE t (a INT PRIMARY KEY); INSERT INTO t VALUES (1), (1); CREATE TABLE never (a INT)")
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[-1].error.phase, "Runtime")

    def test_dry_run_does_not_change_data(self):
        cat = fresh()
        steps, _ = run("DELETE FROM employees", cat, dry=True)
        self.assertTrue(steps[0].pending)
        self.assertEqual(len(cat.table("employees").rows), 10)
        steps, _ = run("SELECT COUNT(*) FROM employees", cat, dry=True)
        self.assertEqual(steps[0].outcome.rows[0]["COUNT(*)"], 10)


class PersistenceTests(unittest.TestCase):
    def test_save_and_load_roundtrip(self):
        cat = fresh()
        run("CREATE DATABASE shop; USE shop; CREATE TABLE p (id INT PRIMARY KEY, n VARCHAR(5) NOT NULL, x DOUBLE DEFAULT 1.5);"
            " INSERT INTO p (id, n) VALUES (1, 'a'), (2, 'b'); CREATE VIEW v AS SELECT n FROM p", cat)
        with tempfile.TemporaryDirectory() as d:
            cat.save(d)
            cat2 = Catalog.load(d)
            self.assertEqual(sorted(cat2.database_names()), ["main", "shop"])
            steps, _ = run("USE shop; DESCRIBE p; SELECT id, x FROM p ORDER BY id; SELECT * FROM v", cat2)
            self.assertEqual(steps[1].outcome.rows[0]["Key"], "PRI")
            self.assertEqual(steps[2].outcome.rows[1]["x"], 1.5)
            self.assertEqual(len(steps[3].outcome.rows), 2)
            self.assertIn("Duplicate", str(error_of("INSERT INTO p (id, n) VALUES (1, 'z')", cat2)))
            run("DROP DATABASE shop", cat2)
            cat2.save(d)
            self.assertFalse(os.path.exists(os.path.join(d, "shop")))


# --- differential DML test against SQLite
DML_SCRIPT = [
    "CREATE TABLE p (id INT PRIMARY KEY, name VARCHAR(20) NOT NULL, price DECIMAL(8,2), stock INT)",
    "INSERT INTO p VALUES (1,'Pen',1.5,10),(2,'Book',12.0,NULL),(3,'Bag',30.25,5)",
    "INSERT INTO p (id, name) VALUES (4,'Cap')",
    "UPDATE p SET price = price * 2 WHERE stock IS NOT NULL",
    "UPDATE p SET stock = COALESCE(stock, 0) + 1",
    "DELETE FROM p WHERE price > 50",
    "INSERT INTO p SELECT id + 10, name || '2', price, stock FROM p WHERE id < 3",
    "UPDATE p SET name = UPPER(name) WHERE id IN (SELECT id FROM p WHERE stock > 5)",
    "ALTER TABLE p ADD COLUMN tag TEXT DEFAULT 'x'",
    "DELETE FROM p WHERE name LIKE 'B%'",
]


class DifferentialDmlTests(unittest.TestCase):
    def test_same_final_table_as_sqlite(self):
        con = sqlite3.connect(":memory:")
        cat = fresh()
        for stmt in DML_SCRIPT:
            sqlite_stmt = stmt.replace("DECIMAL(8,2)", "REAL").replace("VARCHAR(20)", "TEXT")
            con.execute(sqlite_stmt)
            steps, _ = run(stmt, cat)
            self.assertIsNone(steps[-1].error, stmt)
        expected = con.execute("SELECT * FROM p ORDER BY id").fetchall()
        steps, _ = run("SELECT * FROM p ORDER BY id", cat)
        actual = [tuple(r.values()) for r in steps[-1].outcome.rows]
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
