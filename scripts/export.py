#!/usr/bin/env python3
"""Export a codebase-memory-mcp graph DB to JSONL + a summary. Standard library only (Python 3.8+).

Usage: export.py <graph.db> <out-dir> [repo-path]

Writes to <out-dir>:
  nodes.jsonl   one node per line
  edges.jsonl   one edge per line (+ source_qn / target_qn when nodes have qualified_name)
  summary.json  counts per node label / edge type, file count, CBM version, schema seen (indent 2)
and re-indents <out-dir>/index.json (CBM's index_repository reply) to indent 2 if present.

Schema tolerant: columns are discovered at run time (PRAGMA table_xinfo), not hard-coded.
  - every column of `nodes` / `edges` is exported, so columns CBM adds later appear automatically;
  - known columns keep a fixed key order and name (source_id -> source, target_id -> target);
  - a missing column or table is skipped with a warning (stderr + summary.json "warnings"), never a crash;
  - skipped on purpose: `project` (one project per file) and generated columns (`*_gen`, derived from properties).
  - `properties` (or any column holding a JSON object/array text) is parsed; unparsable text is kept as {"_raw": text}.
Exit 1 only when there is nothing to export: the DB can't be opened, or neither `nodes` nor `edges` exists.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

NODE_ORDER = ["id", "label", "name", "qualified_name", "file_path", "start_line", "end_line", "properties"]
EDGE_ORDER = ["id", "type", "source_id", "target_id", "properties"]
RENAME = {"source_id": "source", "target_id": "target"}
SKIP = {"project"}
GENERATED = (2, 3)  # table_xinfo.hidden: 2 = virtual generated, 3 = stored generated

warnings = []


def warn(msg):
    warnings.append(msg)
    sys.stderr.write("cbm: warning, %s\n" % msg)


def qi(name):
    return '"%s"' % name.replace('"', '""')


def columns(con, table):
    """Column names of `table` in table order, generated columns excluded; None if the table is missing."""
    try:
        rows = con.execute("PRAGMA table_xinfo(%s)" % qi(table)).fetchall()
        cols = [r[1] for r in rows if r[6] not in GENERATED]
    except sqlite3.DatabaseError:  # SQLite < 3.26 has no table_xinfo (and no generated columns either)
        rows = con.execute("PRAGMA table_info(%s)" % qi(table)).fetchall()
        cols = [r[1] for r in rows]
    return cols or None


def plan(cols, order, table):
    """Columns to select, known ones first in fixed order, new ones after in table order."""
    missing = [c for c in order if c not in cols]
    if missing:
        warn("%s: column(s) missing, skipped: %s" % (table, ", ".join(missing)))
    new = [c for c in cols if c not in order and c not in SKIP]
    return [c for c in order if c in cols] + new, new, missing


def value(col, v, parse):
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, str) and parse:
        if col == "properties":
            try:
                return json.loads(v) if v else {}
            except ValueError:
                return {"_raw": v}
        if v[:1] in "{[" and v[-1:] in "}]":  # a new column holding JSON text
            try:
                return json.loads(v)
            except ValueError:
                pass
    return v


def find_projects(con, tables):
    """Main project name(s) and CBM's `<name>::missed` shadow project(s). Empty if the DB has no project info."""
    projects = []
    for table, col in (("nodes", "project"), ("projects", "name")):
        cols = columns(con, table) if table in tables else None
        if cols and col in cols:
            projects = sorted(r[0] for r in con.execute("SELECT DISTINCT %s FROM %s" % (qi(col), qi(table))) if r[0])
            if projects:
                break
    main = [p for p in projects if "::" not in p] or projects
    return main, [p for p in projects if p not in main]


def export_table(con, table, order, out_path, row_hook, main):
    cols = columns(con, table)
    if cols is None:
        warn("table `%s` missing, %s left empty" % (table, os.path.basename(out_path)))
        open(out_path, "w").close()
        return None
    sel, new, missing = plan(cols, order, table)
    where, args = "", []
    if main and "project" in cols:
        where, args = " WHERE project IN (%s)" % ",".join("?" * len(main)), main
    orderby = " ORDER BY id" if "id" in cols else " ORDER BY rowid"
    n = 0
    with open(out_path, "w", encoding="utf-8") as f:
        if sel:
            for row in con.execute("SELECT %s FROM %s%s%s" % (",".join(qi(c) for c in sel), qi(table), where, orderby), args):
                rec = {}
                for c, v in zip(sel, row):
                    rec[RENAME.get(c, c)] = value(c, v, c == "properties" or c in new)
                row_hook(rec)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n += 1
    return {"rows": n, "columns": [RENAME.get(c, c) for c in sel], "new_columns": new, "missing_columns": missing}


