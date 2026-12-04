"""Phase 4 - AST-level optimisation (all rewrites are valid under SQL 3-valued logic).

* constant folding            2 * 1000        -> 2000
* boolean simplification      x AND TRUE      -> x,   x OR TRUE -> TRUE
* double negation             NOT NOT x       -> x
* negation folding            NOT (x IS NULL) -> x IS NOT NULL,  NOT (a < b) -> a >= b
* tautology removal           WHERE 1 = 1     -> (filter dropped)
* single-item IN              x IN (5)        -> x = 5
* CASE simplification         CASE WHEN TRUE THEN a ... -> a   (dead branches dropped)
* the same rules are applied inside JOIN conditions, subqueries, derived tables and CTEs
"""
from dataclasses import replace

from .ast_nodes import (Between, BinaryOp, Case, Cast, FuncCall, InList, InSubquery, IsNull, Like,
                        Literal, OrderItem, SelectItem, Subquery, UnaryOp, sql_str)
from .semantic import SetAnalysis

INVERT = {"=": "!=", "!=": "=", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}
PY_CMP = {"=": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
          "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
PY_ARITH = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b}


def _num(x):
    return isinstance(x, Literal) and isinstance(x.value, (int, float)) and not isinstance(x.value, bool)


class Optimizer:
    def __init__(self):
        self.log = []
        self.depth = 0

    def note(self, rule, before, after):
        self.log.append(f"{'(inside a subquery) ' if self.depth else ''}{rule}: {before}  ->  {after}")

    def is_lit(self, e, value=...):
        return isinstance(e, Literal) and e.value is not None and (value is ... or e.value is value)

    # --------------------------------------------------------------- exprs
    def opt(self, e):
        if isinstance(e, UnaryOp):
            x = self.opt(e.operand)
            if e.op == "-" and _num(x):
                n = Literal(-x.value, pos=e.pos)
                self.note("constant folding", sql_str(UnaryOp("-", x)), sql_str(n))
                return n
            if e.op == "NOT":
                if self.is_lit(x) and isinstance(x.value, bool):
                    n = Literal(not x.value, pos=e.pos)
                    self.note("constant folding", f"NOT {sql_str(x)}", sql_str(n))
                    return n
                if isinstance(x, UnaryOp) and x.op == "NOT":
                    self.note("double negation", f"NOT NOT {sql_str(x.operand)}", sql_str(x.operand))
                    return x.operand
                if isinstance(x, (IsNull, InList, Between, Like, InSubquery)):
                    n = replace(x, negated=not x.negated)
                    self.note("negation folding", f"NOT {sql_str(x)}", sql_str(n))
                    return n
                if isinstance(x, BinaryOp) and x.op in INVERT:
                    n = BinaryOp(INVERT[x.op], x.left, x.right, pos=x.pos)
                    self.note("comparison inversion", f"NOT {sql_str(x)}", sql_str(n))
                    return n
            return UnaryOp(e.op, x, pos=e.pos)

        if isinstance(e, BinaryOp):
            l, r = self.opt(e.left), self.opt(e.right)
            n = BinaryOp(e.op, l, r, pos=e.pos)
            if e.op in ("AND", "OR"):
                return self.opt_logic(n)
            if self.is_lit(l) and self.is_lit(r):
                try:
                    if e.op in PY_ARITH and _num(l) and _num(r):
                        res = Literal(PY_ARITH[e.op](l.value, r.value), pos=e.pos)
                    elif e.op == "/" and _num(l) and _num(r) and r.value != 0:
                        res = Literal(l.value / r.value, pos=e.pos)
                    elif e.op in PY_CMP:
                        res = Literal(PY_CMP[e.op](l.value, r.value), pos=e.pos)
                    else:
                        return n
                    self.note("constant folding", sql_str(n), sql_str(res))
                    return res
                except TypeError:
                    return n
            return n

        if isinstance(e, FuncCall):
            return replace(e, args=[self.opt(a) for a in e.args])
        if isinstance(e, Cast):
            return replace(e, expr=self.opt(e.expr))
        if isinstance(e, Case):
            return self.opt_case(e)
        if isinstance(e, InList):
            x = self.opt(e.expr)
            if len(e.items) == 1:
                n = BinaryOp("!=" if e.negated else "=", x, e.items[0], pos=e.pos)
                self.note("IN simplification", sql_str(e), sql_str(n))
                return n
            return InList(x, e.items, e.negated, pos=e.pos)
        if isinstance(e, Between):
            return Between(self.opt(e.expr), self.opt(e.low), self.opt(e.high), e.negated, pos=e.pos)
        if isinstance(e, Like):
            return Like(self.opt(e.expr), self.opt(e.pattern), e.negated, pos=e.pos)
        if isinstance(e, IsNull):
            return IsNull(self.opt(e.expr), e.negated, pos=e.pos)
        if isinstance(e, Subquery):
            return replace(e, analysis=self.opt_analysis(e.analysis))
        if isinstance(e, InSubquery):
            return replace(e, expr=self.opt(e.expr), analysis=self.opt_analysis(e.analysis))
        return e

    def opt_logic(self, n):
        l, r, op = n.left, n.right, n.op
        ident, absorb = (True, False) if op == "AND" else (False, True)
        for a, b in ((l, r), (r, l)):
            if self.is_lit(a, ident):
                self.note("boolean simplification", sql_str(n), sql_str(b))
                return b
            if self.is_lit(a, absorb):
                res = Literal(absorb, pos=n.pos)
                self.note("boolean simplification", sql_str(n), sql_str(res))
                return res
        if l == r:
            self.note("boolean simplification", sql_str(n), sql_str(l))
            return l
        return n

    def opt_case(self, e):
        conds, results = [], []
        default = self.opt(e.default) if e.default is not None else None
        for c, r in zip(e.conds, e.results):
            c, r = self.opt(c), self.opt(r)
            if isinstance(c, Literal) and c.value is True and not conds:
                self.note("CASE simplification", sql_str(e), sql_str(r))
                return r
            if isinstance(c, Literal) and c.value is True:
                default = r
                break
            if isinstance(c, Literal) and c.value in (False, None):
                self.note("CASE simplification", f"WHEN {sql_str(c)} branch", "(removed)")
                continue
            conds.append(c)
            results.append(r)
        if not conds:
            return default if default is not None else Literal(None, pos=e.pos)
        return Case(conds, results, default, pos=e.pos)

    # ------------------------------------------------------------ analyses
    def opt_analysis(self, a):
        if a is None:
            return None
        self.depth += 1
        try:
            return self._opt_analysis(a)
        finally:
            self.depth -= 1

    def _opt_analysis(self, a):
        if isinstance(a, SetAnalysis):
            return replace(a, left=self._opt_analysis(a.left), right=self._opt_analysis(a.right))
        q = a.query
        where = self.opt(q.where) if q.where is not None else None
        if where is not None and self.is_lit(where, True):
            self.log.append("dead-filter elimination: WHERE TRUE  ->  (filter removed)")
            where = None
        elif where is not None and self.is_lit(where, False):
            self.log.append("note: WHERE is always FALSE, the query returns no rows")
        having = self.opt(q.having) if q.having is not None else None
        if having is not None and self.is_lit(having, True):
            self.log.append("dead-filter elimination: HAVING TRUE  ->  (filter removed)")
            having = None
        items = [SelectItem(self.opt(i.expr), i.alias, pos=i.pos) for i in q.items]
        order = [OrderItem(self.opt(o.expr), o.desc, pos=o.pos) for o in q.order_by]
        joins = [replace(j, on=self.opt(j.on) if j.on is not None else None) for j in a.joins]
        sources = [replace(s, analysis=self._opt_analysis(s.analysis)) if s.analysis is not None else s
                   for s in a.sources]
        nq = replace(q, where=where, having=having, items=items, order_by=order)
        return replace(a, query=nq, joins=joins, sources=sources)


def optimize(analysis):
    """-> (optimised analysis, list of log lines)."""
    o = Optimizer()
    result = o._opt_analysis(analysis)
    return result, o.log
