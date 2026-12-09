#!/usr/bin/env bash
set -euo pipefail

commit=${1:?Expected the Git commit SHA}
[[ "$commit" =~ ^[0-9a-f]{40}$ && $EUID -eq 0 ]] || exit 2
docker compose version >/dev/null

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/review-manager
data=/var/lib/review-manager
legacy_service=review-manager.service
image=review-manager:$commit

install -d -m 0755 "$app" "$app/docker-releases"
exec 9>"$app/deploy.lock"
flock 9

if ! id review-manager >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin review-manager
fi
install -d -m 0750 -o review-manager -g review-manager "$data"
if [[ ! -e "$data/review.sqlite3" ]]; then
  if [[ -e /etc/review-manager/s3-backup.ini ]]; then
    python3 "$source_dir/deploy/backup.py" restore --data "$data"
  elif [[ -z "$(find "$data" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
    install -m 0600 -o review-manager -g review-manager "$source_dir/review.sqlite3" "$data/.review.sqlite3.new"
    mv -T -- "$data/.review.sqlite3.new" "$data/review.sqlite3"
  else
    printf 'The data directory is not empty and the main database is missing. Restore the complete backup before deploying.\n' >&2
    exit 1
  fi
fi

release=$(mktemp -d "$app/docker-releases/$commit.XXXXXX")
previous=$(readlink "$app/docker-current" || true)
legacy_running=0
compose_started=0

compose() {
  local directory=$1
  shift
  docker compose --project-name review-manager --env-file "$directory/production.env" \
    -f "$directory/compose.yaml" "$@"
}

rollback() {
  local result=$?
  if (( result == 0 )); then
    return
  fi
  set +e
  if (( compose_started )); then
    compose "$release" logs --tail 30 >&2
    if [[ -n "$previous" ]]; then
      compose "$previous" up -d --wait --wait-timeout 35 --no-build
    else
      compose "$release" down
    fi
  fi
  if (( legacy_running )); then
    systemctl enable --now "$legacy_service"
  fi
  rm -rf -- "$release"
  exit "$result"
}
trap rollback EXIT

install -m 0644 "$source_dir/compose.yaml" "$release/compose.yaml"
printf 'REVIEW_IMAGE=%s\nREVIEW_UID=%s\nREVIEW_GID=%s\n' \
  "$image" "$(id -u review-manager)" "$(id -g review-manager)" >"$release/production.env"

docker build --tag "$image" "$source_dir"
if systemctl is-active --quiet "$legacy_service"; then
  legacy_running=1
  systemctl stop "$legacy_service"
  install -d -m 0700 "$app/backups"
  backup=$(mktemp -d "$app/backups/pre-docker.XXXXXX")
  cp -a -- "$data/." "$backup/"
  printf 'Saved the pre-Docker data backup to %s\n' "$backup"
fi

compose_started=1
compose "$release" up -d --wait --wait-timeout 35 --no-build
if (( legacy_running )); then
  systemctl disable "$legacy_service"
fi
ln -s -- "$release" "$release/.current"
mv -Tf -- "$release/.current" "$app/docker-current"
printf 'Deployed %s on port 4174\n' "$commit"
