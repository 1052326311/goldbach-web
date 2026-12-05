#!/usr/bin/env bash
# Safe, health-gated cutover script for 47.108.30.3 (Goldbach v3).
# Brings up and verifies gb-server + seed integrity + www-data socket access + bootstrap tokens
# BEFORE touching Nginx or stopping legacy services!
set -euo pipefail

APP_DIR=/opt/goldbach-v3
STATE_DIR=/var/lib/goldbach-v3
BACKUP_DIR=/var/backups/goldbach-pre-v3-$(date +%Y%m%d-%H%M%S)
# Must point to a complete proof-base snapshot containing lean/Conjectures/**/*.lean matching verified-imports.json
: "${SEED_LEAN_ROOT:?Set SEED_LEAN_ROOT to a directory containing lean/Conjectures/**/*.lean and research/{gaps,problems}.json}"
SEED_VERIFIED_INDEX="${SEED_VERIFIED_INDEX:-${SEED_LEAN_ROOT}/verified-imports.json}"
SEED_GAPS="${SEED_GAPS:-${SEED_LEAN_ROOT}/research/gaps.json}"
SEED_PROBLEMS="${SEED_PROBLEMS:-${SEED_LEAN_ROOT}/research/problems.json}"

echo "==> [1/7] Backing up current Nginx config to ${BACKUP_DIR}"
mkdir -p "${BACKUP_DIR}"
cp -a /etc/nginx/sites-enabled/goldbach.tech "${BACKUP_DIR}/"

echo "==> [2/7] Strict seed import into ${STATE_DIR} (aborts on any missing file or SHA-256 mismatch)"
mkdir -p "${STATE_DIR}"
PYTHONPATH="${APP_DIR}" python3 "${APP_DIR}/scripts/import_seed.py" \
  --state "${STATE_DIR}" \
  --gaps "${SEED_GAPS}" \
  --problems "${SEED_PROBLEMS}" \
  --verified-imports "${SEED_VERIFIED_INDEX}" \
  --lean-root "${SEED_LEAN_ROOT}"

echo "==> [3/7] Installing & starting gb-server.service (legacy services still serving)"
cp "${APP_DIR}/deploy/systemd/gb-server.service" /etc/systemd/system/gb-server.service
systemctl daemon-reload
systemctl enable --now gb-server.service

echo "==> [4/7] Verifying /health over Unix socket as root AND as nginx user (www-data)"
for i in $(seq 1 20); do
  if [ -S /run/goldbach-v3/server.sock ]; then break; fi
  sleep 0.25
done
test -S /run/goldbach-v3/server.sock
HEALTH_JSON="$(curl --unix-socket /run/goldbach-v3/server.sock -fsS http://localhost/health)"
echo "root health: ${HEALTH_JSON}"
WWW_HEALTH="$(su -s /bin/sh www-data -c 'curl --unix-socket /run/goldbach-v3/server.sock -fsS http://localhost/health')"
echo "www-data health: ${WWW_HEALTH}"

echo "==> [5/7] Issuing bootstrap tokens BEFORE switching Nginx (works from any CWD)"
echo "--- ADMIN + PUBLISHER + SUBMIT TOKEN ---"
PYTHONPATH="${APP_DIR}" python3 -m server.admin --state "${STATE_DIR}" token issue --handle admin --scopes admin,publish,submit --label bootstrap-admin
echo "--- WORKER TOKEN (paste into 114.55.113.128 & ECS /etc/goldbach-v3/worker.env) ---"
PYTHONPATH="${APP_DIR}" python3 -m server.admin --state "${STATE_DIR}" token issue --handle worker-pool --scopes worker --label bootstrap-worker

echo "==> [6/7] Switching Nginx www.goldbach.tech -> goldbach-v3 and verifying HTTPS /health"
cp "${APP_DIR}/deploy/nginx-goldbach-v3.conf" /etc/nginx/sites-enabled/goldbach.tech
if ! nginx -t; then
  echo "ERROR: nginx -t failed, restoring backup!" >&2
  cp -a "${BACKUP_DIR}/goldbach.tech" /etc/nginx/sites-enabled/goldbach.tech
  exit 1
fi
systemctl reload nginx
PUBLIC_HEALTH="$(curl -fsS -m 10 https://www.goldbach.tech/health)"
echo "public https health: ${PUBLIC_HEALTH}"

echo "==> [7/7] Stopping legacy web timers & compose containers ONLY AFTER public HTTPS succeeded"
systemctl disable --now \
  goldbach-prod-release.timer \
  goldbach-compose-data.timer \
  goldbach-catalogue.timer \
  goldbach-public-bundle.timer \
  goldbach-watchdog.timer 2>/dev/null || true

docker stop goldbach-prod-blue-web-1 goldbach-prod-green-web-1 2>/dev/null || true
systemctl disable --now goldbach-web.service 2>/dev/null || true

echo "==> DONE! Goldbach v3 is live on https://www.goldbach.tech"
