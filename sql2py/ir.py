"""Phase 5 - Intermediate code generation: analysed query -> Three-Address Code (TAC).

A program is a pipeline of relational stages (SCAN, JOIN, FILTER, GROUP, HAVING, SORT,
PROJECT, DISTINCT, LIMIT). Every row-level expression inside a stage is lowered to real
three-address instructions    dest = arg1 op arg2    with common sub-expression
elimination (CSE) inside each block. Subqueries become separate programs (S1, S2 ...).
"""
from dataclasses import dataclass, field
from typing import List, Optional

from .ast_nodes import (AGGREGATES, Between, BinaryOp, Case, Cast, Column, FuncCall, InList,
                        InSubquery, IsNull, Like, Literal, OrderItem, Subquery, UnaryOp, sql_str)
from .semantic import SetAnalysis
from .table import base_type


# ------------------------------------------------------------------ operands
@dataclass(frozen=True)
class Operand:
    kind: str            # 'tmp' | 'col' | 'const' | 'sub'
    val: object
    nullable: bool = False

    def __str__(self):
        if self.kind == "const":
            return "NULL" if self.val is None else repr(self.val)
        if self.kind == "sub":
            return f"({self.val})"
        return str(self.val)


@dataclass
class Instr:
    dest: Operand
    op: str
    a: Operand
    b: Optional[Operand] = None
    rest: tuple = ()

    @property
    def operands(self):
        return [self.a] + ([self.b] if self.b is not None else []) + list(self.rest)

    def __str__(self):
        if self.op.startswith("FN:"):
            return f"{self.dest} = {self.op[3:]}({', '.join(map(str, self.operands))})"
        if self.op.startswith("CAST:"):
            return f"{self.dest} = CAST({self.a} AS {self.op[5:]})"
        if self.b is None:
            return f"{self.dest} = {self.op} {self.a}"
        return f"{self.dest} = {self.a} {self.op} {self.b}"


@dataclass
class Block:
    """A straight-line sequence of TAC computing one value per input row."""
    instrs: List[Instr]
    result: Operand
    text: str = ""       # SQL text it came from (for the listing)


# -------------------------------------------------------------------- stages
@dataclass
class SrcRef:
    kind: str                     # 'table' | 'derived' | 'dual'
    key: str                      # key in the `tables` dict (kind == 'table')
    alias: str
    columns: list                 # bare column names
    program: object = None        # nested program (kind == 'derived')
    db: str = ""
    name: str = ""

@dataclass
class Scan:
    src: SrcRef
    prefix: bool = False          # prefix column names with 'alias.' (join queries)

@dataclass
class JoinStage:
    kind: str                     # INNER LEFT RIGHT FULL CROSS
    src: SrcRef
    on: Optional[Block]
    left_keys: list               # canonical keys of everything joined so far
    right_keys: list              # canonical keys of the new source

@dataclass
class Filter:
    block: Block
    kind: str = "FILTER"          # FILTER (rows) or HAVING (groups)

@dataclass
class AggSpec:
    name: str                     # __agg0 ...
    func: str                     # COUNT SUM AVG MIN MAX
    arg: Optional[Block]          # None for COUNT(*)
    text: str
    distinct: bool = False

@dataclass
class Group:
    keys: List[str]
    aggs: List[AggSpec]

@dataclass
class Sort:
    keys: List[tuple]             # (Block, desc)

@dataclass
class Project:
    cols: List[tuple]             # (output name, Block)

@dataclass
class Distinct:
    pass

@dataclass
class Limit:
    n: Optional[int]
    offset: Optional[int] = None

# --- statement stages (INSERT / UPDATE / DELETE)
@dataclass
class InsertValues:
    table: str
    columns: list
    rows: list                    # [[Block, ...], ...]

@dataclass
class InsertSelect:
    table: str
    columns: list
    program: object

@dataclass
class UpdateStage:
    table: str
    assigns: list                 # [(column, Block)]

@dataclass
class DeleteStage:
    table: str


@dataclass
class SubRef:
    program: object
    kind: str                     # 'scalar' | 'exists' | 'in'


