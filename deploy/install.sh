#!/usr/bin/env bash
set -euo pipefail

commit=${1:?Expected the Git commit SHA}
[[ "$commit" =~ ^[0-9a-f]{40}$ && $EUID -eq 0 ]] || exit 2
for program in python3 systemctl curl flock runuser; do
  command -v "$program" >/dev/null
done

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/review-manager
data=/var/lib/review-manager
service=review-manager.service
install -d -m 0755 "$app" "$app/releases"
exec 9>"$app/deploy.lock"
flock 9

if ! id review-manager >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$data" --shell /usr/sbin/nologin review-manager
fi
install -d -m 0750 -o review-manager -g review-manager "$data"
if [[ ! -e "$data/review.sqlite3" ]]; then
  install -m 0600 -o review-manager -g review-manager "$source_dir/review.sqlite3" "$data/.review.sqlite3.new"
  mv -T -- "$data/.review.sqlite3.new" "$data/review.sqlite3"
fi

release=$(mktemp -d "$app/releases/$commit.XXXXXX")
previous=$(readlink "$app/current" || true)
switched=0

activate() {
  ln -s -- "$1" "$release/.current"
  mv -Tf -- "$release/.current" "$app/current"
}

rollback() {
  result=$?
  if (( result == 0 )); then
    return
  fi
  set +e
  if (( switched )); then
    journalctl -u "$service" -n 25 --no-pager >&2
    if [[ -n "$previous" ]]; then
      activate "$previous" && systemctl restart "$service"
    else
      systemctl stop "$service"
      rm -f -- "$app/current"
    fi
  fi
  if [[ "$(readlink "$app/current" || true)" != "$release" ]]; then
    rm -rf -- "$release"
  fi
  exit "$result"
}
trap rollback EXIT

cp -a -- "$source_dir/." "$release/"
rm -- "$release/review.sqlite3"
chown -R review-manager:review-manager "$release"
runuser -u review-manager -- python3 -m venv "$release/.venv"
runuser -u review-manager -- "$release/.venv/bin/python" -m pip install --no-cache-dir -r "$release/requirements.txt"
chown -R root:root "$release"
chmod 0755 "$release"

install -m 0644 "$source_dir/deploy/review-manager.service" "/etc/systemd/system/$service"
systemctl daemon-reload
activate "$release"
switched=1
systemctl restart "$service"
for attempt in {1..20}; do
  if systemctl is-active --quiet "$service" &&
     curl --fail --silent --max-time 2 http://127.0.0.1:4174/ >/dev/null; then
    systemctl enable "$service"
    printf 'Deployed %s on port 4174\n' "$commit"
    exit 0
  fi
  sleep 1
done
printf 'ReviewManager did not become healthy.\n' >&2
exit 1
