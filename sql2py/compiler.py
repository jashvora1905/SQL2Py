"""Pipeline driver: SQL text -> tokens -> AST -> semantic check -> optimise -> TAC -> Python -> run."""
from dataclasses import dataclass, field
from typing import List, Optional

from .ast_nodes import dump
from .catalog import Catalog, CatalogError
from .errors import CompileError
from .lexer import tokenize
from .parser import Parser
from .statements import Compiled, compile_statement
from .table import DataError, Table


@dataclass
class Outcome:
    """What running a statement produced: a result set and/or a message."""
    kind: str
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)       # list of dicts
    message: Optional[str] = None
    affected: Optional[int] = None


@dataclass
class Result:
    sql: str
    tokens: list
    ast: object
    compiled: Compiled
    catalog: Catalog

    # --- convenient views on the compiled statement
    @property
    def kind(self):
        return self.compiled.kind

    @property
    def readonly(self):
        return self.compiled.readonly

    @property
    def python_code(self):
        return self.compiled.code

    @property
    def columns(self):
        return self.compiled.columns

    @property
    def opt_log(self):
        return self.compiled.opt_log

    @property
    def cse_hits(self):
        return self.compiled.cse

    @property
    def listing(self):
        return self.compiled.listing

    def execute(self, catalog=None):
        """Run the generated code against the catalog -> Outcome. Raises CompileError('Runtime')."""
        catalog = catalog or self.catalog
        c = self.compiled
        ns = {"__name__": "generated"}
        try:
            exec(compile(c.code, "<generated>", "exec"), ns)
            if c.kind == "select":
                rows = ns["query"](catalog.rows_map(c.tables))
                return Outcome("select", list(c.columns), rows)
            out = ns["execute"](catalog)
        except (DataError, CatalogError) as e:
            raise CompileError("Runtime", str(e)) from e
        except Exception as e:
            raise CompileError("Runtime", f"{type(e).__name__}: {e}") from e
        return Outcome(c.kind, out.get("columns", []), out.get("rows", []), out.get("message"), out.get("affected"))


def as_catalog(tables):
    if isinstance(tables, Catalog):
        return tables
    if isinstance(tables, Table):
        tables = [tables]
    return Catalog.from_tables(tables)


def compile_sql(sql, tables):
    """Compile ONE statement. `tables`: a Catalog, a Table, or a dict / list of Tables.
    Raises CompileError on invalid SQL."""
    catalog = as_catalog(tables)
    tokens = tokenize(sql)                                          # 1. lexical analysis
    stmt = Parser(tokens, sql).parse_single()                       # 2. syntax analysis
    compiled = compile_statement(stmt, sql, catalog)                # 3-6. semantic .. code generation
    return Result(sql, tokens, stmt, compiled, catalog)


@dataclass
class Step:
    """One statement of a script after it was compiled (and possibly executed)."""
    sql: str
    tokens: list
    ast: object
    result: Optional[Result] = None
    outcome: Optional[Outcome] = None
    error: Optional[CompileError] = None
    pending: bool = False          # compiled but not executed (dry run of a statement that changes data)


def run_script(sql, tables, execute=True, dry=False):
    """Compile and run several ';'-separated statements one after another.

    Syntax errors are reported before anything runs; a later error stops the script.
    dry=True compiles everything but only executes read-only statements.
    Returns (steps, script_error) where script_error is a lexical/syntax CompileError or None."""
    catalog = as_catalog(tables)
    tokens = tokenize(sql)
    parsed = Parser(tokens, sql).parse_script()
    steps = []
    for stmt, text, start in parsed:
        toks = [t for t in tokens if start <= t.offset < start + len(text)]
        step = Step(text, toks, stmt)
        steps.append(step)
        try:
            compiled = compile_statement(stmt, text, catalog)
            step.result = Result(text, toks, stmt, compiled, catalog)
            if execute and (compiled.readonly or not dry):
                step.outcome = step.result.execute()
            elif not compiled.readonly:
                step.pending = True
        except CompileError as e:
            step.error = e
            break
    return steps


def format_table(columns, rows):
    cells = [["NULL" if r[c] is None else str(r[c]) for c in columns] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(columns)]
    lines = [" | ".join(c.ljust(w) for c, w in zip(columns, widths)),
             "-+-".join("-" * w for w in widths)]
    lines += [" | ".join(v.ljust(w) for v, w in zip(r, widths)) for r in cells]
    lines.append(f"({len(rows)} row(s))")
    return "\n".join(lines)


def format_outcome(o):
    if o.columns:
        return format_table(o.columns, o.rows)
    return o.message or "OK"


def describe(result, phases=("tokens", "ast", "semantic", "optimize", "tac", "python")):
    """Human-readable report of every phase (used by the CLI and the demo)."""
    c = result.compiled
    out = []
    if "tokens" in phases:
        out.append("== 1. LEXICAL ANALYSIS (tokens) ==")
        out += [f"  {t}" for t in result.tokens]
    if "ast" in phases:
        out.append("\n== 2. SYNTAX ANALYSIS (AST) ==")
        out.append(dump(result.ast).rstrip())
    if "semantic" in phases:
        out.append("\n== 3. SEMANTIC ANALYSIS ==")
        out += [f"  {k:<12}: {v}" for k, v in c.details]
        if c.outputs:
            out.append("  output      : " + ", ".join(f"{n}:{t}" for n, t in c.outputs))
        out.append("  result      : OK - no errors")
    if "optimize" in phases:
        out.append("\n== 4. OPTIMISATION ==")
        out += [f"  {l}" for l in c.opt_log] or ["  (nothing to optimise)"]
        if c.cse:
            out.append(f"  common sub-expression elimination: {c.cse} reuse(s)")
    if "tac" in phases:
        out.append("\n== 5. INTERMEDIATE CODE (three-address code) ==")
        out.append(c.listing or "  (not applicable: this statement runs directly on the catalog)")
    if "python" in phases:
        out.append("\n== 6. GENERATED PYTHON ==")
        out.append(c.code)
    return "\n".join(out)
