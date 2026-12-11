#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"

GITEA_LOCAL_PORT="${GITEA_LOCAL_PORT:-13000}"
DASHBOARD_LOCAL_PORT="${DASHBOARD_LOCAL_PORT:-18080}"

printf 'Forwarding Gitea      -> http://localhost:%s (ClusterIP svc/gitea:3000)\n' "${GITEA_LOCAL_PORT}"
printf 'Forwarding Dashboard  -> http://localhost:%s (ClusterIP svc/orchestrator:8080)\n' "${DASHBOARD_LOCAL_PORT}"
printf 'Press Ctrl+C to stop both port-forwards.\n'

pids=()
cleanup() {
  for pid in "${pids[@]:-}"; do
    kill -TERM "${pid}" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

kubectl -n "${LAB_NAMESPACE}" port-forward --address 127.0.0.1 svc/gitea "${GITEA_LOCAL_PORT}:3000" &
pids+=("$!")
kubectl -n "${LAB_NAMESPACE}" port-forward --address 127.0.0.1 svc/orchestrator "${DASHBOARD_LOCAL_PORT}:8080" &
pids+=("$!")

wait
