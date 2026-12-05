#!/usr/bin/env bash
# Kept so the original install command still works. The installer now lives in
# scripts/install.sh and is normally run with `make install`.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
exec bash scripts/install.sh "$@"
