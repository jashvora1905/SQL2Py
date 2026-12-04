"""Run with:  python -m unittest discover -s tests   (or pytest)"""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sql2py import (Catalog, CompileError, compile_sql, run_script, table_from_csv,  # noqa: E402
                    table_from_dicts)
from sql2py.lexer import tokenize  # noqa: E402
from sql2py.parser import parse  # noqa: E402

DATA = os.path.join(os.path.dirname(__file__), "..", "data")
EMP = table_from_csv(os.path.join(DATA, "employees.csv"))


def load_catalog():
    cat = Catalog()
    cat.create_database("main")
    cat.use("main")
    for name in ("employees", "departments", "orders", "customers"):
        cat.add_table(table_from_csv(os.path.join(DATA, name + ".csv")))
    return cat


CAT = load_catalog()


def run(sql, tables=EMP):
    res = compile_sql(sql, tables)
    out = res.execute()
    return [tuple(r[c] for c in out.columns) for r in out.rows]


class LexerTests(unittest.TestCase):
    def test_token_kinds(self):
        kinds = [t.kind for t in tokenize("SELECT a, 1.5 FROM t WHERE x <> 'it''s'")]
        self.assertEqual(kinds, ["KEYWORD", "IDENT", "COMMA", "FLOAT", "KEYWORD", "IDENT",
                                 "KEYWORD", "IDENT", "OP", "STRING", "EOF"])

    def test_string_escape_and_case_insensitive_keywords(self):
        toks = tokenize("select 'it''s'")
        self.assertEqual((toks[0].value, toks[1].value), ("SELECT", "it's"))

    def test_qualified_names_concat_and_comments(self):
        kinds = [t.kind for t in tokenize("SELECT a.b || 'x' -- c\n /* d */ FROM t")]
        self.assertEqual(kinds, ["KEYWORD", "IDENT", "DOT", "IDENT", "OP", "STRING", "KEYWORD", "IDENT", "EOF"])

    def test_bad_character(self):
        with self.assertRaises(CompileError) as c:
            tokenize("SELECT a FROM t WHERE a @ 1")
        self.assertEqual(c.exception.phase, "Lexical")

    def test_unterminated_string_and_comment(self):
        for bad in ("SELECT 'abc FROM t", "SELECT 1 /* oops"):
            with self.assertRaises(CompileError):
                tokenize(bad)


class ParserTests(unittest.TestCase):
    def test_precedence_and_over_or(self):
        q = parse("SELECT a FROM t WHERE a = 1 OR b = 2 AND c = 3")
        self.assertEqual((q.where.op, q.where.right.op), ("OR", "AND"))

    def test_arithmetic_precedence(self):
        e = parse("SELECT 1 + 2 * 3 FROM t").items[0].expr
        self.assertEqual((e.op, e.right.op), ("+", "*"))

    def test_join_tree_is_left_deep(self):
        q = parse("SELECT 1 FROM a JOIN b ON a.x = b.x LEFT JOIN c ON b.y = c.y")
        self.assertEqual((q.source.kind, q.source.left.kind), ("LEFT", "INNER"))

    def test_statement_kinds(self):
        names = [type(s).__name__ for s, _, _ in __import__("sql2py").parser.parse_script(
            "CREATE DATABASE d; USE d; CREATE TABLE t (a INT); INSERT INTO t VALUES (1); UPDATE t SET a = 2; "
            "DELETE FROM t; SHOW TABLES; DESCRIBE t; DROP TABLE t; EXPLAIN SELECT 1")]
        self.assertEqual(names, ["CreateDatabase", "UseDatabase", "CreateTable", "Insert", "Update", "Delete",
                                 "ShowTables", "Describe", "DropTable", "Explain"])

    def test_soft_keywords_can_be_column_names(self):
        self.assertEqual(run("SELECT key, values FROM t", table_from_dicts("t", [{"key": 1, "values": 2}])), [(1, 2)])

    def test_syntax_errors(self):
        for bad in ["SELECT FROM t", "SELECT a FROM", "SELECT a FROM t WHERE", "SELECT a FROM t GROUP x",
                    "SELECT a FROM t LIMIT x", "SELECT (a FROM t", "SELECT a FROM t extra junk here",
                    "SELECT * FROM (SELECT 1)", "SELECT a FROM t JOIN u", "CREATE TABLE t (a FOO)",
                    "INSERT t VALUES (1)", "GRANT ALL ON t"]:
            with self.assertRaises(CompileError, msg=bad) as c:
                parse(bad)
            self.assertEqual(c.exception.phase, "Syntax", bad)


