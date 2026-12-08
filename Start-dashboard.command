#!/bin/zsh
set -e
cd -- "${0:A:h}"
review_python="$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3"
if [[ ! -x "$review_python" ]]; then
  review_python=python3
fi
exec "$review_python" -B server.py
