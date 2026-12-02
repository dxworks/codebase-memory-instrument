#!/usr/bin/env bash
# Voyager start script (macOS / Linux): index repos with codebase-memory-mcp, then export each graph.
# Usage: run.sh <path> <instrument-dir> [timeout-seconds] [index_repository flags...]
#   <path> is a repo (has .git)          -> index it        (Voyager `run: onEach`)
#   <path> is a folder of repos          -> index each subfolder, one graph per repo (`run: once`, default)
#   timeout-seconds: max indexing time per repo (default 600, 0 = none); on timeout the repo is marked failed
# Results (JSON only): <instrument-dir>/results/<repoName>/{nodes.jsonl, edges.jsonl, summary.json, index.json}
# The SQLite graph DB stays in the cache dir on this machine, is read by export.py, then deleted.
set -uo pipefail

path="${1%/}"; inst="$2"; shift 2
timeout_s=600
if [[ $# -gt 0 && "$1" =~ ^[0-9]+$ ]]; then timeout_s="$1"; shift; fi
opts=("$@")

# Pick the binary for this machine. On a Mac, hw.optional.arm64 is 1 on Apple Silicon even under Rosetta.
if [[ "$OSTYPE" == "darwin"* ]]; then
  if [[ "$(sysctl -n hw.optional.arm64 2>/dev/null)" == "1" ]]; then rid=darwin-arm64; else rid=darwin-amd64; fi
else
  case "$(uname -m)" in aarch64|arm64) rid=linux-arm64 ;; *) rid=linux-amd64 ;; esac
fi
bin="$inst/bin/$rid/codebase-memory-mcp"
[[ -f "$bin" ]] || { echo "cbm: no binary for $rid at $bin" >&2; exit 1; }
chmod +x "$bin"
# Unzipped from a browser download, macOS quarantines the (ad-hoc signed) binary; clear it.
if [[ "$OSTYPE" == "darwin"* ]]; then xattr -d com.apple.quarantine "$bin" 2>/dev/null || true; fi

cache="$inst/.cbm-cache"                   # CBM's working dir (graph DBs, config, logs); outside results/, never inside a repo
mkdir -p "$cache"
export CBM_CACHE_DIR="$cache"

py=""
for c in python3 python; do command -v "$c" >/dev/null 2>&1 && { py="$c"; break; }; done
[[ -z "$py" ]] && { echo "cbm: Python 3.8+ is required (exports the graph DB to JSON)" >&2; exit 1; }

index_one() {
  local repo="$1" name; name="$(basename "$repo")"
  local out="$inst/results/$name" db="$cache/$name.db"
  rm -rf "$out" "$db" "$db-wal" "$db-shm"; mkdir -p "$out"

  echo "cbm: [$rid] indexing $name ($repo)"
  local start; start=$(date +%s)
  "$bin" cli --quiet index_repository --repo-path "$repo" --name "$name" ${opts[@]+"${opts[@]}"} > "$out/index.json" &
  local pid=$! waited=0 rc
  while kill -0 "$pid" 2>/dev/null; do
    if (( timeout_s > 0 && waited >= timeout_s )); then
      echo "cbm: $name timed out after $timeout_s s, stopping CBM" >&2
      kill -TERM "$pid" 2>/dev/null; sleep 2; kill -KILL "$pid" 2>/dev/null
      pkill -f "$bin --cbm-daemon-internal" 2>/dev/null
      wait "$pid" 2>/dev/null
      rm -f "$db" "$db-wal" "$db-shm" "$db".stage.*   # incl. CBM's half-written staging DB
      return 1
    fi
    sleep 1; waited=$(( waited + 1 ))
  done
  wait "$pid"; rc=$?
  (( rc == 0 )) || return 1
  local t_index=$(( $(date +%s) - start )); start=$(date +%s)
  echo "cbm: $name indexed in $t_index s"

  # The one-shot CLI starts a temporary daemon that exits ~1 s after the call. Wait for it (max 60 s)
  # so no process holds the DB when we export and delete it.
  if command -v pgrep >/dev/null 2>&1; then
    for _ in $(seq 1 120); do pgrep -f "$bin --cbm-daemon-internal" >/dev/null || break; sleep 0.5; done
  else
    sleep 3
  fi
  local t_wait=$(( $(date +%s) - start ))
  [[ -f "$db" ]] || { echo "cbm: expected graph DB not found: $db" >&2; return 1; }
  local db_kb; db_kb=$(du -k "$db" | cut -f1); start=$(date +%s)
  [[ -e "$db-wal" ]] && echo "cbm: warning, $name.db-wal still present (DB not checkpointed)" >&2

  "$py" "$inst/scripts/export.py" "$db" "$out" "$repo" || return 1
  rm -f "$db" "$db-wal" "$db-shm"
  echo "cbm: $name times: index ${t_index} s, daemon exit ${t_wait} s, export $(( $(date +%s) - start )) s; db $(( db_kb / 1024 )) MB -> json $(( $(du -sk "$out" | cut -f1) / 1024 )) MB"
  return 0
}

# Which repos: the path itself if it is a repo, else every non-hidden subfolder.
repos=()
if [[ -e "$path/.git" ]]; then
  repos=("$path")
else
  for d in "$path"/*/; do [[ -d "$d" ]] && repos+=("${d%/}"); done
  [[ ${#repos[@]} -eq 0 ]] && repos=("$path")   # plain folder with no subfolders: index it as one project
fi
echo "cbm: $("$bin" --version), ${#repos[@]} repo(s) under $path"

failed=()
for r in "${repos[@]}"; do index_one "$r" || { failed+=("$(basename "$r")"); echo "cbm: FAILED $(basename "$r")" >&2; }; done

msg="cbm: done, $(( ${#repos[@]} - ${#failed[@]} ))/${#repos[@]} indexed"
[[ ${#failed[@]} -gt 0 ]] && msg="$msg, failed: ${failed[*]}"
echo "$msg"
[[ ${#failed[@]} -eq 0 ]]
