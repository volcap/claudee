#!/usr/bin/env bash
# Clone the two analysis engines into vendor/ at the exact commits this project was built against.
# Phase 1 does not import them yet; Phases 2 and 3 do. Upgrade only by changing a pin and re-running the adapter tests.
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p vendor

clone_pinned() {
  local name="$1" url="$2" commit="$3"
  if [ ! -d "vendor/$name/.git" ]; then
    git clone --filter=blob:none "$url" "vendor/$name"
  fi
  git -C "vendor/$name" fetch --quiet origin "$commit" || git -C "vendor/$name" fetch --quiet origin
  git -C "vendor/$name" checkout --quiet "$commit"
  echo "vendor/$name -> $(git -C "vendor/$name" rev-parse --short HEAD)"
}

# US engine: virattt/ai-hedge-fund (MIT), version 2.7.2
clone_pinned ai-hedge-fund https://github.com/virattt/ai-hedge-fund.git 4b9a91e472baa05fe7c6fed0804fee8370b2fdb0

# India engine: installed by scripts/setup_india_engine.py

