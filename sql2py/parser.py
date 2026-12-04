"""Phase 2 - Syntax analysis: recursive-descent parser, tokens -> AST.

Query grammar (EBNF; statements are listed in STATEMENTS below)
---------------------------------------------------------------
query_expr := [WITH cte {, cte}] set_expr
cte        := IDENT [( IDENT {, IDENT} )] AS ( query_expr )
set_expr   := intersect { (UNION [ALL] | EXCEPT [ALL]) intersect } [tail]
intersect  := term { INTERSECT [ALL] term }
term       := select | ( query_expr )
select     := SELECT [DISTINCT|ALL] item {, item} [FROM source] [WHERE expr]
              [GROUP BY expr {, expr}] [HAVING expr] [tail]
tail       := [ORDER BY expr [ASC|DESC] {, ...}] [LIMIT n [OFFSET n] | LIMIT n, n] [OFFSET n]
item       := '*' | IDENT '.' '*' | expr [[AS] IDENT]
source     := factor { ',' factor | join_kind JOIN factor (ON expr | USING '(' IDENT {, IDENT} ')') }
factor     := [IDENT '.'] IDENT [[AS] IDENT] | '(' query_expr ')' [AS] IDENT
expr       := or_expr
or_expr    := and_expr {OR and_expr}
and_expr   := not_expr {AND not_expr}
not_expr   := NOT not_expr | predicate
predicate  := additive [ cmp_op additive | IS [NOT] NULL
                       | [NOT] IN '(' (query_expr | literal {, literal}) ')'
                       | [NOT] BETWEEN additive AND additive | [NOT] LIKE additive ]
additive   := term {(+|-|'||') term}
term       := unary {(*|/|%) unary}
unary      := '-' unary | primary
primary    := INT | FLOAT | STRING | NULL | TRUE | FALSE | IDENT ['.' IDENT]
            | IDENT '(' [DISTINCT] ['*' | expr {, expr}] ')'
            | CASE [expr] WHEN expr THEN expr {WHEN ...} [ELSE expr] END
            | CAST '(' expr AS type ')' | EXISTS '(' query_expr ')' | '(' (query_expr | expr) ')'
"""
from dataclasses import replace

from .ast_nodes import (CTE, AlterTable, Assignment, Between, BinaryOp, Case, Cast, Column,
                        ColumnDef, CreateDatabase, CreateTable, CreateView, Delete, Describe,
                        DerivedTable, DropDatabase, DropTable, DropView, Explain, FuncCall,
                        InList, InSubquery, Insert, IsNull, Join, Like, Literal, OrderItem, Query,
                        SelectItem, SetQuery, ShowCreate, ShowDatabases, ShowTables, Star,
                        Subquery, TableRef, TruncateTable, UnaryOp, Update, UseDatabase,
                        WithQuery)
from .errors import CompileError
from .lexer import tokenize
from .table import base_type

CMP_OPS = {"=", "!=", "<>", "<", "<=", ">", ">="}
STATEMENTS = ("SELECT, WITH, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, TRUNCATE, "
              "USE, SHOW, DESCRIBE, EXPLAIN")


