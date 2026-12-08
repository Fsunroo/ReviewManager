#!/usr/bin/env bash
set -euo pipefail

target=${1:?Usage: bash deploy/push.sh SSH_ALIAS [COMMIT]}
[[ "$target" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || exit 2
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
commit=$(git rev-parse --verify "${2:-HEAD}^{commit}")

git archive --format=tar.gz "$commit" |
  ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 "$target" "
    set -eu
    stage=\$(mktemp -d)
    trap 'rm -rf -- \"\$stage\"' EXIT
    tar -xzf - -C \"\$stage\"
    bash \"\$stage/deploy/install.sh\" '$commit'
  "
