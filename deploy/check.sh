#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

for script in deploy/*.sh; do
  bash -n "$script"
done
node --check dist/app.js
node --check dist/workspace.js
python3 -m compileall -q ./*.py deploy/smoke.py
python3 deploy/smoke.py