class Parser:
    def __init__(self, tokens, source=""):
        self.toks = tokens
        self.i = 0
        self.source = source

    # ------------------------------------------------------------ utilities
    @property
    def cur(self):
        return self.toks[self.i]

    def peek(self, n=1):
        return self.toks[min(self.i + n, len(self.toks) - 1)]

    def advance(self):
        t = self.cur
        self.i += 1
        return t

    def word_of(self, t):
        if t.kind == "KEYWORD" or (t.kind == "IDENT" and not t.quoted):
            return str(t.value).upper()
        return None

    def is_kw(self, *words):
        return self.cur.kind == "KEYWORD" and self.cur.value in words

    def is_word(self, *words, n=0):
        return self.word_of(self.peek(n)) in words

    def is_op(self, *ops):
        return self.cur.kind == "OP" and self.cur.value in ops

    def accept_kw(self, word):
        return self.advance() if self.is_kw(word) else None

    def accept_word(self, word):
        return self.advance() if self.is_word(word) else None

    def error(self, expected, tok=None):
        tok = tok or self.cur
        found = tok.value if tok.kind in ("EOF", "KEYWORD") else repr(tok.value)
        raise CompileError("Syntax", f"Expected {expected} but found {found}", tok.pos)

    def expect_kw(self, word):
        if not self.is_kw(word):
            self.error(word)
        return self.advance()

    def expect_word(self, word):
        if not self.is_word(word):
            self.error(word)
        return self.advance()

    def expect_kind(self, kind, label):
        if self.cur.kind != kind:
            self.error(label)
        return self.advance()

    def ident(self, label="a name"):
        return self.expect_kind("IDENT", label).value

    def at_query_start(self, n=0):
        t = self.peek(n)
        return t.kind == "KEYWORD" and t.value in ("SELECT", "WITH")

    # ---------------------------------------------------------------- script
    def parse_script(self):
        out = []
        while True:
            while self.cur.kind == "SEMI":
                self.advance()
            if self.cur.kind == "EOF":
                break
            start = self.cur.offset
            stmt = self.parse_statement()
            end = self.toks[self.i - 1].end
            if self.cur.kind not in ("SEMI", "EOF"):
                self.error("';' or end of query")
            out.append((stmt, self.source[start:end], start))
        if not out:
            self.error("a statement (" + STATEMENTS + ")")
        return out

    def parse_single(self):
        stmt = self.parse_statement()
        if self.cur.kind == "SEMI":
            self.advance()
        if self.cur.kind != "EOF":
            self.error("end of query")
        return stmt

    # ------------------------------------------------------------ statements
    def parse_statement(self):
        t = self.cur
        if t.kind == "LPAREN" or self.at_query_start():
            return self.parse_query_expr()
        if t.kind == "KEYWORD" and t.value == "DESC":
            return self.parse_describe()
        w = self.word_of(t)
        handlers = {"CREATE": self.parse_create, "DROP": self.parse_drop, "USE": self.parse_use,
                    "SHOW": self.parse_show, "DESCRIBE": self.parse_describe, "EXPLAIN": self.parse_explain,
                    "INSERT": self.parse_insert, "UPDATE": self.parse_update, "DELETE": self.parse_delete,
                    "TRUNCATE": self.parse_truncate, "ALTER": self.parse_alter}
        if w in handlers and t.kind != "KEYWORD":
            return handlers[w]()
        if t.kind == "IDENT":
            raise CompileError("Syntax", f"Unsupported statement '{t.value}'. Supported: {STATEMENTS}", t.pos)
        self.error("a statement (" + STATEMENTS + ")")

    def table_name(self):
        t = self.cur
        name = self.ident("a table name")
        db = None
        if self.cur.kind == "DOT":
            self.advance()
            db, name = name, self.ident("a table name")
        return TableRef(name, None, db, pos=t.pos)

    def if_not_exists(self):
        if self.is_word("IF") and self.peek().kind == "KEYWORD" and self.peek().value == "NOT":
            self.advance(); self.advance()
            self.expect_word("EXISTS")
            return True
        return False

    def if_exists(self):
        if self.is_word("IF") and self.is_word("EXISTS", n=1):
            self.advance(); self.advance()
            return True
        return False

    def parse_type(self):
        t = self.cur
        name = self.ident("a column type").upper()
        if name == "DOUBLE" and self.is_word("PRECISION"):
            self.advance()
        if base_type(name) is None:
            raise CompileError("Syntax", f"Unknown column type '{name}'. Supported: INT, BIGINT, FLOAT, DOUBLE, "
                               "DECIMAL, VARCHAR(n), CHAR(n), TEXT, DATE, DATETIME, BOOLEAN", t.pos)
        shown = name
        if self.cur.kind == "LPAREN":
            self.advance()
            nums = [self.expect_kind("INT", "a number").value]
            while self.cur.kind == "COMMA":
                self.advance()
                nums.append(self.expect_kind("INT", "a number").value)
            self.expect_kind("RPAREN", "')'")
            shown = f"{name}({','.join(map(str, nums))})"
        return name, shown

    def parse_default(self):
        t = self.cur
        if self.is_kw("NULL", "TRUE", "FALSE"):
            self.advance()
            return Literal({"NULL": None, "TRUE": True, "FALSE": False}[t.value], pos=t.pos)
        return self.parse_signed_literal()

    def parse_column_def(self):
        t = self.cur
        name = self.ident("a column name")
        tname, shown = self.parse_type()
        cd = ColumnDef(name, tname, shown, pos=t.pos)
        while self.cur.kind not in ("COMMA", "RPAREN", "EOF", "SEMI"):
            if self.is_kw("NOT"):
                self.advance(); self.expect_kw("NULL")
                cd.not_null = True
            elif self.is_kw("NULL"):
                self.advance()
            elif self.is_word("PRIMARY"):
                self.advance(); self.expect_word("KEY")
                cd.primary_key = True
            elif self.is_word("UNIQUE"):
                self.advance()
                cd.unique = True
            elif self.is_word("DEFAULT"):
                self.advance()
                cd.default = self.parse_default()
            else:
                self.error("a column constraint (NOT NULL, PRIMARY KEY, UNIQUE, DEFAULT) or ','")
        return cd

    def parse_create(self):
        start = self.advance()
        or_replace = False
        if self.is_kw("OR"):
            self.advance(); self.expect_word("REPLACE")
            or_replace = True
        if self.is_word("DATABASE", "SCHEMA"):
            self.advance()
            ine = self.if_not_exists()
            return CreateDatabase(self.ident("a database name"), ine, pos=start.pos)
        if self.is_word("TABLE"):
            self.advance()
            ine = self.if_not_exists()
            ref = self.table_name()
            ct = CreateTable(ref, if_not_exists=ine, pos=start.pos)
            if self.accept_kw("AS"):
                ct.query = self.parse_query_expr()
                return ct
            self.expect_kind("LPAREN", "'(' or AS")
            while True:
                if self.is_word("PRIMARY") and self.is_word("KEY", n=1):
                    self.advance(); self.advance()
                    self.expect_kind("LPAREN", "'('")
                    ct.primary_key.append(self.ident("a column name"))
                    while self.cur.kind == "COMMA":
                        self.advance()
                        ct.primary_key.append(self.ident("a column name"))
                    self.expect_kind("RPAREN", "')'")
                else:
                    ct.columns.append(self.parse_column_def())
                if self.cur.kind == "COMMA":
                    self.advance()
                    continue
                break
            self.expect_kind("RPAREN", "')'")
            return ct
        if self.is_word("VIEW"):
            self.advance()
            name = self.ident("a view name")
            self.expect_kw("AS")
            return CreateView(name, self.parse_query_expr(), or_replace, pos=start.pos)
        if self.is_word("INDEX", "UNIQUE"):
            raise CompileError("Syntax", "CREATE INDEX is not supported (indexes would not change any result here)",
                               self.cur.pos)
        self.error("DATABASE, TABLE or VIEW")

    def parse_drop(self):
        start = self.advance()
        if self.is_word("DATABASE", "SCHEMA"):
            self.advance()
            ie = self.if_exists()
            return DropDatabase(self.ident("a database name"), ie, pos=start.pos)
        if self.is_word("TABLE"):
            self.advance()
            ie = self.if_exists()
            return DropTable(self.table_name(), ie, pos=start.pos)
        if self.is_word("VIEW"):
            self.advance()
            ie = self.if_exists()
            return DropView(self.ident("a view name"), ie, pos=start.pos)
        self.error("DATABASE, TABLE or VIEW")

    def parse_use(self):
        start = self.advance()
        return UseDatabase(self.ident("a database name"), pos=start.pos)

    def parse_show(self):
        start = self.advance()
        if self.is_word("DATABASES", "SCHEMAS"):
            self.advance()
            return ShowDatabases(pos=start.pos)
        if self.is_word("TABLES"):
            self.advance()
            db = None
            if self.is_kw("FROM", "IN"):
                self.advance()
                db = self.ident("a database name")
            return ShowTables(db, pos=start.pos)
        if self.is_word("COLUMNS", "FIELDS"):
            self.advance()
            if not self.is_kw("FROM", "IN"):
                self.error("FROM")
            self.advance()
            return Describe(self.table_name(), pos=start.pos)
        if self.is_word("CREATE"):
            self.advance(); self.expect_word("TABLE")
            return ShowCreate(self.table_name(), pos=start.pos)
        self.error("DATABASES, TABLES, COLUMNS or CREATE TABLE")

    def parse_describe(self):
        start = self.advance()
        return Describe(self.table_name(), pos=start.pos)

    def parse_explain(self):
        start = self.advance()
        return Explain(self.parse_statement(), pos=start.pos)

    def parse_insert(self):
        start = self.advance()
        self.expect_word("INTO")
        ref = self.table_name()
        ins = Insert(ref, pos=start.pos)
        if self.cur.kind == "LPAREN" and not self.at_query_start(1):
            self.advance()
            ins.columns = [self.ident("a column name")]
            while self.cur.kind == "COMMA":
                self.advance()
                ins.columns.append(self.ident("a column name"))
            self.expect_kind("RPAREN", "')'")
        if self.is_word("VALUES"):
            self.advance()
            while True:
                self.expect_kind("LPAREN", "'('")
                row = [self.parse_expr()]
                while self.cur.kind == "COMMA":
                    self.advance()
                    row.append(self.parse_expr())
                self.expect_kind("RPAREN", "')'")
                ins.rows.append(row)
                if self.cur.kind == "COMMA":
                    self.advance()
                    continue
                break
        elif self.cur.kind == "LPAREN" or self.at_query_start():
            ins.query = self.parse_query_expr()
        else:
            self.error("VALUES or a SELECT query")
        return ins

    def parse_update(self):
        start = self.advance()
        up = Update(self.table_name(), pos=start.pos)
        self.expect_word("SET")
        while True:
            t = self.cur
            col = self.ident("a column name")
            if not self.is_op("="):
                self.error("'='")
            self.advance()
            up.assignments.append(Assignment(col, self.parse_expr(), pos=t.pos))
            if self.cur.kind == "COMMA":
                self.advance()
                continue
            break
        if self.accept_kw("WHERE"):
            up.where = self.parse_expr()
        return up

    def parse_delete(self):
        start = self.advance()
        self.expect_kw("FROM")
        d = Delete(self.table_name(), pos=start.pos)
        if self.accept_kw("WHERE"):
            d.where = self.parse_expr()
        return d

    def parse_truncate(self):
        start = self.advance()
        self.accept_word("TABLE")
        return TruncateTable(self.table_name(), pos=start.pos)

    def parse_alter(self):
        start = self.advance()
        self.expect_word("TABLE")
        ref = self.table_name()
        at = AlterTable(ref, pos=start.pos)
        if self.is_word("ADD"):
            self.advance(); self.accept_word("COLUMN")
            at.action, at.column = "ADD_COLUMN", self.parse_column_def()
        elif self.is_word("DROP"):
            self.advance(); self.accept_word("COLUMN")
            at.action, at.old_name = "DROP_COLUMN", self.ident("a column name")
        elif self.is_word("RENAME"):
            self.advance()
            if self.is_word("TO"):
                self.advance()
                at.action, at.new_name = "RENAME_TABLE", self.ident("a table name")
            else:
                self.accept_word("COLUMN")
                at.old_name = self.ident("a column name")
                self.expect_word("TO")
                at.action, at.new_name = "RENAME_COLUMN", self.ident("a column name")
        else:
            self.error("ADD, DROP or RENAME")
        return at

    # --------------------------------------------------------------- queries
    def parse_query_expr(self):
        if self.is_kw("WITH"):
            start = self.advance()
            ctes = []
            while True:
                t = self.cur
                name = self.ident("a CTE name")
                cols = None
                if self.cur.kind == "LPAREN":
                    self.advance()
                    cols = [self.ident("a column name")]
                    while self.cur.kind == "COMMA":
                        self.advance()
                        cols.append(self.ident("a column name"))
                    self.expect_kind("RPAREN", "')'")
                self.expect_kw("AS")
                self.expect_kind("LPAREN", "'('")
                q = self.parse_query_expr()
                self.expect_kind("RPAREN", "')'")
                ctes.append(CTE(name, q, cols, pos=t.pos))
                if self.cur.kind == "COMMA":
                    self.advance()
                    continue
                break
            return WithQuery(ctes, self.parse_set_expr(), pos=start.pos)
        return self.parse_set_expr()

    def parse_set_expr(self):
        left = self.parse_intersect()
        while self.is_kw("UNION", "EXCEPT"):
            t = self.advance()
            allf = bool(self.accept_kw("ALL"))
            left = self.make_set(t, allf, left, self.parse_intersect())
        if isinstance(left, SetQuery) and not (left.order_by or left.limit is not None or left.offset is not None):
            left.order_by, left.limit, left.offset = self.parse_tail()
        return left

    def parse_intersect(self):
        left = self.parse_select_term()
        while self.is_kw("INTERSECT"):
            t = self.advance()
            allf = bool(self.accept_kw("ALL"))
            left = self.make_set(t, allf, left, self.parse_select_term())
        return left

    def make_set(self, tok, allf, left, right):
        sq = SetQuery(tok.value, allf, left, right, pos=tok.pos)
        # ORDER BY / LIMIT written after the last SELECT belong to the whole set operation
        if isinstance(right, Query) and not getattr(right, "_paren", False) and \
                (right.order_by or right.limit is not None or right.offset is not None):
            sq.order_by, sq.limit, sq.offset = right.order_by, right.limit, right.offset
            sq.right = replace(right, order_by=[], limit=None, offset=None)
        return sq

    def parse_select_term(self):
        if self.cur.kind == "LPAREN":
            self.advance()
            q = self.parse_query_expr()
            self.expect_kind("RPAREN", "')'")
            q._paren = True
            return q
        return self.parse_select()

    def parse_tail(self):
        order, limit, offset = [], None, None
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            order.append(self.parse_order())
            while self.cur.kind == "COMMA":
                self.advance()
                order.append(self.parse_order())
        if self.accept_kw("LIMIT"):
            n = self.expect_kind("INT", "an integer after LIMIT").value
            if self.cur.kind == "COMMA":          # LIMIT offset, count
                self.advance()
                offset, limit = n, self.expect_kind("INT", "an integer").value
            else:
                limit = n
        if self.accept_kw("OFFSET"):
            offset = self.expect_kind("INT", "an integer after OFFSET").value
        return order, limit, offset

    def parse_select(self):
        start = self.expect_kw("SELECT")
        distinct = False
        if self.accept_kw("DISTINCT"):
            distinct = True
        else:
            self.accept_kw("ALL")
        items = [self.parse_item()]
        while self.cur.kind == "COMMA":
            self.advance()
            items.append(self.parse_item())
        q = Query(items, distinct=distinct, pos=start.pos)
        if self.accept_kw("FROM"):
            q.source = self.parse_from()
        if self.accept_kw("WHERE"):
            q.where = self.parse_expr()
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            q.group_by.append(self.parse_expr())
            while self.cur.kind == "COMMA":
                self.advance()
                q.group_by.append(self.parse_expr())
        if self.accept_kw("HAVING"):
            q.having = self.parse_expr()
        q.order_by, q.limit, q.offset = self.parse_tail()
        return q

    def parse_item(self):
        t = self.cur
        if self.is_op("*"):
            self.advance()
            return SelectItem(Star(pos=t.pos), pos=t.pos)
        if t.kind == "IDENT" and self.peek().kind == "DOT" and self.peek(2).kind == "OP" and self.peek(2).value == "*":
            self.advance(); self.advance(); self.advance()
            return SelectItem(Star(t.value, pos=t.pos), pos=t.pos)
        e = self.parse_expr()
        alias = None
        if self.accept_kw("AS"):
            alias = self.ident("an alias name")
        elif self.cur.kind == "IDENT":
            alias = self.advance().value
        return SelectItem(e, alias, pos=t.pos)

    def opt_alias(self):
        if self.accept_kw("AS"):
            return self.ident("an alias name")
        if self.cur.kind == "IDENT":
            return self.advance().value
        return None

    def parse_from(self):
        left = self.parse_factor()
        while True:
            if self.cur.kind == "COMMA":
                t = self.advance()
                left = Join("CROSS", left, self.parse_factor(), pos=t.pos)
                continue
            if not self.is_kw("JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS"):
                return left
            t = self.cur
            kind = "INNER"
            if self.is_kw("INNER", "CROSS", "LEFT", "RIGHT", "FULL"):
                kind = self.advance().value
                if kind in ("LEFT", "RIGHT", "FULL"):
                    self.accept_kw("OUTER")
            self.expect_kw("JOIN")
            right = self.parse_factor()
            j = Join(kind, left, right, pos=t.pos)
            if kind != "CROSS":
                if self.accept_kw("ON"):
                    j.on = self.parse_expr()
                elif self.accept_kw("USING"):
                    self.expect_kind("LPAREN", "'('")
                    j.using = [self.ident("a column name")]
                    while self.cur.kind == "COMMA":
                        self.advance()
                        j.using.append(self.ident("a column name"))
                    self.expect_kind("RPAREN", "')'")
                else:
                    self.error("ON or USING")
            left = j

    def parse_factor(self):
        t = self.cur
        if t.kind == "LPAREN":
            self.advance()
            if not (self.at_query_start() or self.cur.kind == "LPAREN"):
                self.error("a subquery (SELECT ...)")
            q = self.parse_query_expr()
            self.expect_kind("RPAREN", "')'")
            alias = self.opt_alias()
            if not alias:
                raise CompileError("Syntax", "A subquery in FROM needs an alias, e.g. (SELECT ...) AS t", t.pos)
            return DerivedTable(q, alias, pos=t.pos)
        ref = self.table_name()
        ref.alias = self.opt_alias()
        return ref

    def parse_order(self):
        pos = self.cur.pos
        e = self.parse_expr()
        desc = False
        if self.accept_kw("DESC"):
            desc = True
        else:
            self.accept_kw("ASC")
        return OrderItem(e, desc, pos=pos)

    # ----------------------------------------------------------- expressions
    def parse_expr(self):
        return self.parse_or()

    def parse_or(self):
        left = self.parse_and()
        while self.is_kw("OR"):
            t = self.advance()
            left = BinaryOp("OR", left, self.parse_and(), pos=t.pos)
        return left

    def parse_and(self):
        left = self.parse_not()
        while self.is_kw("AND"):
            t = self.advance()
            left = BinaryOp("AND", left, self.parse_not(), pos=t.pos)
        return left

    def parse_not(self):
        if self.is_kw("NOT"):
            t = self.advance()
            return UnaryOp("NOT", self.parse_not(), pos=t.pos)
        return self.parse_predicate()

    def parse_predicate(self):
        left = self.parse_additive()
        t = self.cur
        if self.is_op(*CMP_OPS):
            self.advance()
            op = "!=" if t.value == "<>" else t.value
            return BinaryOp(op, left, self.parse_additive(), pos=t.pos)
        if self.is_kw("IS"):
            self.advance()
            neg = bool(self.accept_kw("NOT"))
            self.expect_kw("NULL")
            return IsNull(left, neg, pos=t.pos)
        neg = False
        if self.is_kw("NOT") and self.peek().kind == "KEYWORD" and self.peek().value in ("IN", "BETWEEN", "LIKE"):
            self.advance()
            neg = True
        if self.is_kw("IN"):
            self.advance()
            self.expect_kind("LPAREN", "'('")
            if self.at_query_start() or self.cur.kind == "LPAREN":
                q = self.parse_query_expr()
                self.expect_kind("RPAREN", "')'")
                return InSubquery(left, q, neg, pos=t.pos)
            items = [self.parse_signed_literal()]
            while self.cur.kind == "COMMA":
                self.advance()
                items.append(self.parse_signed_literal())
            self.expect_kind("RPAREN", "')'")
            return InList(left, items, neg, pos=t.pos)
        if self.is_kw("BETWEEN"):
            self.advance()
            low = self.parse_additive()
            self.expect_kw("AND")
            return Between(left, low, self.parse_additive(), neg, pos=t.pos)
        if self.is_kw("LIKE"):
            self.advance()
            return Like(left, self.parse_additive(), neg, pos=t.pos)
        return left

    def parse_signed_literal(self):
        t = self.cur
        sign = 1
        if self.is_op("-"):
            self.advance()
            sign = -1
        t2 = self.cur
        if t2.kind in ("INT", "FLOAT"):
            self.advance()
            return Literal(sign * t2.value, pos=t.pos)
        if sign == 1 and t2.kind == "STRING":
            self.advance()
            return Literal(t2.value, pos=t.pos)
        self.error("a literal value")

    def parse_additive(self):
        left = self.parse_term()
        while self.is_op("+", "-", "||"):
            t = self.advance()
            left = BinaryOp(t.value, left, self.parse_term(), pos=t.pos)
        return left

    def parse_term(self):
        left = self.parse_unary()
        while self.is_op("*", "/", "%"):
            t = self.advance()
            left = BinaryOp(t.value, left, self.parse_unary(), pos=t.pos)
        return left

    def parse_unary(self):
        if self.is_op("-"):
            t = self.advance()
            return UnaryOp("-", self.parse_unary(), pos=t.pos)
        return self.parse_primary()

    def parse_case(self):
        t = self.advance()
        operand = None if self.is_kw("WHEN") else self.parse_expr()
        conds, results = [], []
        while self.accept_kw("WHEN"):
            c = self.parse_expr()
            if operand is not None:
                c = BinaryOp("=", operand, c, pos=c.pos)
            self.expect_kw("THEN")
            conds.append(c)
            results.append(self.parse_expr())
        if not conds:
            self.error("WHEN")
        default = self.parse_expr() if self.accept_kw("ELSE") else None
        self.expect_kw("END")
        return Case(conds, results, default, pos=t.pos)

    def parse_primary(self):
        t = self.cur
        if t.kind in ("INT", "FLOAT", "STRING"):
            self.advance()
            return Literal(t.value, pos=t.pos)
        if t.kind == "KEYWORD":
            if t.value in ("NULL", "TRUE", "FALSE"):
                self.advance()
                return Literal({"NULL": None, "TRUE": True, "FALSE": False}[t.value], pos=t.pos)
            if t.value == "CASE":
                return self.parse_case()
        if t.kind == "IDENT":
            nxt = self.peek()
            if not t.quoted and str(t.value).upper() == "CAST" and nxt.kind == "LPAREN":
                self.advance(); self.advance()
                e = self.parse_expr()
                self.expect_kw("AS")
                tname, _ = self.parse_type()
                self.expect_kind("RPAREN", "')'")
                return Cast(e, tname, pos=t.pos)
            if not t.quoted and str(t.value).upper() == "EXISTS" and nxt.kind == "LPAREN" and self.at_query_start(2):
                self.advance(); self.advance()
                q = self.parse_query_expr()
                self.expect_kind("RPAREN", "')'")
                return Subquery(q, "exists", pos=t.pos)
            self.advance()
            if self.cur.kind == "LPAREN":                    # function call
                self.advance()
                distinct, args = False, []
                if self.is_op("*"):
                    self.advance()
                elif self.cur.kind != "RPAREN":
                    distinct = bool(self.accept_kw("DISTINCT"))
                    args.append(self.parse_expr())
                    while self.cur.kind == "COMMA":
                        self.advance()
                        args.append(self.parse_expr())
                self.expect_kind("RPAREN", "')'")
                return FuncCall(t.value.upper(), args, distinct, pos=t.pos)
            if self.cur.kind == "DOT":
                self.advance()
                col = self.ident("a column name")
                return Column(col, t.value, pos=t.pos)
            return Column(t.value, pos=t.pos)
        if t.kind == "LPAREN":
            self.advance()
            if self.at_query_start():
                q = self.parse_query_expr()
                self.expect_kind("RPAREN", "')'")
                return Subquery(q, "scalar", pos=t.pos)
            e = self.parse_expr()
            self.expect_kind("RPAREN", "')'")
            return e
        self.error("an expression")


def parse(source_or_tokens):
    """Parse ONE statement (an optional trailing ';' is allowed)."""
    if isinstance(source_or_tokens, str):
        return Parser(tokenize(source_or_tokens), source_or_tokens).parse_single()
    return Parser(source_or_tokens).parse_single()


def parse_script(source):
    """Parse several ';'-separated statements -> [(statement, its_sql_text, start_offset), ...]."""
    return Parser(tokenize(source), source).parse_script()