@dataclass
class Program:
    stages: list
    out_names: List[str]
    subs: dict = field(default_factory=dict)       # 'S1' -> SubRef

    def listing(self, ind=""):
        out, n = [], 0

        def block(b, pad):
            return [f"{pad}{i}" for i in b.instrs] + [f"{pad}RETURN {b.result}"]

        for st in self.stages:
            if isinstance(st, Scan):
                s = st.src
                label = {"table": f"SCAN {s.name or s.key}" + (f" AS {s.alias}" if s.alias != (s.name or s.key) else ""),
                         "derived": f"SCAN derived table {s.alias}", "dual": "SCAN (one empty row)"}[s.kind]
                out.append(f"{ind}L{n}: {label}")
                if s.program is not None:
                    out.append(f"{ind}      -- derived table {s.alias}:")
                    out += s.program.listing(ind + "          ").split("\n")
            elif isinstance(st, JoinStage):
                s = st.src
                out.append(f"{ind}L{n}: {st.kind} JOIN {s.name or s.alias}" + (f" AS {s.alias}" if s.alias != s.name else ""))
                if st.on is not None:
                    out.append(f"{ind}      ON   -- {st.on.text}")
                    out += block(st.on, ind + "          ")
                if s.program is not None:
                    out.append(f"{ind}      -- derived table {s.alias}:")
                    out += s.program.listing(ind + "          ").split("\n")
            elif isinstance(st, Filter):
                out.append(f"{ind}L{n}: {st.kind}   -- {st.block.text}")
                out += block(st.block, ind + "      ")
            elif isinstance(st, Group):
                keys = ", ".join(st.keys) or "(whole table)"
                out.append(f"{ind}L{n}: GROUP BY {keys}")
                for a in st.aggs:
                    out.append(f"{ind}      {a.name} = {a.text}")
                    if a.arg is not None and a.arg.instrs:
                        out += block(a.arg, ind + "          ")
            elif isinstance(st, Sort):
                out.append(f"{ind}L{n}: SORT")
                for b, desc in st.keys:
                    out.append(f"{ind}      key {'DESC' if desc else 'ASC'}   -- {b.text}")
                    out += block(b, ind + "          ")
            elif isinstance(st, Project):
                out.append(f"{ind}L{n}: PROJECT")
                for name, b in st.cols:
                    out.append(f"{ind}      column {name!r}   -- {b.text}")
                    out += block(b, ind + "          ")
            elif isinstance(st, Distinct):
                out.append(f"{ind}L{n}: DISTINCT")
            elif isinstance(st, Limit):
                out.append(f"{ind}L{n}: LIMIT {st.n if st.n is not None else 'ALL'}" + (f" OFFSET {st.offset}" if st.offset else ""))
            elif isinstance(st, InsertValues):
                out.append(f"{ind}L{n}: INSERT INTO {st.table} ({', '.join(st.columns)})")
                for i, row in enumerate(st.rows):
                    out.append(f"{ind}      row {i + 1}")
                    for b in row:
                        out += block(b, ind + "          ")
            elif isinstance(st, InsertSelect):
                out.append(f"{ind}L{n}: INSERT INTO {st.table} ({', '.join(st.columns)}) FROM query:")
                out += st.program.listing(ind + "          ").split("\n")
            elif isinstance(st, UpdateStage):
                out.append(f"{ind}L{n}: UPDATE {st.table}")
                for col, b in st.assigns:
                    out.append(f"{ind}      SET {col}   -- {b.text}")
                    out += block(b, ind + "          ")
            elif isinstance(st, DeleteStage):
                out.append(f"{ind}L{n}: DELETE FROM {st.table}")
            n += 1
        for name, sub in self.subs.items():
            out.append(f"{ind}{name}: {sub.kind.upper()} SUBQUERY")
            out += sub.program.listing(ind + "      ").split("\n")
        return "\n".join(out)


@dataclass
class SetProgram:
    op: str
    all: bool
    left: object
    right: object
    out_names: List[str]
    order: list
    limit: Optional[int]
    offset: Optional[int]
    subs: dict = field(default_factory=dict)

    def listing(self, ind=""):
        lines = [f"{ind}{self.op}{' ALL' if self.all else ''}   -- combine the two results by column position",
                 f"{ind}  left:"] + self.left.listing(ind + "      ").split("\n")
        lines += [f"{ind}  right:"] + self.right.listing(ind + "      ").split("\n")
        if self.order:
            lines.append(f"{ind}SORT by " + ", ".join(f"{self.out_names[i]} {'DESC' if d else 'ASC'}" for i, d in self.order))
        if self.limit is not None or self.offset:
            lines.append(f"{ind}LIMIT {self.limit if self.limit is not None else 'ALL'}" + (f" OFFSET {self.offset}" if self.offset else ""))
        return "\n".join(lines)


