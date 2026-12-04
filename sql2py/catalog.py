"""Catalog = the set of databases (each holding tables and views) plus the current database."""
import json
import os
import re

from .table import Table, table_from_text


class CatalogError(Exception):
    pass


def _ci(d, name):
    """Case-insensitive dict lookup -> actual key or None."""
    if name in d:
        return name
    low = name.lower()
    return next((k for k in d if k.lower() == low), None)


class Catalog:
    def __init__(self):
        self.dbs = {}            # db name -> {"tables": {name: Table}, "views": {name: sql}}
        self.current = None

    # ------------------------------------------------------------ databases
    @classmethod
    def from_tables(cls, tables, db="main"):
        c = cls()
        c.create_database(db)
        c.use(db)
        for t in (tables.values() if isinstance(tables, dict) else tables):
            c.add_table(t)
        return c

    def database_names(self):
        return list(self.dbs)

    def find_db(self, name):
        return _ci(self.dbs, name)

    def create_database(self, name, if_not_exists=False):
        if self.find_db(name):
            if if_not_exists:
                return False
            raise CatalogError(f"Database '{name}' already exists")
        self.dbs[name] = {"tables": {}, "views": {}}
        return True

    def drop_database(self, name, if_exists=False):
        real = self.find_db(name)
        if not real:
            if if_exists:
                return False
            raise CatalogError(f"Unknown database '{name}'")
        del self.dbs[real]
        if self.current == real:
            self.current = None
        return True

    def use(self, name):
        real = self.find_db(name)
        if not real:
            raise CatalogError(f"Unknown database '{name}'")
        self.current = real

    def _db(self, db=None):
        real = self.find_db(db) if db else self.current
        if real is None:
            raise CatalogError(f"Unknown database '{db}'" if db else "No database selected. Run USE <database> first.")
        return real, self.dbs[real]

    # --------------------------------------------------------------- tables
    def get_table(self, name, db=None):
        try:
            _, d = self._db(db)
        except CatalogError:
            return None
        k = _ci(d["tables"], name)
        return d["tables"][k] if k else None

    def get_view(self, name, db=None):
        try:
            _, d = self._db(db)
        except CatalogError:
            return None
        k = _ci(d["views"], name)
        return d["views"][k] if k else None

    def table_names(self, db=None):
        try:
            _, d = self._db(db)
        except CatalogError:
            return []
        return list(d["tables"]) + list(d["views"])

    def location(self, name, db=None):
        """-> (db_name, table_name, key used in the generated code's `tables` dict)."""
        real_db, d = self._db(db)
        k = _ci(d["tables"], name) or name
        key = k if real_db == self.current else f"{real_db}.{k}"
        return real_db, k, key

    def table(self, name, db=None):
        t = self.get_table(name, db)
        if t is None:
            raise CatalogError(f"Unknown table '{name}'")
        return t

    def add_table(self, table, db=None, if_not_exists=False):
        real, d = self._db(db)
        if _ci(d["tables"], table.name) or _ci(d["views"], table.name):
            if if_not_exists:
                return False
            raise CatalogError(f"Table '{table.name}' already exists")
        d["tables"][table.name] = table
        return True

    def create_table(self, name, columns, meta=None, if_not_exists=False, db=None, rows=None):
        t = Table(name, dict(columns), set(), rows or [], meta=meta or {}, declared=True)
        t.recompute_nullable()
        return self.add_table(t, db, if_not_exists)

    def drop_table(self, name, db=None, if_exists=False):
        real, d = self._db(db)
        k = _ci(d["tables"], name)
        if not k:
            if if_exists:
                return False
            raise CatalogError(f"Unknown table '{name}'")
        del d["tables"][k]
        return True

    def rename_table(self, old, new, db=None):
        real, d = self._db(db)
        k = _ci(d["tables"], old)
        if not k:
            raise CatalogError(f"Unknown table '{old}'")
        if _ci(d["tables"], new) or _ci(d["views"], new):
            raise CatalogError(f"Table '{new}' already exists")
        t = d["tables"].pop(k)
        t.name = new
        d["tables"][new] = t

    def add_view(self, name, sql, replace=False, db=None):
        real, d = self._db(db)
        if _ci(d["tables"], name):
            raise CatalogError(f"'{name}' is a table, not a view")
        k = _ci(d["views"], name)
        if k and not replace:
            raise CatalogError(f"View '{name}' already exists")
        if k:
            del d["views"][k]
        d["views"][name] = sql

    def drop_view(self, name, db=None, if_exists=False):
        real, d = self._db(db)
        k = _ci(d["views"], name)
        if not k:
            if if_exists:
                return False
            raise CatalogError(f"Unknown view '{name}'")
        del d["views"][k]
        return True

    def rows_map(self, spec):
        """spec: {key: (db, table)} -> {key: rows} for the generated `tables` argument."""
        return {key: self.table(name, db).rows for key, (db, name) in spec.items()}

    # ---------------------------------------------------------- persistence
    def save(self, root):
        os.makedirs(root, exist_ok=True)
        for db, d in self.dbs.items():
            folder = os.path.join(root, db)
            os.makedirs(folder, exist_ok=True)
            schema = {"tables": {}, "views": d["views"]}
            for name, t in d["tables"].items():
                with open(os.path.join(folder, name + ".csv"), "w", newline="", encoding="utf-8") as f:
                    f.write(t.to_csv_text())
                schema["tables"][name] = {"columns": t.columns, "declared": t.declared,
                                          "meta": {c: t.col_meta(c) for c in t.columns} if t.declared else {}}
            with open(os.path.join(folder, "_schema.json"), "w", encoding="utf-8") as f:
                json.dump(schema, f, indent=1)
        # remove folders / csv files of dropped databases and tables
        for entry in os.listdir(root):
            p = os.path.join(root, entry)
            if os.path.isdir(p) and entry not in self.dbs and os.path.exists(os.path.join(p, "_schema.json")):
                for fn in os.listdir(p):
                    os.remove(os.path.join(p, fn))
                os.rmdir(p)
        for db, d in self.dbs.items():
            folder = os.path.join(root, db)
            for fn in os.listdir(folder):
                if fn.endswith(".csv") and fn[:-4] not in d["tables"]:
                    os.remove(os.path.join(folder, fn))

    @classmethod
    def load(cls, root):
        c = cls()
        if not os.path.isdir(root):
            return c
        for db in sorted(os.listdir(root)):
            folder = os.path.join(root, db)
            sp = os.path.join(folder, "_schema.json")
            if not os.path.exists(sp):
                continue
            c.create_database(db)
            with open(sp, encoding="utf-8") as f:
                schema = json.load(f)
            c.dbs[db]["views"] = schema.get("views", {})
            for name, info in schema["tables"].items():
                with open(os.path.join(folder, name + ".csv"), newline="", encoding="utf-8-sig") as f:
                    text = f.read()
                t = table_from_text(text, name, columns=info["columns"])
                t.declared = info.get("declared", False)
                t.meta = info.get("meta", {})
                t.recompute_nullable()
                c.dbs[db]["tables"][name] = t
        c.current = "main" if "main" in c.dbs else next(iter(c.dbs), None)
        return c
