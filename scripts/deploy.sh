#!/usr/bin/env bash
# Canli yayin: temiz origin/main'in kaynagini gonderir. Sunucuda derleme YOK;
# imaj yalniz bagimlilik tasir. Bagimlilik degistiyse betik durur (imaj yerelde uretilir).
set -euo pipefail
export LC_ALL=C

SERVER="${SCRAPER_DEPLOY_SERVER:?SCRAPER_DEPLOY_SERVER gerekli (kullanici@sunucu ya da ssh takma adi)}"
APP_DIR="${SCRAPER_APP_DIR:-/var/www/vps-guezel/scraper-service}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ "$APP_DIR" =~ ^/var/www/[a-zA-Z0-9/_-]+$ ]] || { echo "Gecersiz SCRAPER_APP_DIR" >&2; exit 2; }

cd "$ROOT"
git fetch -q origin main
[[ -z "$(git status --porcelain)" ]] || { echo "Calisma agaci temiz degil." >&2; exit 1; }
REV="$(git rev-parse HEAD)"
[[ "$REV" == "$(git rev-parse origin/main)" ]] || { echo "Yalniz origin/main yayinlanir." >&2; exit 1; }

STAGE="$APP_DIR/.yayin-$REV"
git archive "$REV" src docker-compose.yml docker-compose.prod.yml requirements.txt \
  | ssh "$SERVER" "rm -rf -- '$STAGE' && mkdir -p -- '$STAGE' && tar -xf - -C '$STAGE'"

ssh "$SERVER" bash -s -- "$APP_DIR" "$STAGE" "$REV" <<'REMOTE'
set -euo pipefail
export LC_ALL=C
app="$1" stage="$2" rev="$3"
exec 9>"$app/.yayin.lock"
flock -n 9 || { echo "Baska bir yayin suruyor." >&2; exit 1; }
cd "$app"
previous="$app/.yayin-onceki"
entries=(src docker-compose.yml docker-compose.prod.yml requirements.txt)
compose() { docker compose -f docker-compose.yml -f docker-compose.prod.yml "$@"; }
healthy() {
  for _ in $(seq 1 30); do
    curl -fsS -m 5 -o /dev/null http://127.0.0.1:8200/health && return 0
    sleep 2
  done
  return 1
}

compose exec -T api python - < <(printf 'REQ = """%s"""\n' "$(cat "$stage/requirements.txt")"; cat <<'PY'
import sys
from importlib.metadata import PackageNotFoundError, version
from packaging.requirements import Requirement

bad = []
for line in REQ.splitlines():
    line = line.split("#")[0].strip()
    if not line or line.startswith("-"):
        continue
    req = Requirement(line)
    if req.name.startswith("pytest"):
        continue
    try:
        ok = req.specifier.contains(version(req.name), prereleases=True)
    except PackageNotFoundError:
        ok = False
    if not ok:
        bad.append(line)
if bad:
    sys.exit("Imajda karsilanmayan bagimlilik: " + ", ".join(bad))
PY
)

(cd "$stage" && docker compose --env-file "$app/.env" -f docker-compose.yml -f docker-compose.prod.yml config --no-env-resolution -q)

rm -rf -- "$previous"; mkdir -- "$previous"
for e in "${entries[@]}"; do mv -T -- "$e" "$previous/$e"; mv -T -- "$stage/$e" "$e"; done
if compose up -d --no-build --no-deps --force-recreate api worker && healthy; then
  printf '%s\n' "$rev" > REVISION
  rm -rf -- "$previous" "$stage"
  echo "yayinda: $rev"
else
  echo "Saglik kontrolu gecmedi, onceki surume donuluyor." >&2
  for e in "${entries[@]}"; do rm -rf -- "$e"; mv -T -- "$previous/$e" "$e"; done
  compose up -d --no-build --no-deps --force-recreate api worker
  rm -rf -- "$previous" "$stage"
  healthy || echo "Onceki surum de saglikli degil." >&2
  exit 1
fi
REMOTE
