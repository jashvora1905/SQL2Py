"""AST node definitions + helpers (SQL un-parser, tree dump)."""
from dataclasses import dataclass, field, fields, is_dataclass
from typing import List, Optional

Pos = tuple


@dataclass
class Node:
    pos: Pos = field(default=(0, 0), compare=False, repr=False, kw_only=True)


# ---------------------------------------------------------------- expressions
@dataclass
class Literal(Node):
    value: object            # int, float, str, bool or None (NULL)


@dataclass
class Column(Node):
    name: str                # after semantic analysis: canonical key ('col' or 'alias.col')
    table: Optional[str] = None
    label: Optional[str] = None   # bare column name (set by semantic analysis)


@dataclass
class Star(Node):
    table: Optional[str] = None


@dataclass
class UnaryOp(Node):
    op: str                  # 'NOT' | '-'
    operand: Node


@dataclass
class BinaryOp(Node):
    op: str                  # + - * / %  ||  = != < <= > >=  AND OR
    left: Node
    right: Node


@dataclass
class FuncCall(Node):
    name: str                # upper-case: COUNT SUM AVG MIN MAX or a scalar function
    args: List[Node] = field(default_factory=list)   # [] for COUNT(*)
    distinct: bool = False


@dataclass
class Case(Node):
    conds: List[Node]
    results: List[Node]
    default: Optional[Node] = None


@dataclass
class Cast(Node):
    expr: Node
    type_name: str


@dataclass
class InList(Node):
    expr: Node
    items: List[Literal]
    negated: bool = False


@dataclass
class Between(Node):
    expr: Node
    low: Node
    high: Node
    negated: bool = False


@dataclass
class Like(Node):
    expr: Node
    pattern: Node
    negated: bool = False


@dataclass
class IsNull(Node):
    expr: Node
    negated: bool = False


@dataclass
class Subquery(Node):
    query: Node
    kind: str = "scalar"     # 'scalar' | 'exists'
    analysis: object = field(default=None, compare=False, repr=False)


@dataclass
class InSubquery(Node):
    expr: Node
    query: Node
    negated: bool = False
    analysis: object = field(default=None, compare=False, repr=False)


# ------------------------------------------------------------ query structure
@dataclass
class SelectItem(Node):
    expr: Node
    alias: Optional[str] = None


@dataclass
class OrderItem(Node):
    expr: Node
    desc: bool = False


@dataclass
class TableRef(Node):
    name: str
    alias: Optional[str] = None
    db: Optional[str] = None


@dataclass
class DerivedTable(Node):
    query: Node
    alias: str = ""


@dataclass
class Join(Node):
    kind: str                # INNER LEFT RIGHT FULL CROSS
    left: Node
    right: Node
    on: Optional[Node] = None
    using: Optional[List[str]] = None


@dataclass
class Query(Node):
    items: List[SelectItem]
    source: Optional[Node] = None
    where: Optional[Node] = None
    group_by: List[Node] = field(default_factory=list)
    having: Optional[Node] = None
    order_by: List[OrderItem] = field(default_factory=list)
    limit: Optional[int] = None
    offset: Optional[int] = None
    distinct: bool = False


@dataclass
class SetQuery(Node):
    op: str                  # UNION INTERSECT EXCEPT
    all: bool
    left: Node
    right: Node
    order_by: List[OrderItem] = field(default_factory=list)
    limit: Optional[int] = None
    offset: Optional[int] = None


@dataclass
class CTE(Node):
    name: str
    query: Node
    columns: Optional[List[str]] = None


@dataclass
class WithQuery(Node):
    ctes: List[CTE]
    body: Node


# ----------------------------------------------------------------- statements
@dataclass
class CreateDatabase(Node):
    name: str
    if_not_exists: bool = False


@dataclass
class DropDatabase(Node):
    name: str
    if_exists: bool = False


@dataclass
class UseDatabase(Node):
    name: str


@dataclass
class ShowDatabases(Node):
    pass


@dataclass
class ShowTables(Node):
    db: Optional[str] = None


@dataclass
class ShowCreate(Node):
    table: TableRef = None


@dataclass
class Describe(Node):
    table: TableRef = None


@dataclass
class Explain(Node):
    stmt: Node = None


@dataclass
class ColumnDef(Node):
    name: str
    type_name: str
    sql_type: str = ""
    not_null: bool = False
    primary_key: bool = False
    unique: bool = False
    default: Optional[Literal] = None


