"""Table storage: schema, rows, constraints, CSV loading with type inference."""
import csv
import io
import os
import re
from dataclasses import dataclass, field


class DataError(Exception):
    """Raised at run time when data violates the schema (type, NOT NULL, key ...)."""


# SQL type name -> internal base type
TYPE_MAP = {
    "INT": "int", "INTEGER": "int", "BIGINT": "int", "SMALLINT": "int", "TINYINT": "int",
    "FLOAT": "float", "DOUBLE": "float", "REAL": "float", "DECIMAL": "float", "NUMERIC": "float",
    "VARCHAR": "str", "CHAR": "str", "TEXT": "str", "STRING": "str",
    "DATE": "str", "DATETIME": "str", "TIMESTAMP": "str", "TIME": "str",
    "BOOLEAN": "bool", "BOOL": "bool",
}
DEFAULT_SQL_TYPE = {"int": "INT", "float": "DOUBLE", "str": "TEXT", "bool": "BOOLEAN"}


def base_type(type_name):
    return TYPE_MAP.get(type_name.upper())


@dataclass
class Table:
    name: str
    columns: dict                                  # column -> 'int' | 'float' | 'str' | 'bool'
    nullable: set = field(default_factory=set)
    rows: list = field(default_factory=list)
    source: str = ""                               # CSV path, if loaded from a file
    meta: dict = field(default_factory=dict)       # column -> {sql_type, not_null, pk, unique, default}
    declared: bool = False                         # True for CREATE TABLE tables

    # ------------------------------------------------------------ metadata
    def col_meta(self, c):
        m = dict(sql_type=DEFAULT_SQL_TYPE[self.columns[c]], not_null=False, pk=False, unique=False, default=None)
        m.update(self.meta.get(c, {}))
        return m

    def pk_columns(self):
        return [c for c in self.columns if self.col_meta(c)["pk"]]

    def recompute_nullable(self):
        if self.declared:
            self.nullable = {c for c in self.columns
                             if not self.col_meta(c)["not_null"] and not self.col_meta(c)["pk"]}
        else:
            self.nullable = {c for c in self.columns if any(r[c] is None for r in self.rows)}

    def describe_rows(self):
        out = []
        for c in self.columns:
            m = self.col_meta(c)
            out.append({"Field": c, "Type": m["sql_type"],
                        "Null": "NO" if (m["not_null"] or m["pk"]) else "YES",
                        "Key": "PRI" if m["pk"] else ("UNI" if m["unique"] else ""),
                        "Default": "NULL" if m["default"] is None else m["default"]})
        return out

    def create_sql(self):
        parts = []
        for c in self.columns:
            m = self.col_meta(c)
            s = f"  {c} {m['sql_type']}"
            if m["not_null"] and not m["pk"]:
                s += " NOT NULL"
            if m["unique"]:
                s += " UNIQUE"
            if m["default"] is not None:
                d = m["default"]
                s += " DEFAULT " + ("'" + d.replace("'", "''") + "'" if isinstance(d, str) else str(d).upper() if isinstance(d, bool) else str(d))
            parts.append(s)
        pk = self.pk_columns()
        if pk:
            parts.append(f"  PRIMARY KEY ({', '.join(pk)})")
        return f"CREATE TABLE {self.name} (\n" + ",\n".join(parts) + "\n)"

    # ---------------------------------------------------------------- data
    def coerce(self, col, v):
        t = self.columns[col]
        if v is None:
            return None
        ok_err = DataError(f"Cannot store {v!r} in column '{col}' ({self.col_meta(col)['sql_type']})")
        if t == "int":
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, int):
                return v
            if isinstance(v, float) and v.is_integer():
                return int(v)
            raise ok_err
        if t == "float":
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ok_err
            m = re.match(r"(?:DECIMAL|NUMERIC)\(\d+,(\d+)\)$", self.col_meta(col)["sql_type"])
            v = float(v)
            return round(v, int(m.group(1))) if m else v          # DECIMAL(p,s) keeps s decimals
        if t == "bool":
            if isinstance(v, bool):
                return v
            if v in (0, 1) and not isinstance(v, str):
                return bool(v)
            raise ok_err
        return v if isinstance(v, str) else str(v).lower() if isinstance(v, bool) else str(v)

    def _check_row(self, row):
        for c in self.columns:
            m = self.col_meta(c)
            if row[c] is None and (m["not_null"] or m["pk"]):
                raise DataError(f"Column '{c}' cannot be NULL")

    def _unique_keys(self):
        keys = []
        pk = self.pk_columns()
        if pk:
            keys.append(("PRIMARY KEY", pk))
        keys += [("UNIQUE", [c]) for c in self.columns if self.col_meta(c)["unique"]]
        return keys

    def _check_unique(self, rows):
        for label, cols in self._unique_keys():
            seen = set()
            for r in rows:
                k = tuple(r[c] for c in cols)
                if label == "UNIQUE" and None in k:
                    continue
                if k in seen:
                    shown = k[0] if len(k) == 1 else k
                    raise DataError(f"Duplicate entry {shown!r} for {label} ({', '.join(cols)})")
                seen.add(k)

    def insert_rows(self, new_rows):
        built = []
        for r in new_rows:
            row = {}
            for c in self.columns:
                row[c] = self.coerce(c, r[c] if c in r else self.col_meta(c)["default"])
            self._check_row(row)
            built.append(row)
        self._check_unique(self.rows + built)
        self.rows.extend(built)
        self.recompute_nullable()
        return len(built)

    def update_rows(self, changes):
        """changes: list of (row_dict, {col: new_value}); applied atomically."""
        staged = []
        for row, vals in changes:
            new = dict(row)
            for c, v in vals.items():
                new[c] = self.coerce(c, v)
            self._check_row(new)
            staged.append((row, new))
        if staged:
            by_id = {id(r): n for r, n in staged}
            self._check_unique([by_id.get(id(r), r) for r in self.rows])
        for row, new in staged:
            row.update(new)
        self.recompute_nullable()
        return len(staged)

    def delete_where(self, pred):
        keep = [r for r in self.rows if not pred(r)]
        n = len(self.rows) - len(keep)
        self.rows[:] = keep
        self.recompute_nullable()
        return n

    def truncate(self):
        n = len(self.rows)
        self.rows.clear()
        return n

    def add_column(self, name, base, sql_type, not_null=False, default=None):
        if any(c.lower() == name.lower() for c in self.columns):
            raise DataError(f"Column '{name}' already exists")
        if not_null and default is None and self.rows:
            raise DataError(f"Cannot add NOT NULL column '{name}' without a DEFAULT to a table that has rows")
        self.columns[name] = base
        default = self.coerce(name, default) if default is not None else None
        self.meta[name] = dict(sql_type=sql_type, not_null=not_null, pk=False, unique=False, default=default)
        for r in self.rows:
            r[name] = default
        self.declared = True
        self.recompute_nullable()

    def drop_column(self, name):
        if len(self.columns) == 1:
            raise DataError("Cannot drop the only column of a table")
        del self.columns[name]
        self.meta.pop(name, None)
        for r in self.rows:
            r.pop(name, None)
        self.recompute_nullable()

    def rename_column(self, old, new):
        if any(c.lower() == new.lower() for c in self.columns if c != old):
            raise DataError(f"Column '{new}' already exists")
        self.columns = {(new if c == old else c): t for c, t in self.columns.items()}
        if old in self.meta:
            self.meta[new] = self.meta.pop(old)
        for r in self.rows:
            r[new] = r.pop(old)
        self.recompute_nullable()

    # ------------------------------------------------------------- export
    def to_csv_text(self):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(self.columns)
        for r in self.rows:
            w.writerow(["" if r[c] is None else ("true" if r[c] is True else "false" if r[c] is False else r[c])
                        for c in self.columns])
        return buf.getvalue()


