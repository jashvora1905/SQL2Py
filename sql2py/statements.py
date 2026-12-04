"""Compilation of every statement kind (SELECT, DML, DDL, SHOW/DESCRIBE/EXPLAIN).

`compile_statement(stmt, sql, catalog)` runs semantic analysis -> optimisation -> intermediate
code -> Python generation and returns a `Compiled` object. DML/DDL/utility statements compile to
an `execute(db)` function that works on the catalog; SELECT compiles to a standalone `query(tables)`.
"""
from dataclasses import dataclass, field, replace
from typing import List, Optional

from .ast_nodes import (QUERY_TYPES, AlterTable, CreateDatabase, CreateTable, CreateView, Delete,
                        Describe, DropDatabase, DropTable, DropView, Explain, Insert, Literal,
                        SetQuery, ShowCreate, ShowDatabases, ShowTables, TruncateTable, Update,
                        UseDatabase, WithQuery, query_to_sql, sql_str)
from .codegen import CodeGen, collect_tables, generate_python
from .errors import CompileError, SemanticErrors
from .ir import (DeleteStage, Filter, Generator, Group, InsertSelect, InsertValues, Program,
                 Scan, SetProgram, Sort, SrcRef, UpdateStage, build, generate_ir, Ctx)
from .optimizer import Optimizer, optimize
from .semantic import (ERR, NUMERIC, Analysis, Analyzer, SetAnalysis, SrcInfo, analyze,
                       compatible, suggest)
from .table import base_type

READONLY = {"select", "show", "describe", "explain"}


@dataclass
class Compiled:
    kind: str                         # select | dml | ddl | show | describe | explain
    readonly: bool
    details: list                     # [(label, value)] shown by the semantic phase
    outputs: Optional[list]           # [(name, type)] or None
    normalized: Optional[str]         # normalised SQL text
    opt_log: List[str]
    opt_clauses: list                 # [(clause, before, after)]
    cse: int
    listing: Optional[str]            # three-address code (None when not applicable)
    tac_stats: tuple                  # (instructions, stages)
    code: str
    columns: list = field(default_factory=list)
    tables: dict = field(default_factory=dict)      # key -> (db, name) read by the generated code
    analysis: object = None


def count_instructions(prog):
    n = 0
    if isinstance(prog, SetProgram):
        return count_instructions(prog.left) + count_instructions(prog.right)
    for st in prog.stages:
        if isinstance(st, Filter):
            n += len(st.block.instrs)
        elif isinstance(st, Group):
            n += sum(len(a.arg.instrs) for a in st.aggs if a.arg is not None)
        elif isinstance(st, Sort):
            n += sum(len(b.instrs) for b, _ in st.keys)
        elif hasattr(st, "cols"):
            n += sum(len(b.instrs) for _, b in st.cols)
        elif hasattr(st, "assigns"):
            n += sum(len(b.instrs) for _, b in st.assigns)
        elif isinstance(st, InsertValues):
            n += sum(len(b.instrs) for row in st.rows for b in row)
        elif isinstance(st, InsertSelect):
            n += count_instructions(st.program)
        elif hasattr(st, "on") and st.on is not None:
            n += len(st.on.instrs)
        src = getattr(st, "src", None)
        if src is not None and src.program is not None:
            n += count_instructions(src.program)
    for sub in prog.subs.values():
        n += count_instructions(sub.program)
    return n


def stage_count(prog):
    return len(prog.stages) if isinstance(prog, Program) else 1 + stage_count(prog.left) + stage_count(prog.right)


def clause_diff(a0, a1):
    if isinstance(a0, SetAnalysis):
        return []
    out = []
    for name, x, y in (("WHERE", a0.query.where, a1.query.where), ("HAVING", a0.query.having, a1.query.having)):
        if x is not None:
            after = sql_str(y) if y is not None else "(removed)"
            if sql_str(x) != after:
                out.append((name, sql_str(x), after))
    for i0, i1 in zip(a0.query.items, a1.query.items):
        if sql_str(i0.expr) != sql_str(i1.expr):
            out.append(("SELECT", sql_str(i0.expr), sql_str(i1.expr)))
    for j0, j1 in zip(a0.joins, a1.joins):
        if j0.on is not None and sql_str(j0.on) != sql_str(j1.on):
            out.append(("JOIN ON", sql_str(j0.on), sql_str(j1.on)))
    return out


