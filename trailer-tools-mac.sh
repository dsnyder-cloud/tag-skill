#!/bin/sh
# Adds (or updates) the tools the optional trailer downloads need: yt-dlp and Node, inside this folder's .runtime.
# Run it once after turning trailers on, and again when trailer downloads start failing: video sites change often
# and the downloader is updated to keep up.
set -eu
cd "$(dirname "$0")"
[ -x .runtime/bin/micromamba ] && [ -x .runtime/env/bin/python3 ] || { echo "Set up Tag first: ./install.sh"; exit 2; }
if [ "$PWD" = "/Volumes/Storage/AI Projects/projects/tag-skill" ]; then
  python3 -B "../../tools/storage/external_run.py" status >/dev/null
fi
mkdir -p .runtime/tmp
export TMPDIR="$PWD/.runtime/tmp" MAMBA_ROOT_PREFIX="$PWD/.runtime/mamba" XDG_CACHE_HOME="$PWD/.runtime/tmp" PIP_CACHE_DIR="$PWD/.runtime/tmp/pip"
[ -x .runtime/env/bin/node ] && [ -x .runtime/env/bin/pip ] || .runtime/bin/micromamba --no-rc install -y -p "$PWD/.runtime/env" -c conda-forge nodejs pip
.runtime/env/bin/python3 -m pip install --quiet --upgrade "yt-dlp[default,curl-cffi]"
rm -rf .runtime/tmp/pip
echo "yt-dlp $(.runtime/env/bin/yt-dlp --version), node $(.runtime/env/bin/node --version)"
