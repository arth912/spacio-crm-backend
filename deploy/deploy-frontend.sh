#!/usr/bin/env bash
# Frontend deploy on the VPS. Usage: deploy-frontend.sh <dev|prod>
set -euo pipefail

ENV_NAME="${1:?usage: deploy-frontend.sh <dev|prod>}"
case "$ENV_NAME" in
  prod) APP_DIR=/var/www/spaceio/spacio-crm-frontend;     BRANCH=main; UNIT=spaceio-web;     PORT=3000 ;;
  dev)  APP_DIR=/var/www/spaceio-dev/spacio-crm-frontend; BRANCH=dev;  UNIT=spaceio-dev-web; PORT=3001 ;;
  *) echo "unknown env: $ENV_NAME" >&2; exit 2 ;;
esac

exec 9>"/var/lock/spaceio-web-deploy-${ENV_NAME}.lock"
flock -n 9 || { echo "another deploy is running"; exit 1; }

cd "$APP_DIR"
git fetch --prune origin
git reset --hard "origin/$BRANCH"
npm ci
npm run build
systemctl restart "$UNIT"

for _ in $(seq 1 15); do
  if curl -fsSI "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then
    echo "OK: $ENV_NAME frontend is up"
    exit 0
  fi
  sleep 2
done
echo "HEALTH CHECK FAILED"
journalctl -u "$UNIT" -n 40 --no-pager || true
exit 1
