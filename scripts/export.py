#!/usr/bin/env python3
"""Export a codebase-memory-mcp graph DB to human-readable JSON. Standard library only (Python 3.8+).

Usage: export.py <graph.db> <out-dir> [repo-path]

Writes to <out-dir> (all plain JSON / JSONL, no base64, no hex):
  nodes.jsonl            nodes of the main project, one per line
  edges.jsonl            edges of the main project (+ source_qn / target_qn)
  nodes.<x>.jsonl        nodes of CBM's shadow project `<repo>::<x>` (e.g. nodes.missed.jsonl), same shape
  edges.<x>.jsonl        edges of that shadow project
  tables/<table>.jsonl   EVERY other table of the DB, all columns as stored (incl. `project`)
  schema.json            the DB structure: every CREATE statement, per table: file, rows, columns, encodings
  summary.json           counts per node label / edge type, files, versions, skipped tables, warnings
and re-indents <out-dir>/index.json (CBM's index_repository reply) to indent 2 if present.

Schema tolerant: nothing depends on CBM's table names except the friendly nodes/edges files.
  - Tables are discovered at run time (sqlite_master); a table a newer CBM adds is exported automatically.
  - Columns are discovered at run time (PRAGMA table_xinfo); new columns appear automatically, missing ones warn.
  - Skipped only by SQLite's own rules: virtual tables (e.g. the FTS5 full-text index) and their shadow tables.
    They hold no data of their own (contentless index built from `nodes`); their CREATE statements stay in
    schema.json. Generated columns (`*_gen`) are skipped too: SQLite recomputes them from the other columns.
  - A TEXT column is written as JSON only if ALL its text values are JSON objects/arrays (decided per column;
    `properties` always). Other values as they are, so a path like "[id].tsx" stays a string.
  - Binary (BLOB) values become lists of numbers: signed bytes (-128..127) for columns named `vector`
    (CBM's int8 embeddings), unsigned bytes (0..255) for any other BLOB column (with a warning: unknown binary).
    schema.json records the encoding of every column, so the DB can be rebuilt exactly.
Exit 1 only when there is nothing to export: the DB can't be opened, or it has no tables at all.
"""
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile

NODE_ORDER = ["id", "label", "name", "qualified_name", "file_path", "start_line", "end_line", "properties"]
EDGE_ORDER = ["id", "type", "source_id", "target_id", "properties"]
RENAME = {"source_id": "source", "target_id": "target"}
GENERATED = (2, 3)  # table_xinfo.hidden: 2 = virtual generated, 3 = stored generated
INT8_COLUMNS = {"vector"}  # BLOB columns holding signed int8 arrays (CBM embeddings)
FTS_SHADOW = ("_data", "_idx", "_content", "_docsize", "_config",  # fts5
              "_segments", "_segdir", "_stat")                       # fts3/4

warnings = []


def warn(msg):
    warnings.append(msg)
    sys.stderr.write("cbm: warning, %s\n" % msg)


def qi(name):
    return '"%s"' % name.replace('"', '""')