# ============================================================== SELECT-like
def compile_select(stmt, sql, catalog, kind="select"):
    analysis = analyze(stmt, catalog)
    opt, log = optimize(analysis)
    program, cse = generate_ir(opt)
    code = generate_python(program, catalog, sql)
    if isinstance(analysis, SetAnalysis):
        details = [("Statement", f"{analysis.op}{' ALL' if analysis.all else ''} of two queries"),
                   ("Output columns", ", ".join(analysis.out_names))]
    else:
        srcs = ", ".join(f"{s.name or s.alias}" + (f" AS {s.alias}" if s.kind == "table" and s.alias != s.name else "")
                         if s.kind == "table" else f"(derived) {s.alias}" for s in analysis.sources) or "(none)"
        details = [("Tables", srcs)]
        if analysis.joins:
            details.append(("Joins", ", ".join(f"{j.kind} {analysis.sources[j.index].alias}" for j in analysis.joins)))
        details.append(("Query type", "Grouped: rows are combined with aggregates" if analysis.is_aggregate
                        else "Row by row: one output row per input row"))
        if analysis.query.distinct:
            details.append(("Duplicates", "removed (DISTINCT)"))
    nsub = len(program.subs) if isinstance(program, Program) else 0
    if nsub:
        details.append(("Subqueries", f"{nsub} (each is compiled separately and evaluated once)"))
    normalized = query_to_sql(stmt) if isinstance(analysis, SetAnalysis) else query_to_sql(opt.query)
    return Compiled(kind, kind in READONLY, details, list(zip(analysis.out_names, analysis.out_types)),
                    query_to_sql(analysis.query) if isinstance(analysis, Analysis) else normalized,
                    log, clause_diff(analysis, opt), cse, program.listing(),
                    (count_instructions(program), stage_count(program)), code,
                    list(analysis.out_names), collect_tables(program), opt)


# ================================================================ helpers
def assign_ok(col_type, t):
    if t in (ERR, "null") or col_type == "str":
        return True
    if col_type in ("int", "float"):
        return t in NUMERIC
    return t in ("bool", "int")


def table_for(catalog, ref, errors, allow_view=False):
    db = ref.db
    if db and not catalog.find_db(db):
        errors.append(CompileError("Semantic", f"Unknown database '{db}'. Available: {', '.join(catalog.database_names()) or 'none'}", ref.pos))
        return None
    if not db and catalog.current is None:
        errors.append(CompileError("Semantic", "No database selected. Run USE <database> first.", ref.pos))
        return None
    t = catalog.get_table(ref.name, db)
    if t is None:
        if catalog.get_view(ref.name, db) and not allow_view:
            errors.append(CompileError("Semantic", f"'{ref.name}' is a view, not a table", ref.pos))
        else:
            names = catalog.table_names(db)
            errors.append(CompileError("Semantic", f"Unknown table '{ref.name}'.{suggest(ref.name, names)} "
                                       f"Available tables: {', '.join(names) or 'none'}", ref.pos))
    return t


def dml_scope(catalog, ref, t, errors):
    an = Analyzer(catalog, {}, errors)
    db, name, key = catalog.location(t.name, ref.db)
    an.srcs = [SrcInfo(name, dict(t.columns), set(t.nullable), "table", key, db, name)]
    an.prefix, an.visible = False, 1
    return an, (db, name, key)


def optimized(expr, opt):
    return opt.opt(expr) if expr is not None else None


def finish(errors):
    if errors:
        raise SemanticErrors(errors)


def pyfn(name, lines, indent="    "):
    return [f"def {name}(db):"] + [indent + l for l in lines]


def new_codegen(sql, catalog):
    cg = CodeGen(sql, catalog)
    return cg


