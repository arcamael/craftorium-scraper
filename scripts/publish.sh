#!/usr/bin/env bash
# Render the dashboard, and optionally publish it to GitHub Pages.
#
#   scripts/publish.sh            # render from MongoDB into web/index.html, print a file:// URL
#   scripts/publish.sh --daily    # run the full pipeline first, then render
#   scripts/publish.sh --deploy   # publish: trigger the Actions workflow (it renders + deploys)
#
# Pages is deployed from GitHub Actions, not from your machine, so --deploy dispatches
# .github/workflows/publish-dashboard.yml rather than uploading anything locally. The
# local render is for previewing before you publish.
#
# Needs the same .env as any other command (TELEGRAM_API_ID/HASH are read at import time
# even for a render-only run). --deploy additionally needs the `gh` CLI, authenticated.
set -euo pipefail

cd "$(dirname "$0")/.."

run_daily=0
deploy=0
for arg in "$@"; do
  case "$arg" in
    --daily) run_daily=1 ;;
    --deploy) deploy=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ "$deploy" = 1 ]; then
  gh workflow run publish-dashboard.yml
  echo "dispatched — follow it with: gh run watch"
  exit 0
fi

if [ "$run_daily" = 1 ]; then
  python -m craftorium daily
fi

python -m craftorium dashboard --out web/index.html
echo "preview: file://$PWD/web/index.html"