# --------------------------------------------------------------- CSV loading
def _parse_cell(text):
    s = text.strip()
    if s == "":
        return None, None
    if s.lower() in ("true", "false"):
        return s.lower() == "true", "bool"
    try:
        return int(s), "int"
    except ValueError:
        pass
    try:
        return float(s), "float"
    except ValueError:
        return text, "str"


def _merge_types(types):
    types = {t for t in types if t}
    if not types:
        return "str"
    if len(types) == 1:
        return types.pop()
    if types <= {"int", "float"}:
        return "float"
    return "str"


def convert(value, typ):
    """Convert a raw CSV string according to a column type (shared with generated code)."""
    if value is None or value.strip() == "":
        return None
    v = value.strip()
    if typ == "int":
        return int(v)
    if typ == "float":
        return float(v)
    if typ == "bool":
        return v.lower() == "true"
    return value


def table_from_text(text, name, source="", columns=None):
    """Build a table from CSV text (first line = header). `columns` forces the column types."""
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        raise ValueError("The CSV is empty - it needs a header row.")
    if not any(header):
        raise ValueError("The first CSV line must be a header with column names.")
    width = len(header)
    raw = [(r + [""] * width)[:width] for r in reader if any(c.strip() for c in r)]
    if columns is None:
        types = {h: [] for h in header}
        for r in raw:
            for h, cell in zip(header, r):
                types[h].append(_parse_cell(cell)[1])
        columns = {h: _merge_types(types[h]) for h in header}
    rows = [{h: convert(c, columns[h]) for h, c in zip(header, r)} for r in raw]
    t = Table(name, dict(columns), set(), rows, source=source)
    t.recompute_nullable()
    return t


def table_from_csv(path, name=None):
    with open(path, newline="", encoding="utf-8-sig") as f:
        text = f.read()
    name = name or os.path.splitext(os.path.basename(path))[0]
    return table_from_text(text, name, source=path)


def table_from_dicts(name, rows):
    """Build a table from a list of dicts (the 'Python dictionaries' input of the synopsis)."""
    header = list(dict.fromkeys(k for r in rows for k in r))
    columns = {}
    for h in header:
        ts = []
        for r in rows:
            v = r.get(h)
            ts.append(None if v is None else
                      "bool" if isinstance(v, bool) else
                      "int" if isinstance(v, int) else
                      "float" if isinstance(v, float) else "str")
        columns[h] = _merge_types(ts)
    t = Table(name, columns, set(), [{h: r.get(h) for h in header} for r in rows])
    t.recompute_nullable()
    return t
