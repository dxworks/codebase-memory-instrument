# codebase-memory-instrument (cbm-voyager)

[codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) (CBM) packaged as a [Voyager](https://github.com/dxworks/voyager) instrument.
CBM parses a repo with tree-sitter (60+ languages), resolves calls / imports / inheritance and stores a code graph in SQLite.
This wrapper runs it once per repo and exports the graph as JSON. The SQLite DB is only an intermediate on the machine running Voyager: it is read by `export.py`, then deleted; `results/` holds JSON only.

## Install
1. Download `cbm-voyager.zip` from Releases, unzip into Voyager's `instruments/` (gives `instruments/cbm/`).
2. Add `cbm:` under `instruments:` in `mission.yml`. With the default `run: once` Voyager passes the target folder and the
   instrument indexes every repo in it (one graph each). `run: onEach` also works.
Or, for a Voyager full-release build, list it in `voyenv.yml`:
```yaml
  - name: dxworks/codebase-memory-instrument
    tag: v0.0.0-voyager
    asset: cbm-voyager.zip
```
Requirements: Python 3.8+ (standard library only) for the export. The CBM binary is self-contained.

## Output, per repo: `results/<repoName>/` (JSON only)
| file | content |
|---|---|
| `nodes.jsonl` | one node per line: `id, label, name, qualified_name, file_path, start_line, end_line, properties` |
| `edges.jsonl` | one edge per line: `id, type, source, target, source_qn, target_qn, properties` |
| `summary.json` | counts per node label / edge type, files, CBM version |
| `index.json` | CBM's `index_repository` reply (indent 2) |

The export is schema tolerant: columns of `nodes` / `edges` are discovered at run time, so columns a newer CBM adds
appear in the JSON automatically; a missing column or table is skipped with a warning (stderr + `summary.json`
`warnings`), never a crash. `summary.json` `schema` lists the columns seen, new and missing ones, CBM's DB format
version (`PRAGMA user_version`) and the SQLite version. Needs SQLite 3.31+ in Python (CBM uses generated columns).

Parameters:
- `timeout` (default `600`): max indexing seconds per repo, `0` = no limit. On timeout CBM is stopped, that repo is marked failed, the others continue.
- `options` (default `--mode full`): passed to `cli index_repository`; `--mode fast` skips the semantic passes.
CBM's working dir (`CBM_CACHE_DIR`) is `.cbm-cache/` in the instrument folder, outside `results/`; nothing is written into the analysed repo.

## Layout
| path | what |
|---|---|
| `instrument.yml` | Voyager manifest (version line added at packaging) |
| `scripts/run.sh`, `scripts/run.bat` | start scripts: pick the binary for OS/CPU; loop over the repos in the target (or the one repo), index, export the DB to JSON, delete the DB |
| `scripts/export.py` | SQLite → JSONL + summary.json (stdlib only) |
| `cbm.version` | the CBM release tag bundled (e.g. `v0.12.1`) |
| `scripts/package.sh` | download that CBM release, verify SHA-256 against upstream `checksums.txt`, build `dist/cbm-voyager.zip` |
| `.github/workflows/release.yml` | on tag `v<semver>-voyager`: package, smoke-test on Linux, publish the release with `cbm-voyager.zip` |
| `.github/workflows/cbm-update-check.yml` | daily: opens an issue when upstream has a newer CBM release than `cbm.version` |
| `releaseNotes/v<semver>.md` | release notes per version |

## Versions and releasing
Our version (`v<semver>-voyager`, written into `instrument.yml` and `VERSION`) is separate from the bundled CBM version (`cbm.version`, `CBM_VERSION` in the zip).
To release: set `cbm.version` if needed, add `releaseNotes/v<semver>.md`, then `git tag v<semver>-voyager && git push origin v<semver>-voyager`.

## Build locally
```bash
scripts/package.sh                          # CBM from cbm.version, out dist/, instrument version 0.0.0-dev
scripts/package.sh pinned dist 0.0.0        # args: [cbm-tag|pinned|latest] [out-dir] [instrument-version]
CBM_DL_CACHE=~/.cache/cbm-dl scripts/package.sh   # keep downloads for rebuilds
```
Needs `gh`, `zip`, `unzip`, `tar`. The zip holds 6 binaries (~290 MB).

## Notes
- Linux uses CBM's fully static `-portable` builds (no glibc dependency).
- macOS binaries are ad-hoc signed; `run.sh` clears the quarantine flag a browser download adds.
- CBM is MIT licensed; `LICENSE` and `THIRD_PARTY_NOTICES.md` ship inside the zip.

## Known limits
- `run.bat` (Windows) has not been run on Windows yet; macOS and Linux are tested with Voyager 1.6.3.
- Python 3.8+ with SQLite 3.31+ is required on the Voyager machine (export step).
- One zip for all OSes (~290 MB): Voyager has no per-OS download step.