def assemble_execute(cg, sql, inner_and_body, tables=None):
    """Build the final module text for an `execute(db)` function."""
    lines = [f"def execute(db):"] + [f"    {l}" for l in inner_and_body]
    cg.module.append(lines)
    return cg.module_text([f"# SQL: {' '.join(sql.split())}"], [])


def msg_return(expr_msg, affected=None):
    return f"return {{'message': {expr_msg}" + (f", 'affected': {affected}" if affected else "") + "}"


# ================================================================ statements
def compile_statement(stmt, sql, catalog):
    if isinstance(stmt, QUERY_TYPES):
        return compile_select(stmt, sql, catalog)
    if isinstance(stmt, Explain):
        return compile_explain(stmt, sql, catalog)
    errors = []
    handler = {Insert: compile_insert, Update: compile_update, Delete: compile_delete}.get(type(stmt))
    if handler:
        return handler(stmt, sql, catalog, errors)
    return compile_utility(stmt, sql, catalog, errors)


# ------------------------------------------------------------------ EXPLAIN
def compile_explain(stmt, sql, catalog):
    inner_sql = sql
    inner = compile_statement(stmt.stmt, inner_sql, catalog)
    plan = (inner.listing or "(this statement has no query plan - it runs directly on the catalog)").split("\n")
    code = ['"""Generated by the SQL-to-Python compiler."""', f"# SQL: {' '.join(sql.split())}", "",
            "def execute(db):", f"    plan = {plan!r}",
            "    return {'columns': ['plan'], 'rows': [{'plan': line} for line in plan]}", ""]
    return Compiled("explain", True, [("Explains", type(stmt.stmt).__name__), *inner.details], None, inner.normalized,
                    inner.opt_log, inner.opt_clauses, inner.cse, inner.listing, inner.tac_stats, "\n".join(code),
                    ["plan"], {}, inner.analysis)