@dataclass
class CreateTable(Node):
    table: TableRef
    columns: List[ColumnDef] = field(default_factory=list)
    primary_key: List[str] = field(default_factory=list)   # table-level PRIMARY KEY (...)
    if_not_exists: bool = False
    query: Optional[Node] = None


@dataclass
class DropTable(Node):
    table: TableRef
    if_exists: bool = False


@dataclass
class TruncateTable(Node):
    table: TableRef


@dataclass
class AlterTable(Node):
    table: TableRef
    action: str = ""         # ADD_COLUMN DROP_COLUMN RENAME_TABLE RENAME_COLUMN
    column: Optional[ColumnDef] = None
    old_name: str = ""
    new_name: str = ""


@dataclass
class CreateView(Node):
    name: str
    query: Node
    or_replace: bool = False


@dataclass
class DropView(Node):
    name: str
    if_exists: bool = False


@dataclass
class Insert(Node):
    table: TableRef
    columns: Optional[List[str]] = None
    rows: List[List[Node]] = field(default_factory=list)
    query: Optional[Node] = None


@dataclass
class Assignment(Node):
    column: str
    expr: Node


@dataclass
class Update(Node):
    table: TableRef
    assignments: List[Assignment] = field(default_factory=list)
    where: Optional[Node] = None


@dataclass
class Delete(Node):
    table: TableRef
    where: Optional[Node] = None


QUERY_TYPES = (Query, SetQuery, WithQuery)
AGGREGATES = {"COUNT", "SUM", "AVG", "MIN", "MAX"}


# -------------------------------------------------------------------- helpers
def one_line(q):
    return " ".join(query_to_sql(q).split())


def sql_str(e):
    """Render an expression back to (normalised) SQL text."""
    if isinstance(e, Literal):
        if e.value is None:
            return "NULL"
        if isinstance(e.value, bool):
            return "TRUE" if e.value else "FALSE"
        if isinstance(e.value, str):
            return "'" + e.value.replace("'", "''") + "'"
        return repr(e.value)
    if isinstance(e, Column):
        return f"{e.table}.{e.name}" if e.table and e.label is None else e.name
    if isinstance(e, Star):
        return f"{e.table}.*" if e.table else "*"
    if isinstance(e, UnaryOp):
        return f"NOT {sql_str(e.operand)}" if e.op == "NOT" else f"-{sql_str(e.operand)}"
    if isinstance(e, BinaryOp):
        return f"({sql_str(e.left)} {e.op} {sql_str(e.right)})"
    if isinstance(e, FuncCall):
        inner = "*" if not e.args else ", ".join(sql_str(a) for a in e.args)
        return f"{e.name}({'DISTINCT ' if e.distinct else ''}{inner})"
    if isinstance(e, Case):
        s = "CASE " + " ".join(f"WHEN {sql_str(c)} THEN {sql_str(r)}" for c, r in zip(e.conds, e.results))
        return s + (f" ELSE {sql_str(e.default)}" if e.default is not None else "") + " END"
    if isinstance(e, Cast):
        return f"CAST({sql_str(e.expr)} AS {e.type_name})"
    if isinstance(e, Subquery):
        body = f"({one_line(e.query)})"
        return f"EXISTS {body}" if e.kind == "exists" else body
    if isinstance(e, InSubquery):
        return f"{sql_str(e.expr)} {'NOT ' if e.negated else ''}IN ({one_line(e.query)})"
    neg = "NOT " if getattr(e, "negated", False) else ""
    if isinstance(e, InList):
        return f"{sql_str(e.expr)} {neg}IN ({', '.join(sql_str(i) for i in e.items)})"
    if isinstance(e, Between):
        return f"{sql_str(e.expr)} {neg}BETWEEN {sql_str(e.low)} AND {sql_str(e.high)}"
    if isinstance(e, Like):
        return f"{sql_str(e.expr)} {neg}LIKE {sql_str(e.pattern)}"
    if isinstance(e, IsNull):
        return f"{sql_str(e.expr)} IS {neg}NULL"
    raise TypeError(f"cannot render {e!r}")