def col_info(con, table):
    """[(name, declared_type, notnull, default, pk, hidden)] in table order; [] if missing."""
    try:
        rows = con.execute("PRAGMA table_xinfo(%s)" % qi(table)).fetchall()
        return [(r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]
    except sqlite3.DatabaseError:  # SQLite < 3.26: no table_xinfo (and no generated columns either)
        rows = con.execute("PRAGMA table_info(%s)" % qi(table)).fetchall()
        return [(r[1], r[2], r[3], r[4], r[5], 0) for r in rows]


def columns(con, table):
    """Stored column names (generated ones excluded); None if the table is missing."""
    cols = [c[0] for c in col_info(con, table) if c[5] not in GENERATED]
    return cols or None


def json_columns(con, table, cols):
    """Columns written as JSON: `properties`, plus every column whose non-null TEXT values are ALL JSON
    objects/arrays (decided per column, so a file path like "[id].tsx" or "{}" in a text column stays text)."""
    out = set()
    for c in cols:
        if c == "properties":
            out.add(c)
            continue
        try:
            n_text, n_bad = con.execute(
                "SELECT count(*), sum(CASE WHEN substr(%s,1,1) IN ('{','[') AND json_valid(%s) THEN 0 ELSE 1 END) "
                "FROM %s WHERE typeof(%s) = 'text'" % (qi(c), qi(c), qi(table), qi(c))).fetchone()
        except sqlite3.DatabaseError:  # no JSON1 in this SQLite: decide in Python
            n_text, n_bad = 0, 0
            for (v,) in con.execute("SELECT %s FROM %s WHERE typeof(%s) = 'text'" % (qi(c), qi(table), qi(c))):
                n_text += 1
                try:
                    ok = v[:1] in "{[" and isinstance(json.loads(v), (dict, list))
                except ValueError:
                    ok = False
                n_bad += 0 if ok else 1
        if n_text and not n_bad:
            out.add(c)
    return out


class Encoder:
    """Turns SQLite values into JSON values and records, per column, how it did it."""

    def __init__(self, json_cols=()):
        self.enc = {}  # column -> set of encodings seen
        self.json_cols = set(json_cols)

    def __call__(self, col, v):
        if isinstance(v, bytes):
            if col in INT8_COLUMNS:
                self.enc.setdefault(col, set()).add("blob-int8")
                return list(struct.unpack("%db" % len(v), v))
            self.enc.setdefault(col, set()).add("blob-uint8")
            return list(v)
        if isinstance(v, str) and col in self.json_cols:
            try:
                parsed = json.loads(v) if v else {}
                self.enc.setdefault(col, set()).add("json-text")
                return parsed
            except ValueError:  # only possible for `properties` (always parsed): keep the text, flagged
                self.enc.setdefault(col, set()).add("json-raw")
                return {"_raw": v}
        if isinstance(v, float) and v != v:  # NaN is not JSON
            self.enc.setdefault(col, set()).add("nan")
            return None
        return v

    def summary(self):
        return {c: sorted(e) for c, e in sorted(self.enc.items())}


def classify_tables(con):
    """-> (data_tables, skipped{name: reason}, ddl[]) from sqlite_master + PRAGMA table_list."""
    ddl = [dict(zip(("type", "name", "tbl_name", "sql"), r)) for r in
           con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY rowid")]
    tables = [d["name"] for d in ddl if d["type"] == "table"]
    virtual = {d["name"] for d in ddl if d["type"] == "table" and (d["sql"] or "").upper().startswith("CREATE VIRTUAL")}
    shadow = set()
    try:  # SQLite 3.37+: SQLite itself says which tables are virtual / shadow
        for r in con.execute("PRAGMA table_list"):
            if r[0] == "main" and r[2] == "shadow":
                shadow.add(r[1])
            elif r[0] == "main" and r[2] == "virtual":
                virtual.add(r[1])
    except sqlite3.DatabaseError:
        pass
    for v in virtual:  # older SQLite: shadow tables of a full-text index are named <index>_<part>
        for t in tables:
            if t.startswith(v + "_") and t[len(v):] in FTS_SHADOW:
                shadow.add(t)
    skipped = {}
    for t in tables:
        if t in virtual:
            skipped[t] = "virtual table (index); no stored data of its own, CREATE statement in schema.json"
        elif t in shadow:
            skipped[t] = "internal storage of a virtual table; rebuilt by SQLite when the index is rebuilt"
    return [t for t in tables if t not in skipped], skipped, ddl


def export_rows(con, table, sel, out_path, enc, where="", args=(), rename=None, hook=None):
    cols = columns(con, table) or []
    orderby = " ORDER BY id" if "id" in cols else (" ORDER BY rowid" if not is_without_rowid(con, table) else "")
    n = 0
    with open(out_path, "w", encoding="utf-8") as f:
        if sel:
            q = "SELECT %s FROM %s%s%s" % (",".join(qi(c) for c in sel), qi(table), where, orderby)
            for row in con.execute(q, list(args)):
                rec = {}
                for c, v in zip(sel, row):
                    rec[(rename or {}).get(c, c)] = enc(c, v)
                if hook:
                    hook(rec)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n += 1
    return n


def is_without_rowid(con, table):
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()
    return bool(sql and sql[0] and re.search(r"WITHOUT\s+ROWID\s*$", sql[0].strip(), re.I))


def find_projects(con, tables):
    """Main project name(s) and CBM's `<name>::<x>` shadow project(s). Empty if the DB has no project info."""
    projects = []
    for table, col in (("nodes", "project"), ("edges", "project"), ("projects", "name")):
        cols = columns(con, table) if table in tables else None
        if cols and col in cols:
            projects = sorted({r[0] for r in con.execute("SELECT DISTINCT %s FROM %s" % (qi(col), qi(table))) if r[0]}
                              | set(projects))
    main = [p for p in projects if "::" not in p] or projects
    return main, [p for p in projects if p not in main]


def suffix_of(project):
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", project.split("::", 1)[1] if "::" in project else project)
    return s or "shadow"


def open_db(db):
    """Open read-only. Older CBM (e.g. 0.8.1) leaves the DB in WAL mode; a read-only open then fails without a
    -shm file. Fallbacks: no -wal file -> immutable=1 (nothing pending); -wal present -> open a temp copy of both."""
    def check(con):
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return con
    try:
        return check(sqlite3.connect("file:%s?mode=ro" % db, uri=True))
    except sqlite3.OperationalError as first:
        if not os.path.exists(db):
            raise
        if not os.path.exists(db + "-wal"):
            warn("read-only open failed (%s), reading with immutable=1" % first)
            return check(sqlite3.connect("file:%s?immutable=1" % db, uri=True))
        warn("read-only open failed (%s) and a -wal file exists, reading a temp copy" % first)
        tmp = tempfile.mkdtemp(prefix="cbm-export-")
        for suffix in ("", "-wal"):
            shutil.copy2(db + suffix, os.path.join(tmp, "g.db" + suffix))
        con = sqlite3.connect(os.path.join(tmp, "g.db"))
        con.execute("PRAGMA query_only = 1")
        return check(con)


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    db, out = sys.argv[1], sys.argv[2]
    repo = sys.argv[3] if len(sys.argv) > 3 else None
    os.makedirs(os.path.join(out, "tables"), exist_ok=True)
    try:
        con = open_db(db)
        data_tables, skipped, ddl = classify_tables(con)
    except sqlite3.DatabaseError as e:
        hint = ""
        if sqlite3.sqlite_version_info < (3, 31, 0):
            hint = (" CBM DBs use generated columns, which need SQLite 3.31+; this Python has SQLite %s. "
                    "Use a newer Python 3." % sqlite3.sqlite_version)
        sys.exit("cbm: cannot read %s: %s.%s" % (db, e, hint))
    if not data_tables and not skipped:
        sys.exit("cbm: %s has no tables, nothing to export" % db)
    for t in ("nodes", "edges"):
        if t not in data_tables:
            warn("table `%s` missing, %s.jsonl left empty" % (t, t))

    main_projects, shadow = find_projects(con, set(data_tables))
    schema_tables = {}

    def describe(table, files, rows, enc, extra=None):
        info = col_info(con, table)
        d = {
            "files": files,
            "rows": rows,
            "columns": [{"name": c[0], "type": c[1], "notnull": bool(c[2]), "default": c[3], "pk": c[4],
                         "generated": c[5] in GENERATED} for c in info],
            "encodings": enc.summary(),
        }
        if extra:
            d.update(extra)
        schema_tables[table] = d

    # ---- nodes / edges: friendly files, one pair per project ----
    qn, labels, files, types = {}, {}, set(), {}
    counts = {"nodes": 0, "edges": 0}
    groups = [(p, "") for p in main_projects] + [(p, "." + suffix_of(p)) for p in shadow]
    if not groups:
        groups = [(None, "")]

    def node_hook_for(is_main):
        def hook(rec):
            if "id" in rec and "qualified_name" in rec:
                qn[rec["id"]] = rec["qualified_name"]
            if is_main:
                lab = rec.get("label")
                labels[lab] = labels.get(lab, 0) + 1
                if rec.get("file_path"):
                    files.add(rec["file_path"])
        return hook

    def edge_hook_for(is_main):
        def hook(rec):
            if qn:  # add source_qn / target_qn right after target (stable key order)
                items = list(rec.items())
                anchor = "target" if "target" in rec else "source"
                rec.clear()
                for k, v in items:
                    rec[k] = v
                    if k == anchor:
                        for end in ("source", "target"):
                            if end in rec:
                                rec[end + "_qn"] = qn.get(rec[end])
            if is_main:
                t = rec.get("type")
                types[t] = types.get(t, 0) + 1
        return hook

    for table, order, hook_for in (("nodes", NODE_ORDER, node_hook_for), ("edges", EDGE_ORDER, edge_hook_for)):
        cols = columns(con, table) if table in data_tables else None
        enc = Encoder(json_columns(con, table, cols or []))
        written = []
        if cols:
            missing = [c for c in order if c not in cols]
            if missing:
                warn("%s: column(s) missing, skipped: %s" % (table, ", ".join(missing)))
            new = [c for c in cols if c not in order and c != "project"]
            sel = [c for c in order if c in cols] + new
            total = 0
            # rows can only be split per project if the table has a `project` column; else one file, all rows
            for p, sfx in (groups if "project" in cols else [(None, "")]):
                fname = "%s%s.jsonl" % (table, sfx)
                where, args = ("", ()) if p is None or "project" not in cols else (" WHERE project = ?", (p,))
                n = export_rows(con, table, sel, os.path.join(out, fname), enc, where, args, RENAME,
                                hook_for(p is None or p in main_projects))
                if p is None or p in main_projects:
                    counts[table] += n
                written.append({"file": fname, "project": p, "rows": n})
                total += n
            describe(table, written, total, enc, {
                "renamed": {k: v for k, v in RENAME.items() if k in sel},
                "added": ["source_qn", "target_qn"] if table == "edges" else [],
                "new_columns": new, "missing_columns": missing,
                "note": "`project` is not a key: it is the `project` of the file (see files)."})
        else:
            open(os.path.join(out, "%s.jsonl" % table), "w").close()

    # ---- every other table, raw ----
    others = {}
    for t in data_tables:
        if t in ("nodes", "edges"):
            continue
        sel = columns(con, t) or []
        enc = Encoder(json_columns(con, t, sel))
        fname = "tables/%s.jsonl" % re.sub(r"[^A-Za-z0-9._-]+", "_", t)
        try:
            n = export_rows(con, t, sel, os.path.join(out, fname), enc)
        except sqlite3.DatabaseError as e:
            warn("table `%s` could not be read, skipped: %s" % (t, e))
            skipped[t] = "read error: %s" % e
            continue
        for c, e in enc.summary().items():
            if "blob-uint8" in e:
                warn("table `%s` column `%s`: unknown binary data, written as byte lists (0..255)" % (t, c))
        others[t] = n
        describe(t, [{"file": fname, "rows": n}], n, enc)

    try:
        fmt = con.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError:
        fmt = None
    with open(os.path.join(out, "schema.json"), "w", encoding="utf-8") as f:
        json.dump({
            "cbm_format_version": fmt,
            "sqlite_version": sqlite3.sqlite_version,
            "encodings": {
                "json-text": "TEXT column whose values are all JSON objects/arrays, written as JSON; store back as compact JSON text (`properties`: empty text is written as {})",
                "json-raw": "`properties` value that is not valid JSON, written as {\"_raw\": text}",
                "blob-int8": "BLOB written as a list of signed bytes (-128..127)",
                "blob-uint8": "BLOB written as a list of unsigned bytes (0..255)",
                "nan": "REAL NaN, written as null",
            },
            "tables": schema_tables,
            "skipped": skipped,
            "sqlite_master": ddl,
        }, f, indent=2, ensure_ascii=False)
        f.write("\n")

    # ---- summary ----
    indexed = {}
    if "projects" in data_tables:
        pcols = columns(con, "projects") or []
        if "name" in pcols and "indexed_at" in pcols:
            indexed = dict(con.execute("SELECT name, indexed_at FROM projects").fetchall())
    summary = {
        "tool": "codebase-memory-mcp",
        "repo": repo,
        "projects": main_projects,
        "shadow_projects": shadow,
        "indexed_at": {p: indexed.get(p) for p in main_projects},
        "files": len(files),
        "nodes": counts["nodes"],
        "edges": counts["edges"],
        "node_labels": dict(sorted(labels.items(), key=lambda kv: -kv[1])),
        "edge_types": dict(sorted(types.items(), key=lambda kv: -kv[1])),
        "tables": dict(sorted(others.items())),
        "skipped_tables": sorted(skipped),
        "schema": {
            "cbm_format_version": fmt,
            "sqlite_version": sqlite3.sqlite_version,
            "nodes": {k: schema_tables["nodes"][k] for k in ("new_columns", "missing_columns")} if "nodes" in schema_tables else None,
            "edges": {k: schema_tables["edges"][k] for k in ("new_columns", "missing_columns")} if "edges" in schema_tables else None,
        },
        "warnings": warnings,
    }
    inst = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    for key, fname in (("cbm_version", "CBM_VERSION"), ("instrument_version", "VERSION")):
        meta = os.path.join(inst, fname)
        if os.path.exists(meta):
            with open(meta, encoding="utf-8") as m:
                summary[key] = m.read().strip()
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
        f.write("\n")

    reply = os.path.join(out, "index.json")
    if os.path.exists(reply):
        try:
            with open(reply, encoding="utf-8") as f:
                data = json.load(f)
            with open(reply, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.write("\n")
        except ValueError:
            pass  # not JSON (e.g. an error text); leave as is
    con.close()
    print("cbm: exported %d nodes, %d edges, %d files, %d other tables -> %s%s" % (
        summary["nodes"], summary["edges"], summary["files"], len(others), out,
        " (%d warning(s), see summary.json)" % len(warnings) if warnings else ""))


if __name__ == "__main__":
    main()