# ------------------------------------------------------------------- INSERT
def compile_insert(st, sql, catalog, errors):
    t = table_for(catalog, st.table, errors)
    finish(errors)
    names = list(t.columns)
    if st.columns is None:
        cols = names
    else:
        cols = []
        for c in st.columns:
            real = next((n for n in names if n.lower() == c.lower()), None)
            if real is None:
                errors.append(CompileError("Semantic", f"Unknown column '{c}' in table '{t.name}'.{suggest(c, names)}", st.pos))
            elif real in cols:
                errors.append(CompileError("Semantic", f"Column '{c}' is listed twice", st.pos))
            else:
                cols.append(real)
        finish(errors)
    for c in names:
        m = t.col_meta(c)
        if c not in cols and (m["not_null"] or m["pk"]) and m["default"] is None:
            errors.append(CompileError("Semantic", f"Column '{c}' has no default value and cannot be NULL, so INSERT must provide it", st.pos))
    db, name, key = catalog.location(t.name, st.table.db)
    opt = Optimizer()
    ctx = Ctx()
    cg = CodeGen(sql, catalog)
    details = [("Target table", f"{db}.{name}"), ("Columns", ", ".join(cols))]
    if st.query is not None:
        a = analyze_nested(st.query, catalog, errors)
        finish(errors)
        if len(a.out_names) != len(cols):
            errors.append(CompileError("Semantic", f"INSERT has {len(cols)} column(s) but the query returns {len(a.out_names)}", st.pos))
        else:
            for c, ot in zip(cols, a.out_types):
                if not assign_ok(t.columns[c], ot):
                    errors.append(CompileError("Semantic", f"Cannot insert {ot} into column '{c}' ({t.columns[c]})", st.pos))
        finish(errors)
        oa, log = optimize(a)
        prog = build(oa, ctx)
        program = Program([InsertSelect(name, cols, prog)], [])
        fname = cg.emit_program(prog)
        used = collect_tables(prog)
        body = [f"tables = db.rows_map({used!r})",
                f"_res = {fname}(tables)",
                f"_outs = {prog.out_names!r}",
                f"_rows = [{{c: row[o] for c, o in zip({cols!r}, _outs)}} for row in _res]",
                f"n = db.table({name!r}, {db!r}).insert_rows(_rows)",
                "return {'message': f'{n} row(s) inserted', 'affected': n}"]
        details.append(("Source", "rows of a query"))
        return Compiled("dml", False, details, None, None, log, [], ctx.cse_hits, program.listing(),
                        (count_instructions(program), 1), assemble_execute(cg, sql, body), [], used, oa)

    an = Analyzer(catalog, {}, errors)
    an.no_from_msg = "(INSERT ... VALUES cannot refer to columns)"
    gen = Generator(set(), ctx)
    rows_blocks, norm_rows = [], []
    for ri, row in enumerate(st.rows):
        if len(row) != len(cols):
            errors.append(CompileError("Semantic", f"Row {ri + 1} has {len(row)} value(s) but {len(cols)} column(s) are listed", row[0].pos if row else st.pos))
            continue
        blocks, nrow = [], []
        for c, e in zip(cols, row):
            ne, ty = an.expr(e, allow_agg=False, clause="VALUES")
            if not assign_ok(t.columns[c], ty):
                errors.append(CompileError("Semantic", f"Cannot insert {ty} into column '{c}' ({t.columns[c]})", e.pos))
            ne = opt.opt(ne)
            nrow.append(ne)
            blocks.append(gen.block(ne))
        rows_blocks.append(blocks)
        norm_rows.append(nrow)
    finish(errors)
    program = Program([InsertValues(name, cols, rows_blocks)], [], gen.subs)
    body = cg.subs_prologue(program)
    used = collect_tables_from_subs(program)
    if used:
        body.insert(0, f"tables = db.rows_map({used!r})")
    body += ["r = {}   # VALUES expressions cannot read columns", "_rows = ["]
    for blocks in rows_blocks:
        body.append("    {" + ", ".join(f"{c!r}: {cg.expr_for(b, 'r')}" for c, b in zip(cols, blocks)) + "},")
    body += ["]", f"n = db.table({name!r}, {db!r}).insert_rows(_rows)",
             "return {'message': f'{n} row(s) inserted', 'affected': n}"]
    inner = [ln for fn in cg._inner for ln in fn]
    details.append(("Rows", f"{len(st.rows)} row(s) of literal values"))
    return Compiled("dml", False, details, None, None, opt.log, [], ctx.cse_hits, program.listing(),
                    (count_instructions(program), 1), assemble_execute(cg, sql, inner + body), [], used, None)


def collect_tables_from_subs(program):
    acc = {}
    for sub in program.subs.values():
        collect_tables(sub.program, acc)
    return acc


def analyze_nested(query, catalog, errors):
    an = Analyzer(catalog, {}, errors)
    a = an.analyze_query(query)
    if a is None:
        finish(errors or [CompileError("Semantic", "Invalid query", None)])
    return a


