"""Phase 3 - Semantic analysis for queries.

* resolves tables / views / CTEs / derived tables and canonicalises column names
* handles JOINs: columns get the canonical key 'alias.column' when several tables are involved
* type-checks every expression (operators, functions, CASE, CAST, subqueries)
* validates aggregate / GROUP BY rules, expands `*`, resolves ORDER BY aliases and ordinals
* analyses nested queries (subqueries, derived tables, CTEs, UNION / INTERSECT / EXCEPT)

The result is an `Analysis` (or `SetAnalysis`) holding a *normalised* query for later phases.
"""
import difflib
from dataclasses import dataclass, field, replace
from typing import List, Optional

from .ast_nodes import (AGGREGATES, Between, BinaryOp, Case, Cast, Column, DerivedTable,
                        FuncCall, InList, InSubquery, IsNull, Join, Like, Literal, OrderItem,
                        Query, SelectItem, SetQuery, Star, Subquery, TableRef, UnaryOp,
                        WithQuery, children, sql_str, walk)
from .errors import CompileError, SemanticErrors
from .table import base_type

NUMERIC = {"int", "float"}
ERR = "error"        # type used after an error, suppresses cascading messages

# name -> (min args, max args or None, argument kinds, result type)
#   kinds: 'str' text, 'num' numeric, 'int' integer, 'any'.   result: a type, 'same' (type of arg 1) or 'unify'
FUNCTIONS = {
    "UPPER": (1, 1, ["str"], "str"), "LOWER": (1, 1, ["str"], "str"),
    "TRIM": (1, 1, ["str"], "str"), "LTRIM": (1, 1, ["str"], "str"), "RTRIM": (1, 1, ["str"], "str"),
    "LENGTH": (1, 1, ["str"], "int"), "LEN": (1, 1, ["str"], "int"),
    "SUBSTR": (2, 3, ["str", "int", "int"], "str"), "SUBSTRING": (2, 3, ["str", "int", "int"], "str"),
    "REPLACE": (3, 3, ["str", "str", "str"], "str"),
    "CONCAT": (1, None, ["any"], "str"),
    "ABS": (1, 1, ["num"], "same"), "SIGN": (1, 1, ["num"], "int"),
    "ROUND": (1, 2, ["num", "int"], "round"),
    "CEIL": (1, 1, ["num"], "int"), "CEILING": (1, 1, ["num"], "int"), "FLOOR": (1, 1, ["num"], "int"),
    "SQRT": (1, 1, ["num"], "float"), "POWER": (2, 2, ["num", "num"], "float"), "POW": (2, 2, ["num", "num"], "float"),
    "MOD": (2, 2, ["num", "num"], "unify"),
    "COALESCE": (1, None, ["any"], "unify"), "IFNULL": (2, 2, ["any", "any"], "unify"),
    "NULLIF": (2, 2, ["any", "any"], "same"),
}
FUNCTION_ALIASES = {"LEN": "LENGTH", "SUBSTRING": "SUBSTR", "CEILING": "CEIL", "POW": "POWER", "IFNULL": "COALESCE"}


@dataclass
class SrcInfo:
    alias: str
    columns: dict                  # bare column -> type
    nullable: set                  # bare columns that may be NULL
    kind: str                      # 'table' | 'derived' | 'dual'
    key: str = ""                  # key in the generated code's `tables` dict
    db: str = ""
    name: str = ""
    analysis: object = None        # nested Analysis for derived tables / views / CTEs
    force_nullable: bool = False   # right side of a LEFT JOIN, etc.


@dataclass
class JoinInfo:
    kind: str                      # INNER LEFT RIGHT FULL CROSS
    index: int                     # index (into sources) of the right-hand source
    on: Optional[object] = None


@dataclass
class Analysis:
    query: Query                   # normalised query (no '*', canonical column names)
    sources: List[SrcInfo]
    joins: List[JoinInfo]
    is_aggregate: bool
    out_names: List[str]
    out_types: List[str]
    nullable_keys: set
    prefix: bool
    warnings: List[str] = field(default_factory=list)


