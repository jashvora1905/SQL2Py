"""Command line interface.

  python -m sql2py "SELECT dept, COUNT(*) FROM employees GROUP BY dept"        # uses ./data/*.csv
  python -m sql2py --csv my.csv "SELECT * FROM my WHERE x > 1" --show tac python
  python -m sql2py --db-dir mydbs "CREATE DATABASE shop; USE shop; ..."        # databases kept on disk
  python -m sql2py                                                              # interactive prompt
"""
import argparse
import glob
import os
import sys

from .catalog import Catalog
from .compiler import describe, format_outcome, run_script
from .errors import CompileError
from .table import table_from_csv

PHASES = ["tokens", "ast", "semantic", "optimize", "tac", "python"]
HERE = os.path.dirname(os.path.abspath(__file__))


def run_text(sql, catalog, args):
    try:
        steps = run_script(sql, catalog, execute=not args.no_run)
    except CompileError as e:                      # lexical / syntax error: nothing was run
        print(e.format(sql), file=sys.stderr)
        return 1
    status = 0
    for i, st in enumerate(steps, 1):
        if len(steps) > 1:
            print(f"-- [{i}] {' '.join(st.sql.split())[:100]}")
        if st.result is not None and args.show:
            print(describe(st.result, PHASES if "all" in args.show else args.show))
            print()
        if st.result is not None and args.output and i == len(steps):
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(st.result.python_code)
            print(f"Generated Python written to {args.output}")
        if st.error is not None:
            print(st.error.format(sql), file=sys.stderr)
            status = 1
        elif st.outcome is not None:
            print(format_outcome(st.outcome))
        if len(steps) > 1:
            print()
    if args.db_dir:
        catalog.save(args.db_dir)
    return status


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sql2py", description="SQL-to-Python compiler (prototype)")
    ap.add_argument("sql", nargs="?", help="one or more ';'-separated SQL statements (omit for interactive mode)")
    ap.add_argument("--csv", action="append", metavar="FILE",
                    help="CSV file to load as a table of database 'main' (repeatable); default: ./data/*.csv")
    ap.add_argument("--db-dir", metavar="DIR", help="load / save databases in this folder")
    ap.add_argument("--show", nargs="+", choices=PHASES + ["all"], metavar="PHASE",
                    help=f"print compiler phases: {', '.join(PHASES)} or all")
    ap.add_argument("-o", "--output", metavar="FILE", help="write the Python generated for the last statement to FILE")
    ap.add_argument("--no-run", action="store_true", help="compile only, do not execute")
    args = ap.parse_args(argv)

    catalog = Catalog.load(args.db_dir) if args.db_dir and os.path.isdir(args.db_dir) else Catalog()
    if catalog.find_db("main") is None:
        catalog.create_database("main")
    if catalog.current is None:
        catalog.use("main")
    files = args.csv or sorted(glob.glob(os.path.join(HERE, "..", "data", "*.csv"))) + sorted(glob.glob("data/*.csv"))
    for path in dict.fromkeys(os.path.abspath(p) for p in files):
        t = table_from_csv(path)
        if catalog.get_table(t.name, "main") is None:
            catalog.add_table(t, "main")

    if args.sql:
        return run_text(args.sql, catalog, args)

    print("SQL-to-Python compiler. Databases:", ", ".join(catalog.database_names()))
    print("Tables in", catalog.current + ":", ", ".join(catalog.table_names()) or "(none)")
    print("End each statement with ';'.  \\show tac python  toggles phase output.  exit  quits.\n")
    buf = ""
    while True:
        try:
            line = input(f"{catalog.current or '-'}> " if not buf else "...> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not buf and line.strip().lower() in ("exit", "quit", "\\q"):
            return 0
        if not buf and line.startswith("\\show"):
            args.show = line.split()[1:] or None
            continue
        buf += line + "\n"
        if buf.strip().endswith(";"):
            run_text(buf.strip(), catalog, args)
            buf = ""


if __name__ == "__main__":
    sys.exit(main())
