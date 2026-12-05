#!/usr/bin/env bash
# Safe, verified cutover script for 114.55.113.128 (Goldbach v3 Pull Worker).
# Starts gb-worker and verifies live heartbeat registration BEFORE optionally stopping legacy CI!
set -euo pipefail

: "${GB_WORKER_TOKEN:?Set GB_WORKER_TOKEN from cutover-47.sh output before running}"
GB_URL="${GB_URL:-https://www.goldbach.tech}"
STOP_LEGACY="${STOP_LEGACY:-0}"
APP_DIR=/opt/goldbach-v3

echo "==> [1/4] Verifying required Lean/Leck base & guard exist on this host"
test -d /opt/goldbach-ci/proof-bases/current/lean
test -f /opt/goldbach-ci/proof-bases/current/.github/scripts/outside-guard.mjs
test -d /opt/goldbach-ci/toolchains/lean-4.36.0
test -f /opt/goldbach-ci/controller/verify_proof.py

echo "==> [2/4] Writing /etc/goldbach-v3/worker.env"
mkdir -p /etc/goldbach-v3
cat > /etc/goldbach-v3/worker.env <<EOF
GB_URL=${GB_URL}
GB_WORKER_TOKEN=${GB_WORKER_TOKEN}
GB_WORKER_ID=main-ci-64c
GB_WORKER_SLOTS=4
GB_WORKER_CAPABILITIES=standard,grh,statement
GB_WORKER_ENGINE=leck
EOF
chmod 600 /etc/goldbach-v3/worker.env

echo "==> [3/4] Installing & starting gb-worker.service and verifying live heartbeat"
cp "${APP_DIR}/deploy/systemd/gb-worker.service" /etc/systemd/system/gb-worker.service
systemctl daemon-reload
systemctl enable --now gb-worker.service

FOUND=0
for i in $(seq 1 15); do
  if curl -fsS -m 5 "${GB_URL}/api/v1/workers" | grep -q '"worker_id":"main-ci-64c"'; then
    FOUND=1
    break
  fi
  sleep 1
done
if [ "${FOUND}" -ne 1 ]; then
  echo "ERROR: main-ci-64c failed to register heartbeat on ${GB_URL}; legacy CI untouched!" >&2
  systemctl status gb-worker.service --no-pager -n 20 || true
  exit 1
fi
echo "OK: main-ci-64c is online and registered on ${GB_URL}"

if [ "${STOP_LEGACY}" != "1" ]; then
  echo "==> [4/4] Legacy CI left running. Run a real Leck verification smoke test, then re-run with STOP_LEGACY=1 to stop legacy CI."
  exit 0
fi

echo "==> [4/4] STOP_LEGACY=1 confirmed -> stopping legacy Jenkins & old CI daemons/timers"
systemctl disable --now \
  goldbach-ci-webhook.service \
  goldbach-ci-site-runner.service \
  goldbach-ci-elastic-formal.service \
  goldbach-ci-elastic-ingress.service \
  goldbach-ci-jit-ingress.service \
  goldbach-ci-kproof-shadow.service \
  goldbach-ci-relay-tunnel.service \
  goldbach-ci-desk-poll.timer \
  goldbach-ci-desk-outbox.timer \
  goldbach-ci-proof-merge.timer \
  goldbach-ci-proof-merge.path \
  goldbach-ci-proof-siblings.timer \
  goldbach-ci-staging-dispatch.timer \
  goldbach-ci-staging-checks.timer \
  goldbach-ci-ai4s-bridge@receipts.timer \
  goldbach-ci-elastic-audit.timer \
  goldbach-ci-elastic-base-sync.timer \
  goldbach-ci-jit-monitor.timer \
  goldbach-ci-jit-audit.timer \
  goldbach-ci-jit-return.timer \
  goldbach-ci-jit-upgrade.timer 2>/dev/null || true

docker stop \
  goldbach-ci-jenkins-1 \
  goldbach-ci-staging-jenkins-1 \
  goldbach-ci-isolated-site-agent \
  goldbach-ci-site-replay-agent \
  goldbach-ci-staging-agent 2>/dev/null || true

echo "==> DONE! Legacy CI stopped; gb-worker.service is active."
