"""Tests for the web backend (no network needed)."""
import glob
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sql2py.table import table_from_text  # noqa: E402
from sql2py.web import EXAMPLES, ORDER, boot_catalog, run_pipeline, safe_name, state_json  # noqa: E402

FILES = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "fixtures", "*.csv")))


def status(sql, cat=None, dry=False):
    r = run_pipeline(sql, cat or boot_catalog(FILES, None), dry)
    return r, {k: v["status"] for k, v in r["phases"].items()}


class PipelineTests(unittest.TestCase):
    def test_success_runs_all_phases(self):
        r, st = status("SELECT dept, COUNT(*) AS n FROM employees GROUP BY dept ORDER BY n DESC")
        self.assertTrue(r["ok"])
        self.assertTrue(all(s == "ok" for s in st.values()))
        self.assertEqual(r["phases"]["result"]["data"]["columns"], ["dept", "n"])

    def test_lexical_error_stops_at_tokens(self):
        r, st = status("SELECT name FROM employees WHERE age > @")
        self.assertEqual((r["failed"], st["tokens"], st["ast"]), ("tokens", "error", "skipped"))

    def test_syntax_error_keeps_tokens(self):
        r, st = status("SELECT name FROM employees WHERE")
        self.assertEqual((st["tokens"], st["ast"], st["semantic"]), ("ok", "error", "skipped"))

    def test_semantic_error_keeps_ast(self):
        r, st = status("SELECT nme FROM employees")
        self.assertEqual((st["ast"], st["semantic"], st["optimize"]), ("ok", "error", "skipped"))
        self.assertEqual(r["phases"]["semantic"]["errors"][0]["line"], 1)

    def test_optimizer_steps_are_structured(self):
        r, _ = status("SELECT name FROM employees WHERE 1 = 1 AND age > 20")
        steps = r["phases"]["optimize"]["data"]["steps"]
        self.assertEqual(steps[0]["rule"], "constant folding")
        self.assertTrue(steps[0]["after"])

    def test_phase_order_is_complete(self):
        r, _ = status("SELECT * FROM employees")
        self.assertEqual(list(r["phases"]), ORDER)

    def test_ddl_marks_optimizer_and_tac_not_applicable(self):
        r, st = status("CREATE TABLE z (a INT)")
        self.assertEqual((st["optimize"], st["tac"], st["python"], st["result"]), ("na", "na", "ok", "ok"))

    def test_dml_has_tac(self):
        cat = boot_catalog(FILES, None)
        r, st = status("UPDATE employees SET salary = salary + 1 WHERE age > 30", cat)
        self.assertEqual(st["tac"], "ok")
        self.assertIn("UPDATE employees", r["phases"]["tac"]["data"]["listing"])

    def test_multi_statement_script(self):
        r, _ = status("CREATE TABLE z (a INT); INSERT INTO z VALUES (1), (2); SELECT SUM(a) FROM z")
        self.assertTrue(r["ok"])
        self.assertEqual([s["kind"] for s in r["statements"]], ["ddl", "dml", "select"])
        self.assertTrue(r["changed"])
        self.assertEqual(r["phases"]["result"]["data"]["rows"], [[3]])

    def test_failure_stops_script_and_selects_failing_statement(self):
        r, _ = status("CREATE TABLE z (a INT PRIMARY KEY); INSERT INTO z VALUES (1), (1); SELECT 1")
        self.assertFalse(r["ok"])
        self.assertEqual((len(r["statements"]), r["failed"], r["selected"]), (2, "result", 1))

    def test_dry_run_never_changes_data(self):
        cat = boot_catalog(FILES, None)
        r, st = status("DELETE FROM employees", cat, dry=True)
        self.assertEqual(st["result"], "pending")
        self.assertEqual(len(cat.table("employees").rows), 10)
        r, st = status("SELECT COUNT(*) FROM employees", cat, dry=True)
        self.assertEqual(st["result"], "ok")

    def test_dry_run_skips_multi_statement_scripts(self):
        r, _ = status("SELECT 1; SELECT 2", dry=True)
        self.assertTrue(r["dry_skipped"])

    def test_every_example_behaves(self):
        for g in EXAMPLES:
            cat = boot_catalog(FILES, None)
            for label, sql in g["items"]:
                with self.subTest(label=label):
                    r = run_pipeline(sql, cat)
                    self.assertEqual(r["ok"], g["group"] != "Errors to try")


class StateTests(unittest.TestCase):
    def test_new_catalog_starts_without_preloaded_tables(self):
        cat = boot_catalog([], None)
        self.assertEqual(cat.current, "main")
        self.assertEqual(cat.table_names(), [])

    def test_state_lists_databases_tables_and_views(self):
        cat = boot_catalog(FILES, None)
        run_pipeline("CREATE VIEW v AS SELECT name FROM employees WHERE age > 40", cat)
        s = state_json("tester", cat)
        self.assertEqual(s["current"], "main")
        names = {t["name"]: t for t in s["tables"]}
        self.assertEqual(names["v"]["kind"], "view")
        self.assertEqual(names["employees"]["columns"][0]["name"], "id")

    def test_upload_helpers(self):
        t = table_from_text("a,b\n1,x\n2\n3,z,extra\n", "t")
        self.assertEqual(t.rows[1], {"a": 2, "b": None})
        self.assertIn("b", t.nullable)
        with self.assertRaises(ValueError):
            table_from_text("", "t")
        self.assertEqual(safe_name("My Sales-2024.csv"), "My_Sales_2024")
        self.assertEqual(safe_name("2024.csv"), "t_2024")


if __name__ == "__main__":
    unittest.main()
