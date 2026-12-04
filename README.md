# SQL-to-Python Compiler (prototype)

Compiler Design mini-project - BTech CSBS.
Translates SQL into executable Python and runs it on CSV files / in-memory databases.

```
SQL text -> Lexer -> Parser -> Semantic check -> Optimiser -> Three-Address Code -> Python code -> run
            tokens    AST      typed/validated    folded AST    pipeline of TAC      query(tables) / execute(db)
```

## Quick start (Python 3.10+, no dependencies)

```bash
python -m sql2py.web                    # web workbench at http://127.0.0.1:8000  (recommended)
python -m sql2py "SELECT dept, COUNT(*) FROM employees GROUP BY dept"      # CLI, uses ./data/*.csv
python -m sql2py                        # interactive prompt
python demo.py                          # scripted demo of every phase
python -m unittest discover -s tests    # 71 tests
```

CLI options: `--csv file.csv` (repeatable), `--show tokens ast semantic optimize tac python | all`,
`-o out.py` (save generated Python), `--no-run`, `--db-dir DIR` (keep databases on disk).
Several statements can be given at once, separated by `;`.

## Supported SQL

| Area | Statements / features |
|------|-----------------------|
| Databases | `CREATE DATABASE [IF NOT EXISTS]`, `DROP DATABASE [IF EXISTS]`, `USE`, `SHOW DATABASES`, `SHOW TABLES [FROM db]`, `db.table` names |
| Tables | `CREATE TABLE` (INT, BIGINT, FLOAT, DOUBLE, DECIMAL(p,s), VARCHAR(n), CHAR(n), TEXT, DATE, DATETIME, BOOLEAN; `NOT NULL`, `PRIMARY KEY` incl. composite, `UNIQUE`, `DEFAULT`), `CREATE TABLE ... AS SELECT`, `DROP TABLE`, `TRUNCATE`, `ALTER TABLE ADD/DROP/RENAME COLUMN, RENAME TO` |
| Inspect | `DESCRIBE t` / `DESC t` / `SHOW COLUMNS FROM t`, `SHOW CREATE TABLE`, `EXPLAIN <statement>` (prints the three-address code) |
| Views | `CREATE [OR REPLACE] VIEW`, `DROP VIEW` |
| Data changes | `INSERT ... VALUES (...), (...)`, `INSERT ... SELECT`, `UPDATE ... SET ... [WHERE]`, `DELETE FROM ... [WHERE]` - constraints (type, NOT NULL, PK, UNIQUE) are enforced and failed statements change nothing |
| SELECT | `DISTINCT`, expressions and aliases, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY` (column, alias, position), `LIMIT n [OFFSET m]` |
| Joins | `INNER`, `LEFT`, `RIGHT`, `FULL [OUTER]`, `CROSS`, comma joins, `ON`, `USING`, self joins, table aliases, `alias.*` |
| Subqueries | scalar subquery, `IN (SELECT ..)`, `EXISTS`, derived tables `FROM (SELECT ..) alias`, `WITH` (CTEs) |
| Set operations | `UNION [ALL]`, `INTERSECT [ALL]`, `EXCEPT [ALL]` with `ORDER BY` / `LIMIT` |
| Expressions | `= != <> < <= > >=`, `AND OR NOT`, `+ - * / %`, `||`, `IN (...)`, `BETWEEN`, `LIKE`, `IS [NOT] NULL`, `CASE`, `CAST` |
| Aggregates | `COUNT(*)`, `COUNT/SUM/AVG/MIN/MAX`, `COUNT(DISTINCT x)` |
| Functions | UPPER LOWER TRIM LTRIM RTRIM LENGTH SUBSTR REPLACE CONCAT ABS SIGN ROUND CEIL FLOOR SQRT POWER MOD COALESCE IFNULL NULLIF |

SQL NULL semantics are followed (three-valued logic, NULLs ignored by aggregates, NULLs sorted last).
Identifiers are case-insensitive; quote odd names with `"double quotes"` or backticks.

**Not supported** (would need new compiler features): window functions (`OVER`), correlated subqueries,
recursive CTEs, indexes, triggers, stored procedures, transactions (`BEGIN/COMMIT`), `GRANT`, date/time
functions, `AUTO_INCREMENT`, foreign keys.

## Web workbench

`python -m sql2py.web` starts a local server (standard library only) and opens the browser.
Options: `--port 8080`, `--csv file.csv` (repeatable), `--db-dir DIR` (databases survive restarts), `--no-browser`.

* live editor with highlighting; single statements compile as you type (statements that change data wait for **Run query** / Ctrl+Enter)
* scripts with several statements run in order; click a statement chip to inspect its phases
* the Syntax tree phase draws a real tree diagram (colour-coded nodes, labelled edges, click a node to collapse it, zoom, full screen, or switch to an outline view)
* pipeline strip: Tokens, Syntax tree, Checks, Optimize, Three-address code, Python, Result - if a statement fails, the failing stage turns red and the bad token is underlined
* databases panel: switch database, click a column to insert it, **Add CSV** (or drag a file) to add a table, **Reset** to reload the sample data
* 36 grouped examples (joins, subqueries, CTEs, set operations, functions, DDL/DML scripts, error cases)

## Where each compiler phase lives

| Phase (synopsis)          | File                 | What it does |
|---------------------------|----------------------|--------------|
| Lexical analysis          | `sql2py/lexer.py`    | regex tokenizer with line/col tracking; context-sensitive keywords |
| Syntax analysis + AST     | `parser.py`, `ast_nodes.py` | recursive descent (full grammar in the docstring) |
| Semantic analysis         | `semantic.py` (queries), `statements.py` (DDL/DML) | name resolution, joins, type checking, GROUP BY rules, constraints, "did you mean" hints |
| Optimisation              | `optimizer.py`, `ir.py` | constant folding, boolean / CASE simplification, negation folding, dead-filter removal, CSE; also inside subqueries and joins |
| Intermediate code (TAC)   | `ir.py`              | relational pipeline + real `t1 = a op b` instructions, subqueries as separate programs |
| Target code generation    | `codegen.py`, `statements.py` | standalone `query(tables)` script for SELECT, `execute(db)` for everything else |
| Storage                   | `table.py`, `catalog.py` | typed tables, constraints, databases, views, save/load to disk |
| Driver / CLI / Web        | `compiler.py`, `__main__.py`, `web.py`, `static/index.html` | |

## Testing

71 tests: unit tests per phase, plus **differential tests** - about 95 SELECT queries (joins, subqueries,
set operations, functions ...) and a 10-statement DML script run in SQLite and in the generated Python must
give identical results.

## Sample data (`data/`)

`employees`, `departments`, `orders`, `customers` - loaded into database `main`.
Your own CSV (first row = column names) becomes a table named after the file.