class SemanticTests(unittest.TestCase):
    def assert_semantic_error(self, sql, fragment, cat=CAT):
        with self.assertRaises(CompileError) as c:
            compile_sql(sql, cat)
        self.assertEqual(c.exception.phase, "Semantic")
        self.assertIn(fragment, str(c.exception))

    def test_unknown_table_and_column(self):
        self.assert_semantic_error("SELECT name FROM employes", "Unknown table")
        self.assert_semantic_error("SELECT nme FROM employees", "Did you mean 'name'")

    def test_type_errors(self):
        self.assert_semantic_error("SELECT name FROM employees WHERE name > 5", "Cannot compare")
        self.assert_semantic_error("SELECT name + 1 FROM employees", "numeric")
        self.assert_semantic_error("SELECT name FROM employees WHERE salary", "must be boolean")
        self.assert_semantic_error("SELECT SUM(name) FROM employees", "numeric argument")
        self.assert_semantic_error("SELECT name FROM employees WHERE salary LIKE 'a'", "LIKE needs text")
        self.assert_semantic_error("SELECT UPPER(salary) FROM employees", "must be text")

    def test_aggregate_rules(self):
        self.assert_semantic_error("SELECT dept, name, COUNT(*) FROM employees GROUP BY dept", "must appear in GROUP BY")
        self.assert_semantic_error("SELECT name FROM employees WHERE COUNT(*) > 1", "not allowed in WHERE")
        self.assert_semantic_error("SELECT name FROM employees HAVING salary > 1", "HAVING requires")
        self.assert_semantic_error("SELECT SUM(COUNT(*)) FROM employees", "nested")
        self.assert_semantic_error("SELECT * FROM employees GROUP BY dept", "must appear in GROUP BY")

    def test_join_and_subquery_errors(self):
        self.assert_semantic_error("SELECT dept FROM employees e JOIN departments d ON e.dept = d.dept_name WHERE city = 1 AND budget > 'x'", "Cannot compare")
        self.assert_semantic_error("SELECT customer FROM orders o JOIN customers c ON o.customer = c.customer", "ambiguous")
        self.assert_semantic_error("SELECT x.name FROM employees e", "Unknown table or alias 'x'")
        self.assert_semantic_error("SELECT e.nme FROM employees e", "Unknown column 'e.nme'")
        self.assert_semantic_error("SELECT name FROM employees WHERE salary > (SELECT id, age FROM employees)", "exactly one column")
        self.assert_semantic_error("SELECT dept FROM employees UNION SELECT dept_name, head FROM departments", "same number of columns")
        self.assert_semantic_error("SELECT name FROM employees e JOIN employees e ON 1 = 1", "Duplicate table alias")
        self.assert_semantic_error("SELECT name FROM employees WHERE age > (SELECT AVG(age) FROM orders WHERE customer = name)", "outer query")

    def test_order_by_ordinal_out_of_range(self):
        self.assert_semantic_error("SELECT name FROM employees ORDER BY 3", "out of range")

    def test_multiple_errors_reported_together(self):
        with self.assertRaises(CompileError) as c:
            compile_sql("SELECT nme, agee FROM employees", CAT)
        self.assertEqual(len(c.exception.errors), 2)

    def test_case_insensitive_names(self):
        self.assertEqual(run("select NAME from EMPLOYEES where DEPT = 'HR' order by name", CAT)[0], ("Arjun Verma",))