def open_db(db):
    """Open read-only. Older CBM (e.g. 0.8.1) leaves the DB in WAL mode; a read-only open then fails without a
    -shm file. Fallbacks: no -wal file -> immutable=1 (nothing pending); -wal present -> open a temp copy of both."""
    def tables_of(con):
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        return con, tables_of(con)
    except sqlite3.OperationalError as first:
        if not os.path.exists(db):
            raise
        if not os.path.exists(db + "-wal"):
            warn("read-only open failed (%s), reading with immutable=1" % first)
            con = sqlite3.connect("file:%s?immutable=1" % db, uri=True)
            return con, tables_of(con)
        warn("read-only open failed (%s) and a -wal file exists, reading a temp copy" % first)
        tmp = tempfile.mkdtemp(prefix="cbm-export-")
        for suffix in ("", "-wal"):
            shutil.copy2(db + suffix, os.path.join(tmp, "g.db" + suffix))
        con = sqlite3.connect(os.path.join(tmp, "g.db"))
        con.execute("PRAGMA query_only = 1")
        return con, tables_of(con)


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    db, out = sys.argv[1], sys.argv[2]
    repo = sys.argv[3] if len(sys.argv) > 3 else None
    os.makedirs(out, exist_ok=True)
    try:
        con, tables = open_db(db)
    except sqlite3.DatabaseError as e:
        hint = ""
        if sqlite3.sqlite_version_info < (3, 31, 0):
            hint = (" CBM DBs use generated columns, which need SQLite 3.31+; this Python has SQLite %s. "
                    "Use a newer Python 3." % sqlite3.sqlite_version)
        sys.exit("cbm: cannot read %s: %s.%s" % (db, e, hint))
    if "nodes" not in tables and "edges" not in tables:
        sys.exit("cbm: %s has neither a `nodes` nor an `edges` table, nothing to export" % db)

    main_projects, shadow = find_projects(con, tables)

    # nodes
    qn, labels, files = {}, {}, set()

    def node_hook(rec):
        if "id" in rec and "qualified_name" in rec:
            qn[rec["id"]] = rec["qualified_name"]
        lab = rec.get("label")
        labels[lab] = labels.get(lab, 0) + 1
        if rec.get("file_path"):
            files.add(rec["file_path"])

    nodes = export_table(con, "nodes", NODE_ORDER, os.path.join(out, "nodes.jsonl"), node_hook, main_projects)

    # edges (+ qualified names of both ends, resolved from the nodes just exported)
    types = {}

    def edge_hook(rec):
        if qn:  # add source_qn / target_qn right after source / target (stable key order)
            items = list(rec.items())
            anchor = "target" if "target" in rec else "source"
            rec.clear()
            for k, v in items:
                rec[k] = v
                if k == anchor:
                    for end in ("source", "target"):
                        if end in rec:
                            rec[end + "_qn"] = qn.get(rec[end])
        t = rec.get("type")
        types[t] = types.get(t, 0) + 1

    edges = export_table(con, "edges", EDGE_ORDER, os.path.join(out, "edges.jsonl"), edge_hook, main_projects)

    # summary
    indexed = {}
    if "projects" in tables:
        try:
            pcols = columns(con, "projects") or []
            if "name" in pcols and "indexed_at" in pcols:
                indexed = dict(con.execute("SELECT name, indexed_at FROM projects").fetchall())
        except sqlite3.DatabaseError as e:
            warn("projects: %s" % e)
    try:
        fmt = con.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError:
        fmt = None
    summary = {
        "tool": "codebase-memory-mcp",
        "repo": repo,
        "projects": main_projects,
        "shadow_projects": shadow,
        "indexed_at": {p: indexed.get(p) for p in main_projects},
        "files": len(files),
        "nodes": nodes["rows"] if nodes else 0,
        "edges": edges["rows"] if edges else 0,
        "node_labels": dict(sorted(labels.items(), key=lambda kv: -kv[1])),
        "edge_types": dict(sorted(types.items(), key=lambda kv: -kv[1])),
        "schema": {
            "cbm_format_version": fmt,
            "sqlite_version": sqlite3.sqlite_version,
            "tables": sorted(tables),
            "nodes": {k: nodes[k] for k in ("columns", "new_columns", "missing_columns")} if nodes else None,
            "edges": {k: edges[k] for k in ("columns", "new_columns", "missing_columns")} if edges else None,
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
    print("cbm: exported %d nodes, %d edges, %d files -> %s%s" % (
        summary["nodes"], summary["edges"], summary["files"], out,
        " (%d warning(s), see summary.json)" % len(warnings) if warnings else ""))


if __name__ == "__main__":
    main()