def children(e):
    """Direct sub-expressions of an expression node (subqueries are separate scopes)."""
    if isinstance(e, UnaryOp):
        return [e.operand]
    if isinstance(e, BinaryOp):
        return [e.left, e.right]
    if isinstance(e, FuncCall):
        return list(e.args)
    if isinstance(e, Case):
        out = [x for pair in zip(e.conds, e.results) for x in pair]
        return out + ([e.default] if e.default is not None else [])
    if isinstance(e, Cast):
        return [e.expr]
    if isinstance(e, InList):
        return [e.expr, *e.items]
    if isinstance(e, Between):
        return [e.expr, e.low, e.high]
    if isinstance(e, Like):
        return [e.expr, e.pattern]
    if isinstance(e, IsNull):
        return [e.expr]
    if isinstance(e, InSubquery):
        return [e.expr]
    return []


def walk(e):
    yield e
    for c in children(e):
        yield from walk(c)


def _source_sql(s):
    if s is None:
        return ""
    if isinstance(s, TableRef):
        name = f"{s.db}.{s.name}" if s.db else s.name
        return name + (f" {s.alias}" if s.alias else "")
    if isinstance(s, DerivedTable):
        return f"({one_line(s.query)}) {s.alias}"
    if isinstance(s, Join):
        if s.kind == "CROSS":
            return f"{_source_sql(s.left)} CROSS JOIN {_source_sql(s.right)}"
        cond = f" ON {sql_str(s.on)}" if s.on is not None else (f" USING ({', '.join(s.using)})" if s.using else "")
        return f"{_source_sql(s.left)} {s.kind} JOIN {_source_sql(s.right)}{cond}"
    return str(s)


def _tail(q):
    parts = []
    if q.order_by:
        parts.append("ORDER BY " + ", ".join(sql_str(o.expr) + (" DESC" if o.desc else "") for o in q.order_by))
    if q.limit is not None:
        parts.append(f"LIMIT {q.limit}")
    if q.offset is not None:
        parts.append(f"OFFSET {q.offset}")
    return parts


def query_to_sql(q):
    """Render a Query / SetQuery / WithQuery back to SQL text."""
    if isinstance(q, WithQuery):
        ctes = ", ".join(f"{c.name} AS ({one_line(c.query)})" for c in q.ctes)
        return f"WITH {ctes}\n{query_to_sql(q.body)}"
    if isinstance(q, SetQuery):
        op = q.op + (" ALL" if q.all else "")
        return "\n".join([f"({one_line(q.left)})", op, f"({one_line(q.right)})"] + _tail(q))
    sel = ", ".join(sql_str(i.expr) + (f" AS {i.alias}" if i.alias else "") for i in q.items)
    parts = [f"SELECT {'DISTINCT ' if q.distinct else ''}{sel}"]
    if q.source is not None:
        parts.append(f"FROM {_source_sql(q.source)}")
    if q.where is not None:
        parts.append(f"WHERE {sql_str(q.where)}")
    if q.group_by:
        parts.append("GROUP BY " + ", ".join(sql_str(g) for g in q.group_by))
    if q.having is not None:
        parts.append(f"HAVING {sql_str(q.having)}")
    return "\n".join(parts + _tail(q))


def to_tree(node):
    """JSON-friendly tree: {type, attrs, children:[{field, node}]} (used by the web UI)."""
    attrs, kids = {}, []

    def add(fname, v):
        if isinstance(v, Node):
            kids.append({"field": fname, "node": to_tree(v)})
        elif isinstance(v, list):
            for i, x in enumerate(v):
                add(fname if all(isinstance(y, Node) for y in v) else f"{fname}[{i}]", x)

    for f in fields(node):
        if f.name in ("pos", "analysis"):
            continue
        v = getattr(node, f.name)
        if isinstance(v, (Node, list)):
            add(f.name, v)
        elif v is not None and v != [] or isinstance(node, Literal):
            attrs[f.name] = v
    return {"type": type(node).__name__, "attrs": attrs, "children": kids}


def dump(node, indent=0):
    """Indented tree view of the AST (used by the CLI's --show ast)."""
    t = to_tree(node) if isinstance(node, Node) else node

    def rec(n, ind, field_=None):
        attrs = ", ".join(f"{k}={v!r}" for k, v in n["attrs"].items())
        head = f"{'  ' * ind}{(field_ + ': ') if field_ else ''}{n['type']}" + (f"({attrs})" if attrs else "")
        return head + "\n" + "".join(rec(c["node"], ind + 1, c["field"]) for c in n["children"])
    return rec(t, indent)