class OptimizerTests(unittest.TestCase):
    def test_constant_folding_and_dead_filter(self):
        r = compile_sql("SELECT salary * (2 + 3) FROM employees WHERE 1 = 1", EMP)
        log = "\n".join(r.opt_log)
        self.assertIn("(2 + 3)  ->  5", log)
        self.assertIn("filter removed", log)
        self.assertIsNone(r.compiled.analysis.query.where)

    def test_boolean_simplification(self):
        r = compile_sql("SELECT name FROM employees WHERE age > 30 AND TRUE", EMP)
        self.assertEqual(r.compiled.analysis.query.where.op, ">")

    def test_comparison_inversion_and_negation_folding(self):
        r = compile_sql("SELECT name FROM employees WHERE NOT (age < 30)", EMP)
        self.assertEqual(r.compiled.analysis.query.where.op, ">=")
        r = compile_sql("SELECT name FROM employees WHERE NOT (bonus IS NULL)", EMP)
        self.assertTrue(r.compiled.analysis.query.where.negated)

    def test_case_simplification_and_subquery_rules(self):
        r = compile_sql("SELECT CASE WHEN 1 = 2 THEN 'a' WHEN TRUE THEN 'b' END FROM employees "
                        "WHERE age IN (SELECT age FROM employees WHERE 1 = 1)", EMP)
        log = "\n".join(r.opt_log)
        self.assertIn("CASE simplification", log)
        self.assertIn("(inside a subquery)", log)

    def test_cse(self):
        r = compile_sql("SELECT name FROM employees WHERE salary * 2 > 100000 AND salary * 2 < 200000", EMP)
        self.assertGreaterEqual(r.cse_hits, 1)


class CodegenTests(unittest.TestCase):
    def test_generated_script_is_standalone(self):
        r = compile_sql("SELECT dept, SUM(salary) AS total FROM employees GROUP BY dept ORDER BY total DESC", EMP)
        ns = {"__name__": "x"}
        exec(r.python_code, ns)
        rows = ns["load_csv"](EMP.source, ns["SCHEMAS"]["employees"])
        self.assertEqual(ns["query"]({"employees": rows})[0]["dept"], "Engineering")

    def test_native_operators_when_not_nullable(self):
        r = compile_sql("SELECT name FROM employees WHERE age > 30", EMP)
        self.assertIn("r['age'] > 30", r.python_code)
        self.assertNotIn("_gt", r.python_code)

    def test_null_safe_helpers_when_nullable(self):
        r = compile_sql("SELECT name FROM employees WHERE bonus > 1000", EMP)
        self.assertIn("_gt(r['bonus'], 1000)", r.python_code)

    def test_outer_join_makes_columns_nullable(self):
        r = compile_sql("SELECT d.dept_name FROM departments d LEFT JOIN employees e ON e.dept = d.dept_name WHERE e.age > 30", CAT)
        self.assertIn("_gt(", r.python_code)

    def test_works_on_python_dicts(self):
        t = table_from_dicts("items", [{"n": "a", "v": 3}, {"n": "b", "v": 1}, {"n": "c", "v": 2}])
        self.assertEqual(run("SELECT n FROM items WHERE v >= 2 ORDER BY v", t), [("c",), ("a",)])