@dataclass
class SetAnalysis:
    op: str
    all: bool
    left: object
    right: object
    out_names: List[str]
    out_types: List[str]
    order: list                    # [(output column index, desc)]
    limit: Optional[int]
    offset: Optional[int]


def compatible(a, b):
    if ERR in (a, b) or "null" in (a, b):
        return True
    return a == b or (a in NUMERIC and b in NUMERIC)


def unify(types):
    ts = [t for t in types if t not in ("null",)]
    if not ts:
        return "null"
    if ERR in ts:
        return ERR
    if len(set(ts)) == 1:
        return ts[0]
    if set(ts) <= NUMERIC:
        return "float"
    return "str"


def suggest(name, options):
    m = difflib.get_close_matches(name.lower(), [o.lower() for o in options], n=1, cutoff=0.6)
    if not m:
        return ""
    return f" Did you mean '{next(o for o in options if o.lower() == m[0])}'?"


class Analyzer:
    def __init__(self, catalog, ctes=None, errors=None, depth=0):
        self.cat = catalog
        self.ctes = ctes or {}
        self.errors = errors if errors is not None else []
        self.warnings = []
        self.depth = depth
        self.srcs, self.prefix, self.visible = [], False, 0
        self.aliases = {}
        self.using = set()      # column names joined with USING (they are not ambiguous)

    def err(self, msg, node):
        self.errors.append(CompileError("Semantic", msg, getattr(node, "pos", None)))

    def child(self, ctes=None):
        return Analyzer(self.cat, self.ctes if ctes is None else ctes, self.errors, self.depth + 1)

    # =================================================================== queries
    def analyze_query(self, q):
        if self.depth > 25:
            self.err("Queries are nested too deeply (possible recursive view)", q)
            return None
        if isinstance(q, WithQuery):
            ctes = dict(self.ctes)
            for c in q.ctes:
                a = Analyzer(self.cat, ctes, self.errors, self.depth + 1).analyze_query(c.query)
                if a is None:
                    return None
                if c.columns:
                    if len(c.columns) != len(a.out_names):
                        self.err(f"CTE '{c.name}' declares {len(c.columns)} columns but its query returns {len(a.out_names)}", c)
                    else:
                        a = self.rename_outputs(a, c.columns)
                ctes[c.name.lower()] = a
            return Analyzer(self.cat, ctes, self.errors, self.depth + 1).analyze_query(q.body)
        if isinstance(q, SetQuery):
            return self.analyze_set(q)
        return self.analyze_select(q)

    def rename_outputs(self, a, names):
        """Give a nested analysis new output column names (used for CTE column lists)."""
        if isinstance(a, SetAnalysis):
            return replace(a, out_names=list(names))
        items = [SelectItem(i.expr, n, pos=i.pos) for i, n in zip(a.query.items, names)]
        return replace(a, query=replace(a.query, items=items), out_names=list(names))

    # ----------------------------------------------------------- set operations
    def analyze_set(self, q):
        left = self.child().analyze_query(q.left)
        right = self.child().analyze_query(q.right)
        if left is None or right is None:
            return None
        if len(left.out_names) != len(right.out_names):
            self.err(f"{q.op} needs the same number of columns on both sides "
                     f"({len(left.out_names)} vs {len(right.out_names)})", q)
            return None
        types = []
        for i, (a, b) in enumerate(zip(left.out_types, right.out_types)):
            if not compatible(a, b):
                self.err(f"{q.op} column {i + 1} has incompatible types {a} and {b}", q)
            types.append(unify([a, b]))
        names = list(left.out_names)
        order = []
        for o in q.order_by:
            e = o.expr
            if isinstance(e, Literal) and isinstance(e.value, int) and not isinstance(e.value, bool):
                if not 1 <= e.value <= len(names):
                    self.err(f"ORDER BY position {e.value} is out of range (1..{len(names)})", e)
                    continue
                order.append((e.value - 1, o.desc))
            elif isinstance(e, Column) and e.table is None and e.name.lower() in [n.lower() for n in names]:
                order.append(([n.lower() for n in names].index(e.name.lower()), o.desc))
            else:
                self.err(f"ORDER BY on {q.op} can only use output column names or positions", e)
        return SetAnalysis(q.op, q.all, left, right, names, types, order, q.limit, q.offset)

    # ------------------------------------------------------------------ sources
    def flatten(self, node, out):
        """Left-deep join tree -> (sources, joins)."""
        if isinstance(node, Join):
            self.flatten(node.left, out)
            right_idx = len(out[0])
            self.add_source(node.right, out)
            out[1].append((node, right_idx))
        else:
            self.add_source(node, out)

    def add_source(self, node, out):
        s = self.make_source(node)
        if s is None:
            out[2] = False
            return
        if any(x.alias.lower() == s.alias.lower() for x in out[0]):
            self.err(f"Duplicate table alias '{s.alias}'; give each table in FROM its own alias", node)
        out[0].append(s)

    def derived_source(self, alias, analysis):
        return SrcInfo(alias, dict(zip(analysis.out_names, analysis.out_types)),
                       set(analysis.out_names), "derived", analysis=analysis)

    def make_source(self, node):
        if isinstance(node, DerivedTable):
            a = self.child(ctes=self.ctes).analyze_query(node.query)
            return self.derived_source(node.alias, a) if a else None
        ref = node
        alias = ref.alias or ref.name
        if not ref.db:
            cte = self.ctes.get(ref.name.lower())
            if cte is not None:
                return self.derived_source(alias, cte)
            view = self.cat.get_view(ref.name)
            if view:
                from .parser import parse
                a = Analyzer(self.cat, {}, self.errors, self.depth + 1).analyze_query(parse(view))
                return self.derived_source(alias, a) if a else None
        if ref.db and not self.cat.find_db(ref.db):
            self.err(f"Unknown database '{ref.db}'. Available: {', '.join(self.cat.database_names()) or 'none'}", ref)
            return None
        if not ref.db and self.cat.current is None:
            self.err("No database selected. Run USE <database> first.", ref)
            return None
        t = self.cat.get_table(ref.name, ref.db)
        if t is None:
            names = self.cat.table_names(ref.db) + list(self.ctes)
            self.err(f"Unknown table '{ref.name}'.{suggest(ref.name, names)} "
                     f"Available tables: {', '.join(names) or 'none'}", ref)
            return None
        db, name, key = self.cat.location(ref.name, ref.db)
        return SrcInfo(alias, dict(t.columns), set(t.nullable), "table", key, db, name)

    def keyof(self, s, col):
        return f"{s.alias}.{col}" if self.prefix else col

    def lookup(self, name, qualifier, node):
        srcs = self.srcs[:self.visible]
        if qualifier:
            s = next((x for x in srcs if x.alias.lower() == qualifier.lower()), None)
            if s is None:
                self.err(f"Unknown table or alias '{qualifier}'.{suggest(qualifier, [x.alias for x in srcs])}", node)
                return None
            col = next((c for c in s.columns if c.lower() == name.lower()), None)
            if col is None:
                self.err(f"Unknown column '{qualifier}.{name}'.{suggest(name, list(s.columns))}", node)
                return None
            return s, col
        found = [(s, c) for s in srcs for c in s.columns if c.lower() == name.lower()]
        if not found:
            allcols = [c for s in srcs for c in s.columns]
            where = f"in table '{srcs[0].alias}'" if len(srcs) == 1 else "in any table of the FROM clause"
            if not srcs:
                where = self.no_from_msg
            msg = f"Unknown column '{name}' {where}.{suggest(name, allcols)}"
            if self.outer_hint and not found:
                msg += " (subqueries cannot refer to columns of the outer query)"
            self.err(msg, node)
            return None
        if len(found) > 1 and name.lower() in self.using:
            return found[0]
        if len(found) > 1:
            where = ", ".join(s.alias for s, _ in found)
            self.err(f"Column '{name}' is ambiguous (found in {where}); write it as alias.{name}", node)
            return None
        return found[0]

    no_from_msg = "(the query has no FROM clause)"
    outer_hint = False   # set for subquery analysers: they cannot see the outer query's columns

    # ------------------------------------------------------------------- SELECT
    def analyze_select(self, q):
        out = [[], [], True]
        if q.source is not None:
            self.flatten(q.source, out)
        sources, join_nodes, ok = out
        if not ok:
            return None
        self.srcs = sources
        self.prefix = len(sources) > 1
        self.visible = len(sources)

        # ---- JOIN conditions
        joins = []
        for node, idx in join_nodes:
            on = None
            self.visible = idx + 1
            if node.using:
                conds = []
                self.using.update(c.lower() for c in node.using)
                for col in node.using:
                    left = next((s for s in sources[:idx] if any(c.lower() == col.lower() for c in s.columns)), None)
                    right = sources[idx]
                    if left is None or not any(c.lower() == col.lower() for c in right.columns):
                        self.err(f"USING column '{col}' must exist in both tables", node)
                        continue
                    conds.append(BinaryOp("=", Column(col, left.alias, pos=node.pos), Column(col, right.alias, pos=node.pos), pos=node.pos))
                on = conds[0] if conds else None
                for c in conds[1:]:
                    on = BinaryOp("AND", on, c, pos=node.pos)
            else:
                on = node.on
            if on is not None:
                on, t = self.expr(on, allow_agg=False, clause="JOIN ... ON")
                if t not in ("bool", "null", ERR):
                    self.err(f"JOIN condition must be boolean, got {t}", node.on)
            joins.append(JoinInfo(node.kind, idx, on))
        self.visible = len(sources)
        for j in joins:
            if j.kind in ("LEFT", "FULL"):
                sources[j.index].force_nullable = True
            if j.kind in ("RIGHT", "FULL"):
                for s in sources[:j.index]:
                    s.force_nullable = True

        # ---- SELECT list (expand '*')
        items, star_dups = [], {}
        for it in q.items:
            if isinstance(it.expr, Star):
                targets = sources
                if it.expr.table:
                    targets = [s for s in sources if s.alias.lower() == it.expr.table.lower()]
                    if not targets:
                        self.err(f"Unknown table or alias '{it.expr.table}' in '{it.expr.table}.*'", it)
                if not sources:
                    self.err("SELECT * needs a FROM clause", it)
                for s in targets:
                    for c in s.columns:
                        items.append(SelectItem(Column(self.keyof(s, c), s.alias, c, pos=it.pos), None, pos=it.pos))
            else:
                items.append(it)
        sel, sel_types = [], []
        for it in items:
            if isinstance(it.expr, Column) and it.expr.label is not None:   # already resolved (from '*')
                s = next(x for x in sources if x.alias == it.expr.table)
                e, t = it.expr, s.columns[it.expr.label]
            else:
                e, t = self.expr(it.expr, allow_agg=True)
            sel.append(SelectItem(e, it.alias, pos=it.pos))
            sel_types.append(t)

        # ---- output names (same bare name from different tables -> shown as alias.column)
        bare = {}
        for it in sel:
            if isinstance(it.expr, Column) and it.alias is None:
                bare[(it.expr.label or it.expr.name).lower()] = bare.get((it.expr.label or it.expr.name).lower(), 0) + 1
        out_names, seen = [], {}
        for i, s in enumerate(sel):
            if s.alias:
                name = s.alias
            elif isinstance(s.expr, Column):
                name = s.expr.label or s.expr.name
                if bare.get(name.lower(), 0) > 1:
                    name = s.expr.name
            else:
                name = sql_str(s.expr)
            if name.lower() in seen:
                self.err(f"Duplicate output column '{name}'; give one of them an alias with AS", s)
            seen[name.lower()] = i
            out_names.append(name)
        self.aliases = {s_.alias.lower(): s_.expr for s_ in sel if s_.alias}

        # ---- WHERE
        where = None
        if q.where is not None:
            where, t = self.expr(q.where, allow_agg=False, clause="WHERE")
            if t not in ("bool", "null", ERR):
                self.err(f"WHERE condition must be boolean, got {t}", q.where)

        # ---- GROUP BY (plain columns only)
        group = []
        for g in q.group_by:
            e, _ = self.expr(g, allow_agg=False, clause="GROUP BY")
            if not isinstance(e, Column):
                self.err("GROUP BY supports plain column names only", g)
            group.append(e)

        def has_agg(e):
            return any(isinstance(n, FuncCall) and n.name in AGGREGATES for n in walk(e))

        having = None
        if q.having is not None:
            having, t = self.expr(q.having, allow_agg=True, clause="HAVING")
            if t not in ("bool", "null", ERR):
                self.err(f"HAVING condition must be boolean, got {t}", q.having)

        # ---- ORDER BY (alias / ordinal / expression)
        order = []
        for o in q.order_by:
            e = o.expr
            if isinstance(e, Literal) and isinstance(e.value, int) and not isinstance(e.value, bool):
                if not 1 <= e.value <= len(sel):
                    self.err(f"ORDER BY position {e.value} is out of range (1..{len(sel)})", e)
                    continue
                order.append(OrderItem(sel[e.value - 1].expr, o.desc, pos=o.pos))
            elif isinstance(e, Column) and e.table is None and e.name.lower() in seen:
                order.append(OrderItem(sel[seen[e.name.lower()]].expr, o.desc, pos=o.pos))
            else:
                ne, _ = self.expr(e, allow_agg=True, clause="ORDER BY")
                order.append(OrderItem(ne, o.desc, pos=o.pos))

        is_agg = bool(group) or any(has_agg(s.expr) for s in sel) \
            or (having is not None and has_agg(having)) or any(has_agg(o.expr) for o in order)
        if having is not None and not is_agg:
            self.err("HAVING requires GROUP BY or an aggregate function", q.having)

        if is_agg:
            gset = {g.name for g in group if isinstance(g, Column)}
            for s in sel:
                self.check_grouped(s.expr, gset, "SELECT")
            if having is not None:
                self.check_grouped(having, gset, "HAVING")
            for o in order:
                self.check_grouped(o.expr, gset, "ORDER BY")

        nullable_keys = set()
        for s in sources:
            for c in s.columns:
                if c in s.nullable or s.force_nullable:
                    nullable_keys.add(self.keyof(s, c))

        nq = replace(q, items=sel, where=where, group_by=group, having=having, order_by=order)
        return Analysis(nq, sources, joins, is_agg, out_names, sel_types, nullable_keys, self.prefix, self.warnings)

    # ------------------------------------------------------- grouped-query check
    def check_grouped(self, e, gset, clause):
        if isinstance(e, FuncCall) and e.name in AGGREGATES:
            return
        if isinstance(e, Column):
            if e.name not in gset:
                self.err(f"Column '{e.name}' in {clause} must appear in GROUP BY "
                         f"or be used inside an aggregate function", e)
            return
        for c in children(e):
            self.check_grouped(c, gset, clause)

    # ------------------------------------------------------------- expressions
    def expr(self, e, allow_agg, clause="expression", in_agg=False):
        """Return (canonicalised_expr, type)."""
        rec = lambda x: self.expr(x, allow_agg, clause, in_agg)

        if isinstance(e, Literal):
            v = e.value
            t = ("null" if v is None else "bool" if isinstance(v, bool) else
                 "int" if isinstance(v, int) else "float" if isinstance(v, float) else "str")
            return e, t

        if isinstance(e, Column):
            if clause == "HAVING" and e.table is None and e.name.lower() in self.aliases \
                    and not any(c.lower() == e.name.lower() for s in self.srcs for c in s.columns):
                return self.expr(self.aliases[e.name.lower()], allow_agg, clause, in_agg)
            r = self.lookup(e.name, e.table, e)
            if r is None:
                return e, ERR
            s, col = r
            return Column(self.keyof(s, col), s.alias, col, pos=e.pos), s.columns[col]

        if isinstance(e, UnaryOp):
            x, t = rec(e.operand)
            if e.op == "NOT":
                if t not in ("bool", "null", ERR):
                    self.err(f"NOT needs a boolean operand, got {t}", e)
                return UnaryOp("NOT", x, pos=e.pos), "bool"
            if t not in NUMERIC | {"null", ERR}:
                self.err(f"Unary '-' needs a numeric operand, got {t}", e)
            return UnaryOp("-", x, pos=e.pos), t if t in NUMERIC else ERR

        if isinstance(e, BinaryOp):
            l, lt = rec(e.left)
            r, rt = rec(e.right)
            n = BinaryOp(e.op, l, r, pos=e.pos)
            if e.op in ("AND", "OR"):
                for side, t in ((e.left, lt), (e.right, rt)):
                    if t not in ("bool", "null", ERR):
                        self.err(f"{e.op} needs boolean operands, got {t}", side)
                return n, "bool"
            if e.op in ("=", "!=", "<", "<=", ">", ">="):
                if not compatible(lt, rt):
                    self.err(f"Cannot compare {lt} with {rt} using '{e.op}'", e)
                return n, "bool"
            if e.op == "||":
                return n, "str"
            ok = True
            for side, t in ((e.left, lt), (e.right, rt)):
                if t not in NUMERIC | {"null", ERR}:
                    self.err(f"Operator '{e.op}' needs numeric operands, got {t}", side)
                    ok = False
            if not ok or ERR in (lt, rt):
                return n, ERR
            if e.op == "/":
                return n, "float"
            return n, "float" if "float" in (lt, rt) else "int"

        if isinstance(e, FuncCall):
            return self.func(e, allow_agg, clause, in_agg)

        if isinstance(e, Case):
            conds, results, rts = [], [], []
            for c, r in zip(e.conds, e.results):
                nc, ct = rec(c)
                if ct not in ("bool", "null", ERR):
                    self.err(f"CASE WHEN condition must be boolean, got {ct}", c)
                nr, rt = rec(r)
                conds.append(nc); results.append(nr); rts.append(rt)
            default = None
            if e.default is not None:
                default, dt = rec(e.default)
                rts.append(dt)
            for t in rts[1:]:
                if not compatible(rts[0], t) and rts[0] != "null":
                    self.err(f"CASE branches have incompatible types {rts[0]} and {t}", e)
                    break
            return Case(conds, results, default, pos=e.pos), unify(rts)

        if isinstance(e, Cast):
            x, _ = rec(e.expr)
            tgt = base_type(e.type_name)
            if tgt is None:
                self.err(f"Cannot CAST to unknown type '{e.type_name}'", e)
                return e, ERR
            return Cast(x, e.type_name, pos=e.pos), tgt

        if isinstance(e, InList):
            x, xt = rec(e.expr)
            for it in e.items:
                _, it_t = rec(it)
                if not compatible(xt, it_t):
                    self.err(f"IN list item of type {it_t} is incompatible with {xt}", it)
            return InList(x, e.items, e.negated, pos=e.pos), "bool"

        if isinstance(e, Between):
            x, xt = rec(e.expr)
            lo, lt = rec(e.low)
            hi, ht = rec(e.high)
            for t, node in ((lt, e.low), (ht, e.high)):
                if not compatible(xt, t):
                    self.err(f"BETWEEN bound of type {t} is incompatible with {xt}", node)
            return Between(x, lo, hi, e.negated, pos=e.pos), "bool"

        if isinstance(e, Like):
            x, xt = rec(e.expr)
            p, pt = rec(e.pattern)
            for t, node in ((xt, e.expr), (pt, e.pattern)):
                if t not in ("str", "null", ERR):
                    self.err(f"LIKE needs text operands, got {t}", node)
            return Like(x, p, e.negated, pos=e.pos), "bool"

        if isinstance(e, IsNull):
            x, _ = rec(e.expr)
            return IsNull(x, e.negated, pos=e.pos), "bool"

        if isinstance(e, Subquery):
            c = self.child(); c.outer_hint = True
            sub = c.analyze_query(e.query)
            if sub is None:
                return e, ERR
            if e.kind == "exists":
                return Subquery(e.query, "exists", sub, pos=e.pos), "bool"
            if len(sub.out_names) != 1:
                self.err(f"A scalar subquery must return exactly one column (it returns {len(sub.out_names)})", e)
                return e, ERR
            return Subquery(e.query, "scalar", sub, pos=e.pos), sub.out_types[0]

        if isinstance(e, InSubquery):
            x, xt = rec(e.expr)
            c = self.child(); c.outer_hint = True
            sub = c.analyze_query(e.query)
            if sub is None:
                return e, "bool"
            if len(sub.out_names) != 1:
                self.err(f"IN (subquery) must return exactly one column (it returns {len(sub.out_names)})", e)
            elif not compatible(xt, sub.out_types[0]):
                self.err(f"Cannot compare {xt} with {sub.out_types[0]} in IN (subquery)", e)
            return InSubquery(x, e.query, e.negated, sub, pos=e.pos), "bool"

        if isinstance(e, Star):
            self.err("'*' is only allowed in the SELECT list or in COUNT(*)", e)
            return e, ERR
        raise TypeError(f"unhandled node {e!r}")

    def func(self, e, allow_agg, clause, in_agg):
        name = e.name
        if name in AGGREGATES:
            if not allow_agg:
                self.err(f"Aggregate function {name} is not allowed in {clause}", e)
            if in_agg:
                self.err("Aggregate functions cannot be nested", e)
            if not e.args:
                if name != "COUNT":
                    self.err(f"{name}(*) is not valid; only COUNT(*) accepts '*'", e)
                return e, "int"
            if len(e.args) > 1:
                self.err(f"{name} takes exactly one argument", e)
            a, at = self.expr(e.args[0], allow_agg, clause, in_agg=True)
            n = FuncCall(name, [a], e.distinct, pos=e.pos)
            if name == "COUNT":
                return n, "int"
            if name in ("SUM", "AVG"):
                if at not in NUMERIC | {ERR, "null"}:
                    self.err(f"{name} needs a numeric argument, got {at}", e.args[0])
                    return n, ERR
                return n, "float" if name == "AVG" else at
            return n, at

        spec = FUNCTIONS.get(name)
        if spec is None:
            known = sorted(AGGREGATES | set(FUNCTIONS))
            self.err(f"Unknown function '{name}'.{suggest(name, known)} Supported: {', '.join(known)}", e)
            return e, ERR
        if e.distinct:
            self.err(f"DISTINCT is only allowed inside aggregate functions", e)
        lo, hi, kinds, result = spec
        n = len(e.args)
        if n < lo or (hi is not None and n > hi):
            want = f"{lo}" if lo == hi else f"{lo} to {hi}" if hi else f"at least {lo}"
            self.err(f"{name} takes {want} argument(s), got {n}", e)
            return e, ERR
        args, types = [], []
        for i, a in enumerate(e.args):
            na, t = self.expr(a, allow_agg, clause, in_agg)
            kind = kinds[min(i, len(kinds) - 1)]
            ok = {"str": t in ("str", "null", ERR), "num": t in NUMERIC | {"null", ERR},
                  "int": t in ("int", "null", ERR), "any": True}[kind]
            if not ok:
                label = {"str": "text", "num": "a number", "int": "an integer"}[kind]
                self.err(f"Argument {i + 1} of {name} must be {label}, got {t}", a)
            args.append(na)
            types.append(t)
        canon = FUNCTION_ALIASES.get(name, name)
        node = FuncCall(canon, args, False, pos=e.pos)
        if result == "same":
            rt = types[0] if types[0] in NUMERIC | {"str", "bool", "null"} else ERR
        elif result == "unify":
            if canon == "COALESCE" or canon == "MOD":
                rt = unify(types)
        elif result == "round":
            rt = "int" if n == 1 and types[0] == "int" else "float"
        else:
            rt = result
        if result == "unify" and ERR in types:
            rt = ERR
        return node, rt


# ----------------------------------------------------------------- public API
def analyze(query, catalog):
    """Analyse one SELECT-like statement; raises SemanticErrors if anything is wrong."""
    if not hasattr(catalog, "get_table"):                 # a plain dict of tables
        from .catalog import Catalog
        catalog = Catalog.from_tables(catalog)
    an = Analyzer(catalog)
    result = an.analyze_query(query)
    if an.errors or result is None:
        raise SemanticErrors(an.errors or [CompileError("Semantic", "Invalid query", None)])
    return result
