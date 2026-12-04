"""Phase 6 - Target code generation: TAC program -> executable Python source.

A SELECT compiles to a standalone script: `query(tables)` takes {table name: list of dict rows}
and returns a list of dict rows; run as a script it loads the CSV files given on the command line.
NULL handling follows SQL: NULL-safe helpers are emitted only where an operand can actually be
NULL (known from the schema), otherwise plain Python operators are used.
"""
from .ir import (DeleteStage, Distinct, Filter, Group, InsertSelect, InsertValues, JoinStage,
                 Limit, Program, Project, Scan, SetProgram, Sort, UpdateStage)

# op -> (native python template, null-safe helper name)
BINOPS = {
    "+": ("{a} + {b}", "_add"), "-": ("{a} - {b}", "_sub"), "*": ("{a} * {b}", "_mul"),
    "/": (None, "_div"), "%": (None, "_mod"),
    "=": ("{a} == {b}", "_eq"), "!=": ("{a} != {b}", "_ne"),
    "<": ("{a} < {b}", "_lt"), "<=": ("{a} <= {b}", "_le"),
    ">": ("{a} > {b}", "_gt"), ">=": ("{a} >= {b}", "_ge"),
    "AND": ("{a} and {b}", "_and"), "OR": ("{a} or {b}", "_or"),
    "LIKE": (None, "_like"), "NOT LIKE": (None, "_not_like"),
    "IN": ("{a} in {b}", "_in"), "NOT IN": ("{a} not in {b}", "_not_in"),
}

