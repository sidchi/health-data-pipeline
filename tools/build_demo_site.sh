#!/usr/bin/env bash
# Build the public demo site from the committed synthetic sample.
#
#   tools/build_demo_site.sh [OUT_DIR]      # default: site/
#
# The same three steps `docker compose up` performs, without Docker or nginx:
#   1. sample -> DuckDB -> daily view + weekly insights   (python -m health_pipeline.run)
#   2. dashboard static build                              (npm ci && npm run build)
#   3. combine them into one static directory              (python -m tools.build_site)
#
# The GitHub Pages and release workflows run this script, so what CI deploys is
# exactly what you get locally. Needs Python with requirements-pipeline.txt and
# Node 22. Writes only to .site-build/, dashboard/dist/ and OUT_DIR (all
# git-ignored).
set -euo pipefail

cd "$(dirname "$0")/.."
OUT="${1:-site}"
WORK=".site-build"

rm -rf "$WORK"
python -m health_pipeline.run --data-dir "$WORK"

(cd dashboard && npm ci --no-audit --no-fund && npm run build)

python -m tools.build_site \
  --dashboard dashboard/dist \
  --pipeline "$WORK/public" \
  --out "$OUT" --force \
  --banner "Synthetic sample data, not a real person."