# ------------------------------------------------------------ UPDATE / DELETE
def compile_where_stmt(st, sql, catalog, errors, kind):
    t = table_for(catalog, st.table, errors)
    finish(errors)
    an, (db, name, key) = dml_scope(catalog, st.table, t, errors)
    opt, ctx = Optimizer(), Ctx()
    gen = Generator(set(t.nullable), ctx)
    assigns = []
    if kind == "update":
        seen = set()
        for a in st.assignments:
            real = next((c for c in t.columns if c.lower() == a.column.lower()), None)
            if real is None:
                errors.append(CompileError("Semantic", f"Unknown column '{a.column}' in table '{t.name}'.{suggest(a.column, list(t.columns))}", a.pos))
                continue
            if real in seen:
                errors.append(CompileError("Semantic", f"Column '{real}' is assigned twice", a.pos))
            seen.add(real)
            ne, ty = an.expr(a.expr, allow_agg=False, clause="SET")
            if not assign_ok(t.columns[real], ty):
                errors.append(CompileError("Semantic", f"Cannot assign {ty} to column '{real}' ({t.columns[real]})", a.expr.pos))
            assigns.append((real, opt.opt(ne)))
    where = None
    if st.where is not None:
        where, ty = an.expr(st.where, allow_agg=False, clause="WHERE")
        if ty not in ("bool", "null", ERR):
            errors.append(CompileError("Semantic", f"WHERE condition must be boolean, got {ty}", st.where.pos))
        where = opt.opt(where)
        if isinstance(where, Literal) and where.value is True:
            opt.log.append("dead-filter elimination: WHERE TRUE  ->  (filter removed)")
            where = None
    finish(errors)

    src = SrcRef("table", key, name, list(t.columns), None, db, name)
    stages = [Scan(src)]
    if where is not None:
        stages.append(Filter(gen.block(where)))
    blocks = [(c, gen.block(e)) for c, e in assigns]
    stages.append(UpdateStage(name, blocks) if kind == "update" else DeleteStage(name))
    program = Program(stages, [], gen.subs)

    cg = CodeGen(sql, catalog)
    pre = cg.subs_prologue(program)
    used = collect_tables_from_subs(program)
    body = ([f"tables = db.rows_map({used!r})"] if used else []) + pre
    body.append(f"t = db.table({name!r}, {db!r})")
    cond = cg.expr_for(gen_block(program), "r") if where is not None else None
    if kind == "update":
        body += ["_changes = []", "for r in t.rows:"]
        body.append(f"    if {cond}:" if cond else "    if True:")
        body.append("        _changes.append((r, {" + ", ".join(f"{c!r}: {cg.expr_for(b, 'r')}" for c, b in blocks) + "}))")
        body += ["n = t.update_rows(_changes)", "return {'message': f'{n} row(s) updated', 'affected': n}"]
    else:
        body += [f"n = t.delete_where(lambda r: {cond or 'True'})",
                 "return {'message': f'{n} row(s) deleted', 'affected': n}"]
    inner = [ln for fn in cg._inner for ln in fn]
    details = [("Target table", f"{db}.{name}"),
               ("Filter", sql_str(where) if where is not None else "none - every row is affected")]
    if kind == "update":
        details.append(("Assignments", ", ".join(f"{c} = {sql_str(e)}" for c, e in assigns)))
    return Compiled("dml", False, details, None, None, opt.log, [], ctx.cse_hits, program.listing(),
                    (count_instructions(program), len(stages)), assemble_execute(cg, sql, inner + body), [], used, None)


def gen_block(program):
    for st in program.stages:
        if isinstance(st, Filter):
            return st.block


def compile_update(st, sql, catalog, errors):
    return compile_where_stmt(st, sql, catalog, errors, "update")


def compile_delete(st, sql, catalog, errors):
    return compile_where_stmt(st, sql, catalog, errors, "delete")