# ----------------------------------------------------------------- generator
class Ctx:
    def __init__(self):
        self.cse_hits = 0


class Builder:
    """Lowers one expression to TAC; the counter is shared so temp names are unique per program."""

    def __init__(self, gen):
        self.gen = gen
        self.instrs = []
        self.memo = {}                 # CSE table: (op, operands) -> dest

    def emit(self, op, a, b=None, nullable=None, rest=()):
        key = (op, a, b, rest)
        if key in self.memo:
            self.gen.ctx.cse_hits += 1
            return self.memo[key]
        if nullable is None:
            nullable = a.nullable or (b is not None and b.nullable) or any(r.nullable for r in rest)
        self.gen.counter += 1
        dest = Operand("tmp", f"t{self.gen.counter}", nullable)
        self.instrs.append(Instr(dest, op, a, b, rest))
        self.memo[key] = dest
        return dest

    def emit_fn(self, op, operands):
        return self.emit(op, operands[0], operands[1] if len(operands) > 1 else None,
                         nullable=True, rest=tuple(operands[2:]))

    def lower(self, e):
        if isinstance(e, Literal):
            return Operand("const", e.value, e.value is None)
        if isinstance(e, Column):
            return Operand("col", e.name, e.name in self.gen.nullable_cols)
        if isinstance(e, UnaryOp):
            x = self.lower(e.operand)
            return self.emit("NOT" if e.op == "NOT" else "NEG", x)
        if isinstance(e, BinaryOp):
            l, r = self.lower(e.left), self.lower(e.right)
            if e.op == "||":
                return self.emit_fn("FN:CONCAT", [l, r])
            return self.emit(e.op, l, r, True if e.op in ("/", "%") else None)
        if isinstance(e, FuncCall):
            return self.emit_fn(f"FN:{e.name}", [self.lower(a) for a in e.args])
        if isinstance(e, Case):
            ops = []
            for c, r in zip(e.conds, e.results):
                ops += [self.lower(c), self.lower(r)]
            if e.default is not None:
                ops.append(self.lower(e.default))
            return self.emit_fn("FN:CASE", ops)
        if isinstance(e, Cast):
            return self.emit(f"CAST:{base_type(e.type_name)}", self.lower(e.expr), nullable=True)
        if isinstance(e, IsNull):
            x = self.lower(e.expr)
            return self.emit("IS NOT NULL" if e.negated else "IS NULL", x, nullable=False)
        if isinstance(e, InList):
            x = self.lower(e.expr)
            items = tuple(i.value for i in e.items)
            return self.emit("NOT IN" if e.negated else "IN", x, Operand("const", items), x.nullable)
        if isinstance(e, Like):
            x, p = self.lower(e.expr), self.lower(e.pattern)
            return self.emit("NOT LIKE" if e.negated else "LIKE", x, p)
        if isinstance(e, Between):
            x, lo, hi = self.lower(e.expr), self.lower(e.low), self.lower(e.high)
            t1, t2 = self.emit(">=", x, lo), self.emit("<=", x, hi)
            res = self.emit("AND", t1, t2)
            return self.emit("NOT", res) if e.negated else res
        if isinstance(e, Subquery):
            return Operand("sub", self.gen.add_sub(e.analysis, e.kind), e.kind == "scalar")
        if isinstance(e, InSubquery):
            x = self.lower(e.expr)
            sub = Operand("sub", self.gen.add_sub(e.analysis, "in"), True)
            return self.emit("NOT IN" if e.negated else "IN", x, sub, True)
        raise TypeError(f"cannot lower {e!r}")