# ---------------------------------------------------------------- differential testing vs SQLite
SELECT_QUERIES = [
    # --- basics
    "SELECT * FROM employees",
    "SELECT name, salary FROM employees WHERE salary > 55000 ORDER BY id",
    "SELECT name FROM employees WHERE dept = 'Sales' OR dept = 'HR' ORDER BY id",
    "SELECT name FROM employees WHERE NOT (age >= 30) ORDER BY id",
    "SELECT name FROM employees WHERE city IN ('Mumbai', 'Delhi') ORDER BY id",
    "SELECT name FROM employees WHERE city NOT IN ('Mumbai', 'Delhi') ORDER BY id",
    "SELECT name FROM employees WHERE age BETWEEN 30 AND 40 ORDER BY id",
    "SELECT name FROM employees WHERE age NOT BETWEEN 30 AND 40 ORDER BY id",
    "SELECT name FROM employees WHERE bonus IS NULL ORDER BY id",
    "SELECT name FROM employees WHERE bonus > 3000 ORDER BY id",
    "SELECT name FROM employees WHERE NOT (bonus > 3000) ORDER BY id",
    "SELECT id, salary * 12 AS yearly, salary - 1000 FROM employees ORDER BY id",
    "SELECT id, salary + bonus AS total FROM employees ORDER BY id",
    "SELECT id, -salary AS neg FROM employees ORDER BY id",
    "SELECT name, dept, salary FROM employees ORDER BY dept ASC, salary DESC",
    "SELECT name FROM employees ORDER BY age DESC, id LIMIT 3",
    "SELECT name FROM employees ORDER BY id LIMIT 3 OFFSET 2",
    "SELECT name AS n, age FROM employees ORDER BY 2, 1",
    "SELECT DISTINCT dept FROM employees ORDER BY dept",
    "SELECT DISTINCT dept, city FROM employees ORDER BY dept, city",
    "SELECT 1 + 1 AS x, 'a' || 'b' AS y",
    "SELECT name FROM employees WHERE 1 = 1 AND age > 30 ORDER BY id",
    "SELECT name FROM employees WHERE 1 = 2",
    # --- aggregates
    "SELECT COUNT(*) FROM employees",
    "SELECT COUNT(bonus), SUM(bonus), MIN(bonus), MAX(bonus) FROM employees",
    "SELECT COUNT(DISTINCT city), COUNT(DISTINCT dept) FROM employees",
    "SELECT AVG(salary), MIN(age), MAX(age) FROM employees WHERE active = TRUE",
    "SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept ORDER BY dept",
    "SELECT dept, SUM(salary) AS s, AVG(age) AS a FROM employees GROUP BY dept ORDER BY dept",
    "SELECT dept, city, COUNT(*) FROM employees GROUP BY dept, city ORDER BY dept, city",
    "SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept HAVING COUNT(*) > 2 ORDER BY dept",
    "SELECT dept, AVG(salary) AS a FROM employees WHERE age > 28 GROUP BY dept HAVING a > 55000 ORDER BY a DESC",
    "SELECT dept, MAX(salary) - MIN(salary) AS spread FROM employees GROUP BY dept ORDER BY dept",
    "SELECT dept FROM employees GROUP BY dept ORDER BY COUNT(*) DESC, dept",
    "SELECT COUNT(*) FROM employees WHERE salary > 1000000",
    "SELECT SUM(salary) FROM employees WHERE salary > 1000000",
    # --- joins
    "SELECT e.name, d.head FROM employees e JOIN departments d ON e.dept = d.dept_name ORDER BY e.id",
    "SELECT e.name, d.head FROM employees e INNER JOIN departments d ON e.dept = d.dept_name WHERE d.floor = 2 ORDER BY e.id",
    "SELECT d.dept_name, e.name FROM departments d LEFT JOIN employees e ON d.dept_name = e.dept ORDER BY d.dept_name, e.id",
    "SELECT e.name, d.dept_name FROM employees e RIGHT JOIN departments d ON e.dept = d.dept_name ORDER BY d.dept_name, e.id",
    "SELECT d.dept_name, c.customer FROM departments d FULL JOIN customers c ON d.dept_name = c.city",
    "SELECT d.dept_name, c.customer FROM departments d CROSS JOIN customers c",
    "SELECT d.dept_name, c.customer FROM departments d, customers c WHERE d.floor = 1",
    "SELECT o.order_id, c.city, o.qty * o.price AS total FROM orders o JOIN customers c ON o.customer = c.customer ORDER BY o.order_id",
    "SELECT o.order_id, c.tier FROM orders o LEFT JOIN customers c ON o.customer = c.customer AND c.tier = 'gold' ORDER BY o.order_id",
    "SELECT o.order_id, c.city, d.head FROM orders o JOIN customers c ON o.customer = c.customer JOIN employees e ON e.city = c.city JOIN departments d ON e.dept = d.dept_name ORDER BY o.order_id, e.id",
    "SELECT a.name, b.name FROM employees a JOIN employees b ON a.dept = b.dept AND a.id < b.id ORDER BY a.id, b.id",
    "SELECT d.dept_name, COUNT(e.id) AS n, SUM(e.salary) AS total FROM departments d LEFT JOIN employees e ON e.dept = d.dept_name GROUP BY d.dept_name ORDER BY d.dept_name",
    "SELECT customer, tier FROM orders JOIN customers USING (customer) ORDER BY order_id",
    "SELECT c.customer, SUM(o.qty * o.price) AS spent FROM customers c LEFT JOIN orders o ON o.customer = c.customer GROUP BY c.customer ORDER BY c.customer",
    # --- subqueries, derived tables, CTEs
    "SELECT name FROM employees WHERE salary > (SELECT AVG(salary) FROM employees) ORDER BY id",
    "SELECT name FROM employees WHERE dept IN (SELECT dept_name FROM departments WHERE floor = 2) ORDER BY id",
    "SELECT name FROM employees WHERE dept NOT IN (SELECT dept_name FROM departments WHERE floor = 2) ORDER BY id",
    "SELECT name FROM employees WHERE bonus NOT IN (SELECT bonus FROM employees WHERE bonus IS NULL) ORDER BY id",
    "SELECT name FROM employees WHERE EXISTS (SELECT 1 FROM orders WHERE qty > 2) ORDER BY id",
    "SELECT name FROM employees WHERE NOT EXISTS (SELECT 1 FROM orders WHERE qty > 20) ORDER BY id",
    "SELECT name, (SELECT MAX(salary) FROM employees) AS top FROM employees ORDER BY id",
    "SELECT x.dept, x.n FROM (SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept) x WHERE x.n > 2 ORDER BY x.dept",
    "SELECT d.head, x.n FROM departments d JOIN (SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept) x ON x.dept = d.dept_name ORDER BY d.head",
    "WITH rich AS (SELECT * FROM employees WHERE salary > 60000) SELECT dept, COUNT(*) FROM rich GROUP BY dept ORDER BY dept",
    "WITH a AS (SELECT dept, AVG(salary) AS s FROM employees GROUP BY dept), b AS (SELECT AVG(s) AS m FROM a) SELECT a.dept FROM a, b WHERE a.s > b.m ORDER BY a.dept",
    # --- set operations
    "SELECT dept FROM employees UNION SELECT dept_name FROM departments ORDER BY 1",
    "SELECT dept FROM employees UNION ALL SELECT dept_name FROM departments ORDER BY 1",
    "SELECT dept FROM employees INTERSECT SELECT dept_name FROM departments ORDER BY 1",
    "SELECT dept_name FROM departments EXCEPT SELECT dept FROM employees ORDER BY 1",
    "SELECT city FROM employees UNION SELECT city FROM customers ORDER BY 1 LIMIT 4",
    # --- functions, CASE, CAST
    "SELECT UPPER(name), LOWER(dept), LENGTH(name) FROM employees ORDER BY id",
    "SELECT SUBSTR(name, 1, 3), SUBSTR(name, 3), REPLACE(name, 'a', 'A') FROM employees ORDER BY id",
    "SELECT TRIM('  hi  ') AS t, LTRIM('  hi') AS l, RTRIM('hi  ') AS r",
    "SELECT name || ' - ' || dept AS label FROM employees ORDER BY id",
    "SELECT id, ROUND(salary, 0), ROUND(salary / 1000, 1) FROM employees ORDER BY id",
    "SELECT ABS(-5) AS a, ABS(age - 40) AS d FROM employees ORDER BY id",
    "SELECT id, COALESCE(bonus, 0) + salary AS pay FROM employees ORDER BY id",
    "SELECT id, NULLIF(dept, 'HR') AS d FROM employees ORDER BY id",
    "SELECT name, CASE WHEN salary >= 90000 THEN 'high' WHEN salary >= 55000 THEN 'mid' ELSE 'low' END AS band FROM employees ORDER BY id",
    "SELECT name, CASE dept WHEN 'HR' THEN 1 WHEN 'Sales' THEN 2 ELSE 0 END AS code FROM employees ORDER BY id",
    "SELECT CAST(salary AS INT) AS s, CAST(age AS TEXT) AS a FROM employees ORDER BY id",
    "SELECT 10 % 3 AS a, -7 % 3 AS b, 2 * 3 + 1 AS c",
    "SELECT dept, SUM(CASE WHEN salary > 60000 THEN 1 ELSE 0 END) AS rich FROM employees GROUP BY dept ORDER BY dept",
    "SELECT name FROM employees WHERE UPPER(city) = 'PUNE' AND LENGTH(name) > 8 ORDER BY id",
]


def to_sqlite(catalog):
    con = sqlite3.connect(":memory:")
    for name, t in catalog.dbs["main"]["tables"].items():
        cols = ", ".join(f'"{c}"' for c in t.columns)
        con.execute(f'CREATE TABLE "{name}" ({cols})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" for _ in t.columns)})',
                        [[r[c] for c in t.columns] for r in t.rows])
    return con


def norm(rows, ordered):
    out = [tuple(round(v, 6) if isinstance(v, float) else v for v in r) for r in rows]
    return out if ordered else sorted(out, key=lambda r: [(v is None, str(v)) for v in r])


class DifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = to_sqlite(CAT)

    def test_selects_against_sqlite(self):
        for sql in SELECT_QUERIES:
            with self.subTest(sql=sql):
                ordered = "ORDER BY" in sql.upper()
                expected = norm(self.con.execute(sql).fetchall(), ordered)
                actual = norm(run(sql, CAT), ordered)
                self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
