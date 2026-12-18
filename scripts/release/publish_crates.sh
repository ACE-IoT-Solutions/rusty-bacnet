#!/usr/bin/env bash
# Local ACE publication from the matching GitHub Release, using Cargo's
# configured crates.io credentials. See docs/ci.md for the release sequence.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec python3 -u scripts/release/publish_crates.py "$@"