class Generator:
    def __init__(self, nullable_keys, ctx):
        self.counter = 0
        self.ctx = ctx
        self.nullable_cols = set(nullable_keys)
        self.subs = {}

    def add_sub(self, analysis, kind):
        name = f"S{len(self.subs) + 1}"
        self.subs[name] = SubRef(build(analysis, self.ctx), kind)
        return name

    def block(self, e):
        b = Builder(self)
        res = b.lower(e)
        return Block(b.instrs, res, sql_str(e))

    def src_ref(self, s):
        cols = list(s.columns)
        if s.kind == "derived":
            return SrcRef("derived", "", s.alias, cols, build(s.analysis, self.ctx))
        return SrcRef("table", s.key, s.alias, cols, None, s.db, s.name)

    def generate(self, a):
        q = a.query
        srcs = [self.src_ref(s) for s in a.sources]
        stages = []
        if not srcs:
            stages.append(Scan(SrcRef("dual", "", "", [])))
        else:
            stages.append(Scan(srcs[0], a.prefix))
        for j in a.joins:
            keys = lambda ss: [f"{s.alias}.{c}" for s in ss for c in s.columns]
            stages.append(JoinStage(j.kind, srcs[j.index], self.block(j.on) if j.on is not None else None,
                                    keys(a.sources[:j.index]), keys([a.sources[j.index]])))
        if q.where is not None:
            stages.append(Filter(self.block(q.where), "FILTER"))

        sel_exprs = [i.expr for i in q.items]
        having, order = q.having, list(q.order_by)

        if a.is_aggregate:
            aggs, seen = [], {}

            def rewrite(e):
                if isinstance(e, FuncCall) and e.name in AGGREGATES:
                    key = sql_str(e)
                    if key not in seen:
                        name = f"__agg{len(aggs)}"
                        arg = self.block(e.args[0]) if e.args else None
                        aggs.append(AggSpec(name, e.name, arg, key, e.distinct))
                        seen[key] = name
                        if e.name != "COUNT":
                            self.nullable_cols.add(name)
                    return Column(seen[key], label=seen[key])
                return _map(e, rewrite)

            sel_exprs = [rewrite(e) for e in sel_exprs]
            having = rewrite(having) if having is not None else None
            order = [OrderItem(rewrite(o.expr), o.desc) for o in order]
            stages.append(Group([g.name for g in q.group_by], aggs))
            if having is not None:
                stages.append(Filter(self.block(having), "HAVING"))

        if order:
            stages.append(Sort([(self.block(o.expr), o.desc) for o in order]))

        cols = []
        for name, orig, e in zip(a.out_names, [i.expr for i in q.items], sel_exprs):
            b = self.block(e)
            b.text = sql_str(orig)
            cols.append((name, b))
        stages.append(Project(cols))
        if q.distinct:
            stages.append(Distinct())
        if q.limit is not None or q.offset:
            stages.append(Limit(q.limit, q.offset))
        return Program(stages, list(a.out_names), self.subs)


def _map(e, f):
    """Rebuild an expression applying f to its direct children."""
    if isinstance(e, UnaryOp):
        return UnaryOp(e.op, f(e.operand), pos=e.pos)
    if isinstance(e, BinaryOp):
        return BinaryOp(e.op, f(e.left), f(e.right), pos=e.pos)
    if isinstance(e, FuncCall):
        return FuncCall(e.name, [f(a) for a in e.args], e.distinct, pos=e.pos)
    if isinstance(e, Case):
        return Case([f(c) for c in e.conds], [f(r) for r in e.results],
                    f(e.default) if e.default is not None else None, pos=e.pos)
    if isinstance(e, Cast):
        return Cast(f(e.expr), e.type_name, pos=e.pos)
    if isinstance(e, InList):
        return InList(f(e.expr), e.items, e.negated, pos=e.pos)
    if isinstance(e, Between):
        return Between(f(e.expr), f(e.low), f(e.high), e.negated, pos=e.pos)
    if isinstance(e, Like):
        return Like(f(e.expr), f(e.pattern), e.negated, pos=e.pos)
    if isinstance(e, IsNull):
        return IsNull(f(e.expr), e.negated, pos=e.pos)
    if isinstance(e, InSubquery):
        return InSubquery(f(e.expr), e.query, e.negated, e.analysis, pos=e.pos)
    return e


def build(analysis, ctx):
    """Analysis / SetAnalysis -> Program / SetProgram."""
    if isinstance(analysis, SetAnalysis):
        return SetProgram(analysis.op, analysis.all, build(analysis.left, ctx), build(analysis.right, ctx),
                          list(analysis.out_names), analysis.order, analysis.limit, analysis.offset)
    return Generator(analysis.nullable_keys, ctx).generate(analysis)


def generate_ir(analysis):
    """-> (program, number of common sub-expressions reused)."""
    ctx = Ctx()
    prog = build(analysis, ctx)
    return prog, ctx.cse_hits