HELPERS = {
    "_add": "def _add(a, b): return None if a is None or b is None else a + b",
    "_sub": "def _sub(a, b): return None if a is None or b is None else a - b",
    "_mul": "def _mul(a, b): return None if a is None or b is None else a * b",
    "_div": "def _div(a, b): return None if a is None or b is None or b == 0 else a / b",
    "_mod": ("def _mod(a, b):  # sign follows the dividend, like SQL\n"
             "    if a is None or b is None or b == 0: return None\n"
             "    r = math.fmod(a, b)\n"
             "    return int(r) if isinstance(a, int) and isinstance(b, int) else r"),
    "_neg": "def _neg(a): return None if a is None else -a",
    "_eq": "def _eq(a, b): return None if a is None or b is None else a == b",
    "_ne": "def _ne(a, b): return None if a is None or b is None else a != b",
    "_lt": "def _lt(a, b): return None if a is None or b is None else a < b",
    "_le": "def _le(a, b): return None if a is None or b is None else a <= b",
    "_gt": "def _gt(a, b): return None if a is None or b is None else a > b",
    "_ge": "def _ge(a, b): return None if a is None or b is None else a >= b",
    "_and": ("def _and(a, b):  # SQL three-valued AND\n"
             "    if a is False or b is False: return False\n"
             "    return None if a is None or b is None else True"),
    "_or": ("def _or(a, b):  # SQL three-valued OR\n"
            "    if a is True or b is True: return True\n"
            "    return None if a is None or b is None else False"),
    "_not": "def _not(a): return None if a is None else not a",
    "_in": "def _in(a, items): return None if a is None else a in items",
    "_not_in": "def _not_in(a, items): return None if a is None else a not in items",
    "_in_sub": ("def _in_sub(a, vals):  # x IN (subquery), with SQL NULL rules\n"
                "    if a is None: return None if vals else False\n"
                "    if a in vals: return True\n"
                "    return None if None in vals else False"),
    "_not_in_sub": ("def _not_in_sub(a, vals):\n"
                    "    r = _in_sub(a, vals)\n"
                    "    return None if r is None else not r"),
    "_scalar": ("def _scalar(rows, col):  # value of a scalar subquery\n"
                "    if len(rows) > 1: raise RuntimeError('Scalar subquery returned more than one row')\n"
                "    return rows[0][col] if rows else None"),
    "_like": ("def _like(a, pattern):\n"
              "    if a is None or pattern is None: return None\n"
              "    rx = ''.join('.*' if c == '%' else '.' if c == '_' else re.escape(c) for c in pattern)\n"
              "    return re.fullmatch(rx, a, re.S) is not None"),
    "_not_like": ("def _not_like(a, pattern):\n"
                  "    r = _like(a, pattern)\n"
                  "    return None if r is None else not r"),
    "_count": "def _count(vals): return sum(1 for v in vals if v is not None)",
    "_sum": "def _sum(vals):\n    v = [x for x in vals if x is not None]\n    return sum(v) if v else None",
    "_avg": "def _avg(vals):\n    v = [x for x in vals if x is not None]\n    return sum(v) / len(v) if v else None",
    "_min": "def _min(vals):\n    v = [x for x in vals if x is not None]\n    return min(v) if v else None",
    "_max": "def _max(vals):\n    v = [x for x in vals if x is not None]\n    return max(v) if v else None",
    "_distinct": "def _distinct(vals): return list(dict.fromkeys(v for v in vals if v is not None))",
    "_nk": ("def _nk(v, desc):  # sort key: NULLs always last\n"
            "    return (v is not None, v) if desc else (v is None, v)"),
    "_setop": ("def _setop(op, keep_all, left, lcols, right, rcols):  # UNION / INTERSECT / EXCEPT by position\n"
               "    L = [tuple(r[c] for c in lcols) for r in left]\n"
               "    R = [tuple(r[c] for c in rcols) for r in right]\n"
               "    if op == 'UNION':\n"
               "        out = L + R if keep_all else list(dict.fromkeys(L + R))\n"
               "    elif keep_all:\n"
               "        cnt = collections.Counter(R)\n"
               "        out = []\n"
               "        for t in L:\n"
               "            if (cnt[t] > 0) == (op == 'INTERSECT'):\n"
               "                out.append(t)\n"
               "            if cnt[t] > 0: cnt[t] -= 1\n"
               "    else:\n"
               "        rs = set(R)\n"
               "        out = [t for t in dict.fromkeys(L) if (t in rs) == (op == 'INTERSECT')]\n"
               "    return [dict(zip(lcols, t)) for t in out]"),
    # ---- scalar functions
    "_fn_upper": "def _fn_upper(s): return None if s is None else s.upper()",
    "_fn_lower": "def _fn_lower(s): return None if s is None else s.lower()",
    "_fn_trim": "def _fn_trim(s): return None if s is None else s.strip()",
    "_fn_ltrim": "def _fn_ltrim(s): return None if s is None else s.lstrip()",
    "_fn_rtrim": "def _fn_rtrim(s): return None if s is None else s.rstrip()",
    "_fn_length": "def _fn_length(s): return None if s is None else len(s)",
    "_fn_substr": ("def _fn_substr(s, start, n=None):  # 1-based like SQL\n"
                   "    if s is None or start is None: return None\n"
                   "    i = start - 1 if start > 0 else max(len(s) + start, 0) if start < 0 else len(s)\n"
                   "    return s[i:] if n is None else s[i:i + max(n, 0)]"),
    "_fn_replace": "def _fn_replace(s, a, b): return None if s is None or a is None or b is None else s.replace(a, b)",
    "_fn_concat": ("def _fn_concat(*a):\n"
                   "    if any(x is None for x in a): return None\n"
                   "    return ''.join(('true' if x else 'false') if isinstance(x, bool) else str(x) for x in a)"),
    "_fn_abs": "def _fn_abs(x): return None if x is None else abs(x)",
    "_fn_sign": "def _fn_sign(x): return None if x is None else (x > 0) - (x < 0)",
    "_fn_round": ("def _fn_round(x, d=None):  # halves round away from zero\n"
                  "    if x is None: return None\n"
                  "    if d is None and isinstance(x, int): return x\n"
                  "    m = 10 ** (d or 0)\n"
                  "    return math.copysign(math.floor(abs(x) * m + 0.5) / m, x)"),
    "_fn_ceil": "def _fn_ceil(x): return None if x is None else math.ceil(x)",
    "_fn_floor": "def _fn_floor(x): return None if x is None else math.floor(x)",
    "_fn_sqrt": "def _fn_sqrt(x): return None if x is None or x < 0 else math.sqrt(x)",
    "_fn_power": ("def _fn_power(a, b):\n"
                  "    if a is None or b is None: return None\n"
                  "    try: return math.pow(a, b)\n"
                  "    except (ValueError, OverflowError): return None"),
    "_fn_mod": "def _fn_mod(a, b): return _mod(a, b)",
    "_fn_coalesce": "def _fn_coalesce(*a): return next((x for x in a if x is not None), None)",
    "_fn_nullif": "def _fn_nullif(a, b): return None if a is None or a == b else a",
    "_fn_case": ("def _fn_case(*a):  # CASE WHEN c1 THEN r1 ... [ELSE d] END\n"
                 "    for i in range(0, len(a) - len(a) % 2, 2):\n"
                 "        if a[i] is True: return a[i + 1]\n"
                 "    return a[-1] if len(a) % 2 else None"),
    "_cast_int": ("def _cast_int(v):\n"
                  "    try: return None if v is None else int(float(v))\n"
                  "    except (ValueError, OverflowError): return None"),
    "_cast_float": ("def _cast_float(v):\n"
                    "    try: return None if v is None else float(v)\n"
                    "    except ValueError: return None"),
    "_cast_str": ("def _cast_str(v):\n"
                  "    if v is None: return None\n"
                  "    return ('true' if v else 'false') if isinstance(v, bool) else str(v)"),
    "_cast_bool": ("def _cast_bool(v):\n"
                   "    if v is None: return None\n"
                   "    if isinstance(v, str): return {'true': True, '1': True, 'false': False, '0': False}.get(v.strip().lower())\n"
                   "    return bool(v)"),
}
HELPER_DEPS = {"_not_like": ["_like"], "_not_in_sub": ["_in_sub"], "_fn_mod": ["_mod"]}
FN_HELPER = {"SUBSTR": "_fn_substr", "LENGTH": "_fn_length", "CEIL": "_fn_ceil", "POWER": "_fn_power"}


