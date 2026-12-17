#!/bin/sh
set -eu
cd "$(dirname "$0")"
[ "$(uname -sm)" = "Darwin arm64" ] || { echo "This setup needs a Mac with Apple silicon."; exit 2; }
command -v swiftc >/dev/null || { echo "Install the command line developer tools first: run  xcode-select --install  and try again."; exit 2; }
if [ "$PWD" = "/Volumes/Storage/AI Projects/projects/tag-skill" ]; then
  python3 -B "../../tools/storage/external_run.py" status >/dev/null
fi
[ ! -e .runtime/env ] || { echo 'Existing environment preserved'; exit 1; }
mkdir -p .runtime/tmp .runtime/bin
export TMPDIR="$PWD/.runtime/tmp" MAMBA_ROOT_PREFIX="$PWD/.runtime/mamba" XDG_CACHE_HOME="$PWD/.runtime/tmp"
curl -fsSL --retry 2 https://micro.mamba.pm/api/micromamba/osx-arm64/latest -o "$TMPDIR/mamba.tar.bz2"
tar -xjf "$TMPDIR/mamba.tar.bz2" -C .runtime bin/micromamba
.runtime/bin/micromamba --no-rc create -y -p "$PWD/.runtime/env" -f environment.yml
curl -fsSL --retry 2 https://github.com/acoustid/chromaprint/releases/download/v1.6.2/chromaprint-fpcalc-1.6.2-macos-arm64.tar.gz -o "$TMPDIR/fp.tgz"
echo "f3bc56cb42d89a01237bb3f3629329e4ec75f7c1b0217acf6e9bf952ac47979b  $TMPDIR/fp.tgz" | shasum -a 256 -c -
tar -xzf "$TMPDIR/fp.tgz" -C "$TMPDIR"
cp "$TMPDIR/chromaprint-fpcalc-1.6.2-macos-arm64/fpcalc" .runtime/bin/
swiftc -module-cache-path "$TMPDIR/modules" -O tag/scripts/recognize.swift -o .runtime/bin/tag-ocr
./run doctor