# ---------------------------------------------------------- DDL / utility
def compile_utility(st, sql, catalog, errors):
    L, details, kind, cols = [], [], "ddl", []

    def err(msg, node=st):
        errors.append(CompileError("Semantic", msg, getattr(node, "pos", None)))

    def dbarg(ref_db):
        return repr(ref_db) if ref_db else "None"

    if isinstance(st, CreateDatabase):
        if catalog.find_db(st.name) and not st.if_not_exists:
            err(f"Database '{st.name}' already exists (use CREATE DATABASE IF NOT EXISTS)")
        finish(errors)
        L = [f"created = db.create_database({st.name!r}, {st.if_not_exists})",
             f"return {{'message': f\"Database '{st.name}' created\" if created else \"Database '{st.name}' already exists - skipped\"}}"]
        details = [("Action", "create database"), ("Name", st.name)]
    elif isinstance(st, DropDatabase):
        if not catalog.find_db(st.name) and not st.if_exists:
            err(f"Unknown database '{st.name}'.{suggest(st.name, catalog.database_names())}")
        finish(errors)
        L = [f"dropped = db.drop_database({st.name!r}, {st.if_exists})",
             f"return {{'message': f\"Database '{st.name}' dropped\" if dropped else \"Database '{st.name}' does not exist - skipped\"}}"]
        details = [("Action", "drop database"), ("Name", st.name)]
    elif isinstance(st, UseDatabase):
        if not catalog.find_db(st.name):
            err(f"Unknown database '{st.name}'.{suggest(st.name, catalog.database_names())} Available: {', '.join(catalog.database_names()) or 'none'}")
        finish(errors)
        L = [f"db.use({st.name!r})", f"return {{'message': \"Database changed to '{st.name}'\"}}"]
        details = [("Action", "switch current database"), ("Name", st.name)]
    elif isinstance(st, ShowDatabases):
        kind, cols = "show", ["Database"]
        L = ["return {'columns': ['Database'], 'rows': [{'Database': n} for n in db.database_names()]}"]
        details = [("Action", "list databases")]
    elif isinstance(st, ShowTables):
        kind = "show"
        if st.db and not catalog.find_db(st.db):
            err(f"Unknown database '{st.db}'")
        elif not st.db and catalog.current is None:
            err("No database selected. Run USE <database> first.")
        finish(errors)
        dbname = catalog.find_db(st.db) if st.db else catalog.current
        cols = [f"Tables_in_{dbname}", "Table_type"]
        L = [f"_d = {dbname!r}",
             f"_t = db.table_names(_d)",
             f"_views = set(db.dbs[_d]['views'])",
             f"return {{'columns': {cols!r}, 'rows': [{{{cols[0]!r}: n, 'Table_type': 'VIEW' if n in _views else 'BASE TABLE'}} for n in _t]}}"]
        details = [("Action", "list tables"), ("Database", dbname)]
    elif isinstance(st, (Describe, ShowCreate)):
        kind = "describe" if isinstance(st, Describe) else "show"
        t = table_for(catalog, st.table, errors)
        finish(errors)
        db_, name, _ = catalog.location(t.name, st.table.db)
        if isinstance(st, Describe):
            cols = ["Field", "Type", "Null", "Key", "Default"]
            L = [f"return {{'columns': {cols!r}, 'rows': db.table({name!r}, {db_!r}).describe_rows()}}"]
            details = [("Action", "describe table"), ("Table", f"{db_}.{name}")]
        else:
            cols = ["Table", "Create Table"]
            L = [f"t = db.table({name!r}, {db_!r})",
                 "return {'columns': ['Table', 'Create Table'], 'rows': [{'Table': t.name, 'Create Table': t.create_sql()}]}"]
            details = [("Action", "show CREATE TABLE statement"), ("Table", f"{db_}.{name}")]
    elif isinstance(st, TruncateTable):
        table_for(catalog, st.table, errors)
        finish(errors)
        db_, name, _ = catalog.location(st.table.name, st.table.db)
        L = [f"n = db.table({name!r}, {db_!r}).truncate()", "return {'message': f'{n} row(s) removed', 'affected': n}"]
        details = [("Action", "remove all rows"), ("Table", f"{db_}.{name}")]
    elif isinstance(st, DropTable):
        ref = st.table
        exists = catalog.get_table(ref.name, ref.db) is not None
        if not exists and not st.if_exists:
            table_for(catalog, ref, errors)
        finish(errors)
        L = [f"dropped = db.drop_table({ref.name!r}, {dbarg(ref.db)}, {st.if_exists})",
             f"return {{'message': \"Table '{ref.name}' dropped\" if dropped else \"Table '{ref.name}' does not exist - skipped\"}}"]
        details = [("Action", "drop table"), ("Table", ref.name)]
    elif isinstance(st, CreateTable):
        return compile_create_table(st, sql, catalog, errors)
    elif isinstance(st, AlterTable):
        t = table_for(catalog, st.table, errors)
        finish(errors)
        db_, name, _ = catalog.location(t.name, st.table.db)
        cn = {c.lower(): c for c in t.columns}
        if st.action == "ADD_COLUMN":
            cd = st.column
            if cd.name.lower() in cn:
                err(f"Column '{cd.name}' already exists in '{name}'", cd)
            base = base_type(cd.type_name)
            default = cd.default.value if cd.default is not None else None
            if cd.default is not None and cd.default.value is not None and not assign_ok(base, _lit_type(cd.default.value)):
                err(f"DEFAULT {sql_str(cd.default)} does not match the column type {cd.sql_type}", cd.default)
            finish(errors)
            L = [f"db.table({name!r}, {db_!r}).add_column({cd.name!r}, {base!r}, {cd.sql_type!r}, {cd.not_null}, {default!r})",
                 f"return {{'message': \"Column '{cd.name}' added to '{name}'\"}}"]
            details = [("Action", "add column"), ("Column", f"{cd.name} {cd.sql_type}")]
        elif st.action == "DROP_COLUMN":
            real = cn.get(st.old_name.lower())
            if real is None:
                err(f"Unknown column '{st.old_name}' in table '{name}'.{suggest(st.old_name, list(t.columns))}")
            elif real in t.pk_columns():
                err(f"Cannot drop PRIMARY KEY column '{real}'")
            finish(errors)
            L = [f"db.table({name!r}, {db_!r}).drop_column({real!r})", f"return {{'message': \"Column '{real}' dropped from '{name}'\"}}"]
            details = [("Action", "drop column"), ("Column", real)]
        elif st.action == "RENAME_COLUMN":
            real = cn.get(st.old_name.lower())
            if real is None:
                err(f"Unknown column '{st.old_name}' in table '{name}'.{suggest(st.old_name, list(t.columns))}")
            elif st.new_name.lower() in cn and st.new_name.lower() != real.lower():
                err(f"Column '{st.new_name}' already exists")
            finish(errors)
            L = [f"db.table({name!r}, {db_!r}).rename_column({real!r}, {st.new_name!r})",
                 f"return {{'message': \"Column '{real}' renamed to '{st.new_name}'\"}}"]
            details = [("Action", "rename column"), ("Column", f"{real} -> {st.new_name}")]
        else:
            if catalog.get_table(st.new_name, st.table.db) is not None or catalog.get_view(st.new_name, st.table.db):
                err(f"Table '{st.new_name}' already exists")
            finish(errors)
            L = [f"db.rename_table({name!r}, {st.new_name!r}, {db_!r})",
                 f"return {{'message': \"Table '{name}' renamed to '{st.new_name}'\"}}"]
            details = [("Action", "rename table"), ("Table", f"{name} -> {st.new_name}")]
    elif isinstance(st, CreateView):
        if catalog.current is None:
            err("No database selected. Run USE <database> first.")
        elif catalog.get_table(st.name):
            err(f"'{st.name}' is already a table")
        elif catalog.get_view(st.name) and not st.or_replace:
            err(f"View '{st.name}' already exists (use CREATE OR REPLACE VIEW)")
        finish(errors)
        a = analyze(st.query, catalog)
        text = query_to_sql(st.query)
        L = [f"db.add_view({st.name!r}, {text!r}, {st.or_replace})", f"return {{'message': \"View '{st.name}' created\"}}"]
        details = [("Action", "create view"), ("Columns", ", ".join(a.out_names)), ("Query", " ".join(text.split()))]
    elif isinstance(st, DropView):
        if not catalog.get_view(st.name) and not st.if_exists:
            err(f"Unknown view '{st.name}'")
        finish(errors)
        L = [f"dropped = db.drop_view({st.name!r}, None, {st.if_exists})",
             f"return {{'message': \"View '{st.name}' dropped\" if dropped else \"View '{st.name}' does not exist - skipped\"}}"]
        details = [("Action", "drop view"), ("View", st.name)]
    else:
        raise CompileError("Semantic", f"Unsupported statement {type(st).__name__}", None)

    code = ['"""Generated by the SQL-to-Python compiler."""', f"# SQL: {' '.join(sql.split())}", "",
            "def execute(db):"] + [f"    {l}" for l in L] + [""]
    return Compiled(kind, kind in READONLY, details, None, None, [], [], 0, None, (0, 0), "\n".join(code), cols, {}, None)


