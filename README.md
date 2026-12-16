# codebase-memory-instrument (cbm-voyager)

[codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) (CBM) packaged as a [Voyager](https://github.com/dxworks/voyager) instrument.
CBM parses a repo with tree-sitter (165 grammars), resolves calls / imports / inheritance and stores a code graph in SQLite.
This wrapper runs it once per repo and exports **every table of the DB** as human-readable JSON (no base64, no hex). The SQLite DB is only an intermediate on the machine running Voyager: it is read by `export.py`, then deleted; `results/` holds JSON only.
Built for **Voyager 2.0.0** (`instrument.v2.yml`; Voyager 1.x is not supported).

## Install
1. Download `cbm-voyager.zip` from Releases, unzip into Voyager's `instruments/` (gives `instruments/cbm/`).
2. Run the mission (`voyager.sh run`). Voyager 2 runs `start` once with the mission `target`: the instrument indexes every
   repo folder in it (one graph each), or the target itself if it is a single repo. `voyager.sh verify` checks Python / SQLite.
Or, for a Voyager full-release build, list it in `voyenv.yml`:
```yaml
  - name: dxworks/codebase-memory-instrument
    tag: v0.0.1-voyager
    asset: cbm-voyager.zip
```
Requirements: Python 3.8+ with SQLite 3.31+ (standard library only) for the export. The CBM binary is self-contained.

## Output, per repo: `results/<repoName>/` (JSON only)
| file | content |
|---|---|
| `nodes.jsonl` | nodes of the main project, one per line: `id, label, name, qualified_name, file_path, start_line, end_line, properties` |
| `edges.jsonl` | edges of the main project: `id, type, source, target, source_qn, target_qn, properties` |
| `nodes.<x>.jsonl`, `edges.<x>.jsonl` | the same for CBM's shadow project `<repo>::<x>` (e.g. `nodes.missed.jsonl`: files CBM could not parse) |
| `tables/<table>.jsonl` | **every other table** of the DB, all columns as stored (e.g. `file_hashes`, `index_coverage`, `doc_link_*`, `lsp_surface`, `node_vectors`, `token_vectors`, `projects`, `store_meta`) |
| `schema.json` | the DB structure: every `CREATE` statement, per table its file(s), rows, columns, value encodings, and the skipped tables |
| `summary.json` | counts per node label / edge type and per table, files, CBM + instrument version, warnings |
| `index.json` | CBM's `index_repository` reply (indent 2) |

Resilient to DB changes: nothing depends on CBM's table names except the friendly `nodes` / `edges` files.
- Tables are found at run time; a table a newer CBM adds is exported automatically. A renamed `nodes`/`edges` still lands in `tables/`.
- Columns are found at run time; new columns appear automatically, missing ones give a warning (stderr + `summary.json` `warnings`), never a crash.
- Skipped only by SQLite's own rules: virtual tables (CBM's full-text index `nodes_fts`) and their shadow tables. The index is contentless and is rebuilt from `nodes`; its `CREATE` statement stays in `schema.json`. Generated columns (`*_gen`) are recomputed by SQLite.
- Values: JSON text columns (all values JSON objects/arrays, decided per column; `properties` always) are written as JSON. BLOBs become lists of numbers: signed bytes for `vector` columns (CBM's int8 embeddings, 768 per vector), unsigned bytes for any other BLOB (with a warning). `schema.json` records the encoding per column.
- Lossless: rebuilding the DB from `schema.json` + the JSONL and comparing every row gives 0 differences (CBM 0.8.1–0.13.0 DBs and 18 mutated DBs).
- Size: 0.8-1.3x the DB as JSON; vectors are up to ~60% of it (ripgrep: DB 21 MB, JSON 29 MB; petclinic: 6 MB, 4 MB). Zips well (both: 33 MB JSON -> 4 MB).

Parameters:
- `timeout` (default `600`): max indexing seconds per repo, `0` = no limit. On timeout CBM is stopped, that repo is marked failed, the others continue.
- `options` (default `--mode full`): passed to `cli index_repository`; `--mode fast` skips the semantic passes.
CBM's working dir (`CBM_CACHE_DIR`) is `.cbm-cache/` in the instrument folder, outside `results/`; nothing is written into the analysed repo.

## Layout
| path | what |
|---|---|
| `instrument.v2.yml` | Voyager 2 manifest: `verify` (Python, SQLite), `start`, `clean`, `pack` (version line added at packaging) |
| `scripts/run.sh`, `scripts/run.bat` | start scripts: pick the binary for OS/CPU; loop over the repos in the target (or the one repo), index, export the DB to JSON, delete the DB |
| `scripts/export.py` | SQLite → JSONL for every table + schema.json + summary.json (stdlib only) |
| `cbm.version` | the CBM release tag bundled (e.g. `v0.13.0`) |
| `scripts/package.sh` | download that CBM release, verify SHA-256 against upstream `checksums.txt`, build `dist/cbm-voyager.zip` |
| `.github/workflows/release.yml` | on tag `v<semver>-voyager`: package, smoke-test on Linux, publish the release with `cbm-voyager.zip` |
| `.github/workflows/cbm-update-check.yml` | daily: opens an issue when upstream has a newer CBM release than `cbm.version` |
| `releaseNotes/v<semver>.md` | release notes per version |

## Versions and releasing
Our version (`v<semver>-voyager`, written into `instrument.v2.yml` and `VERSION`) is separate from the bundled CBM version (`cbm.version`, `CBM_VERSION` in the zip).
To release: set `cbm.version` if needed, add `releaseNotes/v<semver>.md`, then `git tag v<semver>-voyager && git push origin v<semver>-voyager`.

## Build locally
```bash
scripts/package.sh                          # CBM from cbm.version, out dist/, instrument version 0.0.0-dev
scripts/package.sh pinned dist 0.0.0        # args: [cbm-tag|pinned|latest] [out-dir] [instrument-version]
CBM_DL_CACHE=~/.cache/cbm-dl scripts/package.sh   # keep downloads (per CBM tag) for rebuilds
```
Needs `gh`, `zip`, `unzip`, `tar`. The zip holds 6 binaries (~305 MB).

## Notes
- Linux uses CBM's fully static `-portable` builds (no glibc dependency).
- macOS binaries are ad-hoc signed; `run.sh` clears the quarantine flag a browser download adds.
- CBM is MIT licensed; `LICENSE` and `THIRD_PARTY_NOTICES.md` ship inside the zip.

## Known limits
- `run.bat` (Windows) has not been run on Windows yet; macOS is tested with Voyager 2.0.0, Linux by the release smoke test.
- Voyager 1.x is not supported (no `instrument.yml`).
- Python 3.8+ with SQLite 3.31+ is required on the Voyager machine (export step).
- One zip for all OSes (~305 MB): Voyager has no per-OS download step.
