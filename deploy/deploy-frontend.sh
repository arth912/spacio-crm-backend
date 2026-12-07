#!/usr/bin/env bash
# Frontend deploy on the VPS. Usage: deploy-frontend.sh <dev|prod>
# prod: systemd + npm build.  dev: docker compose (see docker-compose.dev.yml).
set -euo pipefail

ENV_NAME="${1:?usage: deploy-frontend.sh <dev|prod>}"
case "$ENV_NAME" in
  prod) APP_DIR=/var/www/spaceio/spacio-crm-frontend;     BRANCH=main; UNIT=spaceio-web; PORT=3000 ;;
  dev)  APP_DIR=/var/www/spaceio-dev/spacio-crm-frontend; BRANCH=dev;  UNIT="";          PORT=3001
        COMPOSE="docker compose -f /var/www/spaceio-dev/docker-compose.yml" ;;
  *) echo "unknown env: $ENV_NAME" >&2; exit 2 ;;
esac

exec 9>"/var/lock/spaceio-web-deploy-${ENV_NAME}.lock"
flock -n 9 || { echo "another deploy is running"; exit 1; }

cd "$APP_DIR"
git fetch --prune origin
git reset --hard "origin/$BRANCH"

if [ "$ENV_NAME" = "dev" ]; then
  $COMPOSE build web
  $COMPOSE up -d web
else
  npm ci
  npm run build
  systemctl restart "$UNIT"
fi

for _ in $(seq 1 15); do
  if curl -fsSI "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then
    echo "OK: $ENV_NAME frontend is up"
    exit 0
  fi
  sleep 2
done
echo "HEALTH CHECK FAILED"
if [ "$ENV_NAME" = "dev" ]; then $COMPOSE logs --tail=40 web || true; else journalctl -u "$UNIT" -n 40 --no-pager || true; fi
exit 1
