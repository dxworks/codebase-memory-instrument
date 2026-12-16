#!/usr/bin/env bash
# Build the Voyager instrument zip from a codebase-memory-mcp release.
# Usage: scripts/package.sh [cbm-tag|pinned|latest] [out-dir] [instrument-version]   (needs: gh, unzip, tar, zip, sha256sum|shasum)
#   cbm-tag: default `pinned` = the tag in cbm.version. instrument-version: our semver (default 0.0.0-dev).
# Output: <out-dir>/cbm-voyager.zip containing cbm/{instrument.v2.yml, VERSION, CBM_VERSION, scripts/, bin/<rid>/, LICENSE*}
set -euo pipefail

UPSTREAM="DeusData/codebase-memory-mcp"
tag="${1:-pinned}"
out="${2:-dist}"
ours="${3:-0.0.0-dev}"
root="$(cd "$(dirname "$0")/.." && pwd)"

if [[ "$tag" == "pinned" ]]; then
  tag="$(tr -d '[:space:]' < "$root/cbm.version")"
fi
if [[ "$tag" == "latest" ]]; then
  tag="$(gh release view -R "$UPSTREAM" --json tagName -q .tagName)"
fi
version="${tag#v}"
echo "package: instrument $ours, $UPSTREAM $tag"

# rid in the instrument -> upstream asset. Linux uses the fully static "-portable" builds.
declare -a RIDS=(darwin-arm64 darwin-amd64 linux-amd64 linux-arm64 windows-amd64 windows-arm64)
asset() {
  case "$1" in
    linux-*) echo "codebase-memory-mcp-$1-portable.tar.gz" ;;
    windows-*) echo "codebase-memory-mcp-$1.zip" ;;
    *) echo "codebase-memory-mcp-$1.tar.gz" ;;
  esac
}

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
# CBM_DL_CACHE=<dir>: keep downloads in <dir>/<tag> and skip files already present (local rebuilds).
# Per tag: the asset names are the same in every CBM release.
dl="${CBM_DL_CACHE:-$work/download}/$tag"; stage="$work/stage/cbm"
mkdir -p "$dl" "$stage/bin" "$out"; out="$(cd "$out" && pwd)"

patterns=(-p checksums.txt)
for r in "${RIDS[@]}"; do patterns+=(-p "$(asset "$r")"); done
gh release download "$tag" -R "$UPSTREAM" -D "$dl" --skip-existing "${patterns[@]}"

# Verify every archive against upstream checksums.txt; fail on any mismatch or missing entry.
(
  cd "$dl"
  for r in "${RIDS[@]}"; do
    a="$(asset "$r")"
    grep -E "  \*?$a\$" checksums.txt > "$a.sha256" || { echo "package: $a not in checksums.txt" >&2; exit 1; }
    if command -v sha256sum >/dev/null; then sha256sum -c "$a.sha256"; else shasum -a 256 -c "$a.sha256"; fi
  done
)

for r in "${RIDS[@]}"; do
  a="$(asset "$r")"; x="$work/x-$r"; mkdir -p "$x" "$stage/bin/$r"
  case "$a" in
    *.zip) unzip -q "$dl/$a" -d "$x"; cp "$x/codebase-memory-mcp.exe" "$stage/bin/$r/" ;;
    *) tar xzf "$dl/$a" -C "$x"; cp "$x/codebase-memory-mcp" "$stage/bin/$r/"; chmod +x "$stage/bin/$r/codebase-memory-mcp" ;;
  esac
  [[ -f "$stage/LICENSE" ]] || { cp "$x/LICENSE" "$stage/LICENSE"; cp "$x/THIRD_PARTY_NOTICES.md" "$stage/THIRD_PARTY_NOTICES.md"; }
done

mkdir -p "$stage/scripts" "$stage/results"
cp "$root/scripts/run.sh" "$root/scripts/run.bat" "$root/scripts/export.py" "$stage/scripts/"
chmod +x "$stage/scripts/run.sh"
# Version line under `name:`, as the dxworks instruments do (our version; CBM's is in CBM_VERSION).
awk -v v="$ours" '!/^version:/ {print} /^name:/ {print "version: " v}' "$root/instrument.v2.yml" > "$stage/instrument.v2.yml"
echo "$ours" > "$stage/VERSION"
echo "$version" > "$stage/CBM_VERSION"
cp "$root/README.md" "$stage/README.md"

rm -f "$out/cbm-voyager.zip"
(cd "$work/stage" && zip -qr -X "$out/cbm-voyager.zip" cbm)
echo "package: $(du -h "$out/cbm-voyager.zip" | cut -f1) $out/cbm-voyager.zip (instrument $ours, CBM $version)"
echo "$ours" > "$out/VERSION"
