#!/usr/bin/env bash
# Backend deploy on the VPS. Usage: deploy-backend.sh <dev|prod>
# Installed to /opt/spaceio/ and run via sudo by the `deploy` user.
# Order: lock -> pg_dump backup -> pull -> install -> migrate -> restart -> health check.
set -euo pipefail

ENV_NAME="${1:?usage: deploy-backend.sh <dev|prod>}"
case "$ENV_NAME" in
  prod) APP_DIR=/var/www/spaceio/spacio-crm-backend;     BRANCH=main; UNIT=spaceio-api;     PORT=8000 ;;
  dev)  APP_DIR=/var/www/spaceio-dev/spacio-crm-backend; BRANCH=dev;  UNIT=""; PORT=8001
        COMPOSE="docker compose -f /var/www/spaceio-dev/docker-compose.yml" ;;
  *) echo "unknown env: $ENV_NAME" >&2; exit 2 ;;
esac

# No separate config file: the backup connection comes from the app's own .env.
#   BACKUP_DATABASE_URL (optional) -> used for pg_dump if set; else DATABASE_URL.
# Supabase pooler on 6543 (transaction mode) cannot run pg_dump, so it is switched to 5432 (session mode).
# HEALTH_HOST = first entry of ALLOWED_HOSTS (so the health check passes the host filter).
ENV_FILE="$APP_DIR/.env"
[ -r "$ENV_FILE" ] || { echo "missing $ENV_FILE" >&2; exit 2; }
env_get() { grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | sed -e "s/^['\"]//" -e "s/['\"]\$//" || true; }

RAW_URL="$(env_get BACKUP_DATABASE_URL)"
[ -n "$RAW_URL" ] || RAW_URL="$(env_get DATABASE_URL)"
[ -n "$RAW_URL" ] || { echo "no DATABASE_URL in $ENV_FILE" >&2; exit 2; }
PG_URL="${RAW_URL/postgresql+asyncpg:/postgresql:}"   # libpq needs a plain postgresql:// URL
PG_URL="${PG_URL%%\?*}"                                # drop driver-specific query params
PG_URL="${PG_URL/:6543\//:5432/}"                       # pooler transaction port -> session port
PG_URL="${PG_URL}?sslmode=require"

HEALTH_HOST="$(env_get ALLOWED_HOSTS | cut -d, -f1 | tr -d ' ')"
HEALTH_HOST="${HEALTH_HOST:-localhost}"

BACKUP_DIR="/var/backups/spaceio/${ENV_NAME}"
KEEP=14

exec 9>"/var/lock/spaceio-deploy-${ENV_NAME}.lock"
flock -n 9 || { echo "another deploy is running"; exit 1; }

umask 077
install -d -m 700 "$BACKUP_DIR"
BACKUP="$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ).dump"

echo "==> [$ENV_NAME] backing up database to $BACKUP"
pg_dump --format=custom --no-owner --file="$BACKUP" "$PG_URL"
[ -s "$BACKUP" ] || { echo "backup is empty, aborting"; exit 1; }
chmod 600 "$BACKUP"
# keep the newest $KEEP dumps
ls -1t "$BACKUP_DIR"/*.dump | tail -n +$((KEEP + 1)) | xargs -r rm -f --

cd "$APP_DIR"
echo "==> pulling origin/$BRANCH"
git fetch --prune origin
git reset --hard "origin/$BRANCH"

if [ "$ENV_NAME" = "dev" ]; then
  echo "==> building dev image"
  $COMPOSE build api
  echo "==> running migrations in the new image (running container keeps serving if this fails)"
  if ! $COMPOSE run --rm --no-deps api python migrate.py; then
    echo "MIGRATION FAILED. Backup: $BACKUP"
    exit 1
  fi
  echo "==> restarting dev api"
  $COMPOSE up -d api redis
else
  echo "==> installing dependencies"
  [ -d .venv ] || python3 -m venv .venv
  .venv/bin/pip install --quiet --upgrade pip
  .venv/bin/pip install --quiet -r requirements.txt

  echo "==> running migrations (db.py loads .env from the app dir; old code keeps serving if this fails)"
  if ! .venv/bin/python migrate.py; then
    echo "MIGRATION FAILED. Backup: $BACKUP"
    exit 1
  fi

  echo "==> restarting $UNIT"
  systemctl restart "$UNIT"
fi

echo "==> health check"
HOST_HEADER="${HEALTH_HOST:-localhost}"
for _ in $(seq 1 15); do
  if curl -fsS -H "Host: $HOST_HEADER" "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "OK: $ENV_NAME backend is healthy. Backup: $BACKUP"
    exit 0
  fi
  sleep 2
done

echo "HEALTH CHECK FAILED. Backup: $BACKUP"
if [ "$ENV_NAME" = "dev" ]; then $COMPOSE logs --tail=40 api || true; else journalctl -u "$UNIT" -n 40 --no-pager || true; fi
exit 1