class CodeGen:
    def __init__(self, sql, catalog=None):
        self.sql, self.cat = sql, catalog
        self.used = set()
        self.module = []             # finished module-level functions (list of line lists)
        self.fn_count = 0
        self.q_count = 0
        self._inner = []

    # ------------------------------------------------------------ operands
    def opnd(self, o, var):
        if o.kind == "col":
            return f"{var}[{o.val!r}]"
        if o.kind == "const":
            return repr(o.val)
        if o.kind == "sub":
            return f"_{o.val.lower()}"
        return o.val

    def instr(self, i, var):
        ops = [self.opnd(o, var) for o in i.operands]
        if i.op.startswith("FN:"):
            name = i.op[3:]
            helper = "_fn_" + name.lower()
            self.used.add(helper)
            return f"{i.dest} = {helper}({', '.join(ops)})"
        if i.op.startswith("CAST:"):
            helper = "_cast_" + i.op[5:]
            self.used.add(helper)
            return f"{i.dest} = {helper}({ops[0]})"
        a = ops[0]
        if i.b is None:
            if i.op == "NOT":
                if i.a.nullable:
                    self.used.add("_not")
                    return f"{i.dest} = _not({a})"
                return f"{i.dest} = not {a}"
            if i.op == "NEG":
                if i.a.nullable:
                    self.used.add("_neg")
                    return f"{i.dest} = _neg({a})"
                return f"{i.dest} = -{a}"
            if i.op == "IS NULL":
                return f"{i.dest} = {a} is None"
            if i.op == "IS NOT NULL":
                return f"{i.dest} = {a} is not None"
        b = ops[1]
        if i.op in ("IN", "NOT IN") and i.b.kind == "sub":
            helper = "_in_sub" if i.op == "IN" else "_not_in_sub"
            self.used.add(helper)
            return f"{i.dest} = {helper}({a}, {b})"
        native, helper = BINOPS[i.op]
        if native is None or i.a.nullable or i.b.nullable:
            self.used.add(helper)
            return f"{i.dest} = {helper}({a}, {b})"
        return f"{i.dest} = {native.format(a=a, b=b)}"

    # ------------------------------------------------------ block emission
    def expr_for(self, block, var):
        """Inline expression if the block is trivial, else a call of a generated inner function."""
        if not block.instrs:
            return self.opnd(block.result, var)
        self.fn_count += 1
        name = f"_f{self.fn_count}"
        lines = [f"def {name}({var}):    # {block.text}"]
        lines += [f"    {self.instr(i, var)}" for i in block.instrs]
        lines.append(f"    return {self.opnd(block.result, var)}")
        self._inner.append(lines)
        return f"{name}({var})"

    # ------------------------------------------------------- source rows
    def source_rows(self, src, prefixed, pre):
        """-> python expression producing the rows of a source; may append setup lines to `pre`."""
        if src.kind == "dual":
            return "[{}]"
        if src.kind == "derived":
            fname = self.emit_program(src.program)
            raw = f"{fname}(tables)"
        else:
            raw = f"tables[{src.key!r}]"
        if prefixed:
            return f"[{{{src.alias + '.'!r} + k: v for k, v in r.items()}} for r in {raw}]"
        return f"list({raw})"

    # ------------------------------------------------------------ programs
    def emit_program(self, prog, name=None):
        """Generate `def name(tables): ... return result` and return the function name."""
        if name is None:
            self.q_count += 1
            name = f"_q{self.q_count}"
        saved, self._inner = self._inner, []
        if isinstance(prog, SetProgram):
            lf, rf = self.emit_program(prog.left), self.emit_program(prog.right)
            self.used.add("_setop")
            body = [f"result = _setop({prog.op!r}, {prog.all}, {lf}(tables), {prog.left.out_names!r}, "
                    f"{rf}(tables), {prog.right.out_names!r})"]
            for idx, desc in reversed(prog.order):
                self.used.add("_nk")
                body.append(f"result.sort(key=lambda r: _nk(r[{prog.out_names[idx]!r}], {desc}), reverse={desc})")
            if prog.limit is not None or prog.offset:
                body.append(self.limit_line(prog.limit, prog.offset))
        else:
            body = self.subs_prologue(prog) + self.stages(prog)
        fn = [f"def {name}(tables):"]
        for inner in self._inner:
            fn += [f"    {ln}" for ln in inner]
        fn += [f"    {ln}" for ln in body]
        fn.append("    return result")
        self._inner = saved
        self.module.append(fn)
        return name

    def subs_prologue(self, prog):
        lines = []
        for sname, sub in prog.subs.items():
            fname = self.emit_program(sub.program)
            var = f"_{sname.lower()}"
            col = sub.program.out_names[0] if sub.program.out_names else ""
            if sub.kind == "scalar":
                self.used.add("_scalar")
                lines.append(f"{var} = _scalar({fname}(tables), {col!r})   # scalar subquery {sname}")
            elif sub.kind == "exists":
                lines.append(f"{var} = len({fname}(tables)) > 0   # EXISTS subquery {sname}")
            else:
                lines.append(f"{var} = [r[{col!r}] for r in {fname}(tables)]   # IN subquery {sname}")
        return lines

    @staticmethod
    def limit_line(n, offset):
        start = offset or 0
        return f"result = result[{start}:]" if n is None else f"result = result[{start}:{start + n}]"

    def stages(self, prog):
        L = []
        for st in prog.stages:
            if isinstance(st, Scan):
                s = st.src
                L.append(f"# SCAN {s.name or s.alias or '(no table)'}")
                L.append(f"result = {self.source_rows(s, st.prefix, L)}")
            elif isinstance(st, JoinStage):
                L += self.join(st)
            elif isinstance(st, Filter):
                cond = self.expr_for(st.block, "r")
                L.append(f"# {st.kind}: {st.block.text}")
                L.append(f"result = [r for r in result if {cond}]")
            elif isinstance(st, Group):
                L += self.group(st)
            elif isinstance(st, Sort):
                L.append("# SORT  (last key first -> stable multi-key sort)")
                for blk, desc in reversed(st.keys):
                    key = self.expr_for(blk, "r")
                    self.used.add("_nk")
                    L.append(f"result.sort(key=lambda r: _nk({key}, {desc}), reverse={desc})")
            elif isinstance(st, Project):
                L.append("# PROJECT")
                L.append("result = [{")
                for name, b in st.cols:
                    L.append(f"    {name!r}: {self.expr_for(b, 'r')},")
                L.append("} for r in result]")
            elif isinstance(st, Distinct):
                L += ["# DISTINCT", "_seen = set()", "_out = []", "for r in result:",
                      "    k = tuple(r.values())", "    if k not in _seen:",
                      "        _seen.add(k)", "        _out.append(r)", "result = _out"]
            elif isinstance(st, Limit):
                L.append(f"# LIMIT {st.n if st.n is not None else 'ALL'}" + (f" OFFSET {st.offset}" if st.offset else ""))
                L.append(self.limit_line(st.n, st.offset))
        return L

    def join(self, st):
        s = st.src
        L = [f"# {st.kind} JOIN {s.name or s.alias}"]
        L.append(f"_right = {self.source_rows(s, True, L)}")
        need_hit, need_used = st.kind in ("LEFT", "FULL"), st.kind in ("RIGHT", "FULL")
        if need_hit:
            L.append(f"_right_null = {dict.fromkeys(st.right_keys)!r}")
        if need_used:
            L.append(f"_left_null = {dict.fromkeys(st.left_keys)!r}")
            L.append("_used = set()")
        L.append("_joined = []")
        L.append("for l in result:")
        if need_hit:
            L.append("    _hit = False")
        L.append("    for i, rr in enumerate(_right):")
        L.append("        row = {**l, **rr}")
        ind = "        "
        if st.on is not None:
            L.append(f"        if {self.expr_for(st.on, 'row')}:")
            ind = "            "
        L.append(f"{ind}_joined.append(row)")
        if need_hit:
            L.append(f"{ind}_hit = True")
        if need_used:
            L.append(f"{ind}_used.add(i)")
        if need_hit:
            L.append("    if not _hit:")
            L.append("        _joined.append({**l, **_right_null})")
        if need_used:
            L += ["for i, rr in enumerate(_right):", "    if i not in _used:",
                  "        _joined.append({**_left_null, **rr})"]
        L.append("result = _joined")
        return L

    def group(self, st):
        L = [f"# GROUP BY {', '.join(st.keys) or '(whole table)'}"]
        if st.keys:
            keys = ", ".join(f"r[{k!r}]" for k in st.keys)
            L += ["_groups = {}", "for r in result:", f"    _groups.setdefault(({keys},), []).append(r)"]
        else:
            L.append("_groups = {(): result}")
        L += ["grouped = []", "for _members in _groups.values():",
              "    g = dict(_members[0]) if _members else {}"]
        for a in st.aggs:
            L.append(f"    g[{a.name!r}] = {self.agg(a)}   # {a.text}")
        L += ["    grouped.append(g)", "result = grouped"]
        return L

    def agg(self, a):
        if a.arg is None:
            return "len(_members)"
        self.used.add("_" + a.func.lower())
        vals = f"[{self.expr_for(a.arg, 'm')} for m in _members]"
        if a.distinct:
            self.used.add("_distinct")
            vals = f"_distinct({vals})"
        return f"_{a.func.lower()}({vals})"

    # ------------------------------------------------------------ assembly
    def helper_text(self):
        used = set(self.used)
        for h in list(used):
            used.update(HELPER_DEPS.get(h, []))
        order = [h for h in HELPERS if h in used]
        src = "\n".join(HELPERS[h] for h in order)
        imports = []
        if "re." in src:
            imports.append("import re")
        if "math." in src:
            imports.append("import math")
        if "collections." in src:
            imports.append("import collections")
        return imports, ([("# ---- runtime helpers (SQL semantics) ----")] + [HELPERS[h] for h in order] + [""]) if order else []

    def module_text(self, header, tail, loader_tables=None):
        """Assemble the final module source."""
        imports, helper_lines = self.helper_text()
        out = ['"""Generated by the SQL-to-Python compiler."""'] + header + (["import csv", "import sys"] if loader_tables is not None else [])
        out += imports + [""]
        if loader_tables is not None:
            schemas = {k: v[0] for k, v in loader_tables.items()}
            sources = {k: v[1] for k, v in loader_tables.items()}
            out += [f"SCHEMAS = {schemas!r}", f"SOURCES = {sources!r}", "",
                    "def _convert(v, t):",
                    "    if v is None or v.strip() == '': return None",
                    "    v = v.strip()",
                    "    return int(v) if t == 'int' else float(v) if t == 'float' else v.lower() == 'true' if t == 'bool' else v",
                    "",
                    "def load_csv(path, schema):",
                    "    with open(path, newline='', encoding='utf-8-sig') as f:",
                    "        return [{k.strip(): _convert(v, schema.get(k.strip(), 'str')) for k, v in row.items()}",
                    "                for row in csv.DictReader(f)]",
                    ""]
        out += helper_lines
        for fn in self.module:
            out += fn + [""]
        return "\n".join(out + tail) + "\n"


