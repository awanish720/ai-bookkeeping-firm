#!/usr/bin/env bash
# Assemble the files for the Hugging Face Space.   scripts/make_space.sh [target_dir]   (default build/space)
#
# The Space repo gets a small subset of this project: the UI, the agent and tools it imports, the committed
# cache and bundled synthetic bills, and the eval results. Only the items listed below are replaced in the
# target, so pointing it at a folder that already has other files (even a .git folder) is safe.
# Upload the result with:  hf upload USER/SPACE build/space . --repo-type=space   (plain git push is rejected for
# larger binary files such as the bill images).
# It refuses to finish if anything that looks like a secret ended up in the output.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-build/space}"
mkdir -p "$OUT"

for item in README.md Dockerfile requirements.txt .streamlit app agent tools data demo evals; do
  rm -rf "${OUT:?}/$item"
done

cp deploy/space/README.md deploy/space/Dockerfile "$OUT/"
cp requirements-ui.txt "$OUT/requirements.txt"
mkdir -p "$OUT/.streamlit" && cp deploy/space/.streamlit/config.toml "$OUT/.streamlit/"

RS=(rsync -a --exclude '__pycache__' --exclude '*.pyc')
mkdir -p "$OUT/app" "$OUT/data" "$OUT/evals"
"${RS[@]}" agent tools demo "$OUT/"
cp app/__init__.py app/demo.py app/streamlit_app.py "$OUT/app/"
cp data/__init__.py data/client.json data/gst_rates.json data/rate_sources.json "$OUT/data/"
"${RS[@]}" data/cache "$OUT/data/"
"${RS[@]}" evals/results "$OUT/evals/"

# Safety net: no env files, no keys, no ledgers.
if find "$OUT" -path "$OUT/.git" -prune -o \( -name ".env*" -o -name "*.db" \) -print | grep -q .; then
  echo "ABORT: an env file or database is in $OUT" >&2; exit 1; fi
if grep -rIlE "AIza[0-9A-Za-z_-]{20,}|GEMINI_API_KEY=[A-Za-z0-9_-]{10,}|OLOSTEP_API_KEY=[A-Za-z0-9_-]{10,}" \
     --exclude-dir=.git "$OUT" | grep -q .; then
  echo "ABORT: something that looks like an API key is in $OUT" >&2; exit 1; fi

echo "Space files ready in $OUT:"
(cd "$OUT" && find . -path ./.git -prune -o -type f -print | wc -l | xargs echo "  files:")
du -sh "$OUT" | awk '{print "  size: " $1}'