def _lit_type(v):
    return "bool" if isinstance(v, bool) else "int" if isinstance(v, int) else "float" if isinstance(v, float) else "str"


def compile_create_table(st, sql, catalog, errors):
    def err(msg, node=st):
        errors.append(CompileError("Semantic", msg, getattr(node, "pos", None)))

    ref = st.table
    if ref.db and not catalog.find_db(ref.db):
        err(f"Unknown database '{ref.db}'", ref)
    elif not ref.db and catalog.current is None:
        err("No database selected. Run USE <database> first.", ref)
    elif (catalog.get_table(ref.name, ref.db) or catalog.get_view(ref.name, ref.db)) and not st.if_not_exists:
        err(f"Table '{ref.name}' already exists (use CREATE TABLE IF NOT EXISTS)", ref)
    finish(errors)
    head = ['"""Generated by the SQL-to-Python compiler."""', f"# SQL: {' '.join(sql.split())}", ""]
    msg = f"{{'message': \"Table '{ref.name}' created\" if created else \"Table '{ref.name}' already exists - skipped\"}}"

    if st.query is not None:                                   # CREATE TABLE ... AS SELECT
        a = analyze_nested(st.query, catalog, errors)
        finish(errors)
        oa, log = optimize(a)
        ctx = Ctx()
        prog = build(oa, ctx)
        cg = CodeGen(sql, catalog)
        fname = cg.emit_program(prog)
        used = collect_tables(prog)
        types = {n: (t if t in ("int", "float", "str", "bool") else "str") for n, t in zip(a.out_names, a.out_types)}
        body = [f"tables = db.rows_map({used!r})", f"_rows = {fname}(tables)",
                f"created = db.create_table({ref.name!r}, {types!r}, None, {st.if_not_exists}, {ref.db!r}, _rows)",
                f"return {msg}"]
        program = Program([InsertSelect(ref.name, list(a.out_names), prog)], [])
        details = [("Action", "create table from a query"), ("Table", ref.name),
                   ("Columns", ", ".join(f"{n} {t}" for n, t in types.items()))]
        return Compiled("ddl", False, details, None, None, log, [], ctx.cse_hits, program.listing(),
                        (count_instructions(program), 1), assemble_execute(cg, sql, body), [], used, oa)

    names = {}
    for cd in st.columns:
        if cd.name.lower() in names:
            err(f"Column '{cd.name}' is defined twice", cd)
        names[cd.name.lower()] = cd
        if cd.default is not None and cd.default.value is not None and not assign_ok(base_type(cd.type_name), _lit_type(cd.default.value)):
            err(f"DEFAULT {sql_str(cd.default)} does not match the column type {cd.sql_type}", cd.default)
    pk = []
    for c in st.primary_key:
        if c.lower() not in names:
            err(f"PRIMARY KEY column '{c}' is not defined in the table")
        else:
            pk.append(names[c.lower()].name)
    inline_pk = [cd for cd in st.columns if cd.primary_key]
    if len(inline_pk) > 1 or (inline_pk and pk):
        err("Multiple PRIMARY KEY definitions - use PRIMARY KEY (a, b) for a composite key")
    finish(errors)
    columns, meta = {}, {}
    for cd in st.columns:
        is_pk = cd.primary_key or cd.name in pk
        columns[cd.name] = base_type(cd.type_name)
        meta[cd.name] = dict(sql_type=cd.sql_type, not_null=cd.not_null or is_pk, pk=is_pk, unique=cd.unique,
                             default=cd.default.value if cd.default is not None else None)
    body = [f"created = db.create_table({ref.name!r}, {columns!r},", f"    {meta!r},", f"    {st.if_not_exists}, {ref.db!r})",
            f"return {msg}"]
    code = head + ["def execute(db):"] + [f"    {l}" for l in body] + [""]
    details = [("Action", "create table"), ("Table", ref.name),
               ("Columns", ", ".join(f"{c} {meta[c]['sql_type']}" + (" PK" if meta[c]["pk"] else "") for c in columns))]
    return Compiled("ddl", False, details, None, None, [], [], 0, None, (0, 0), "\n".join(code), [], {}, None)