def collect_tables(prog, acc=None):
    """All real tables a program reads: {key: (db, name)}."""
    acc = {} if acc is None else acc
    if isinstance(prog, SetProgram):
        collect_tables(prog.left, acc)
        collect_tables(prog.right, acc)
        return acc
    for st in prog.stages:
        src = [st.src] if isinstance(st, (Scan, JoinStage)) else []
        for s in src:
            if s.kind == "table":
                acc[s.key] = (s.db, s.name)
            elif s.program is not None:
                collect_tables(s.program, acc)
        if isinstance(st, InsertSelect):
            collect_tables(st.program, acc)
    for sub in prog.subs.values():
        collect_tables(sub.program, acc)
    return acc


def generate_python(program, catalog, sql):
    """SELECT program -> standalone Python script text."""
    cg = CodeGen(sql, catalog)
    cg.emit_program(program, "query")
    used = collect_tables(program)
    loader = {}
    for key, (db, name) in used.items():
        t = catalog.get_table(name, db)
        loader[key] = (dict(t.columns), t.source or None)
    cols = program.out_names
    tail = ["", "", 'if __name__ == "__main__":',
            "    paths = dict(SOURCES)",
            "    for i, arg in enumerate(sys.argv[1:]):",
            "        if '=' in arg:",
            "            k, v = arg.split('=', 1)",
            "            paths[k] = v",
            "        elif i < len(SCHEMAS):",
            "            paths[list(SCHEMAS)[i]] = arg",
            "    tables = {}",
            "    for key, schema in SCHEMAS.items():",
            "        if not paths.get(key):",
            "            sys.exit(f\"no CSV file for table '{key}' - run: python <this_file> {key}=file.csv\")",
            "        tables[key] = load_csv(paths[key], schema)",
            "    result = query(tables)",
            f"    cols = {cols!r}",
            "    table = [[('NULL' if r[c] is None else str(r[c])) for c in cols] for r in result]",
            "    widths = [max([len(c)] + [len(row[i]) for row in table]) for i, c in enumerate(cols)]",
            "    print(' | '.join(c.ljust(w) for c, w in zip(cols, widths)))",
            "    print('-+-'.join('-' * w for w in widths))",
            "    for row in table:",
            "        print(' | '.join(v.ljust(w) for v, w in zip(row, widths)))",
            "    print(f'({len(result)} row(s))')"]
    return cg.module_text([f"# SQL: {' '.join(sql.split())}"], tail, loader)
