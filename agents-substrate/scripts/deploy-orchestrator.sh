#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"
export PATH="${LAB_DIR}/bin:${PATH}"

# 1. Grant orchestrator ServiceAccount owner access on Substrate atespace opencode-lab
printf 'Ensuring Substrate AccessPolicy for opencode-lab:orchestrator...\n'
POLICY_YAML="$(cat <<EOF
bindings:
- role: owner
  members:
  - user:system:serviceaccount:${LAB_NAMESPACE}:orchestrator
EOF
)"
existing_policy="$(kubectl ate get access-policy -a "${LAB_NAMESPACE}" -o yaml 2>/dev/null || true)"
if grep -q "system:serviceaccount:${LAB_NAMESPACE}:orchestrator" <<< "${existing_policy}"; then
  printf 'AccessPolicy already grants %s:orchestrator.\n' "${LAB_NAMESPACE}"
else
  kubectl ate delete access-policy -a "${LAB_NAMESPACE}" 2>/dev/null || true
  printf '%s\n' "${POLICY_YAML}" | kubectl ate create access-policy -a "${LAB_NAMESPACE}" -f -
fi

# 2. Build and push orchestrator image to local kind-registry
IMAGE="localhost:${KIND_REGISTRY_PORT}/opencode-orchestrator:v0.4.0"
printf 'Building and pushing %s...\n' "${IMAGE}"
docker build -f "${LAB_DIR}/orchestrator/Dockerfile" -t "${IMAGE}" "${LAB_DIR}"
docker push "${IMAGE}"

# Reuse the signing secret on every rollout. Keep its value out of argv, logs and files.
if [[ -z "$(kubectl -n "${LAB_NAMESPACE}" get secret gitea-review-hook --ignore-not-found -o name)" ]]; then
  python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_hex(32))' |
    kubectl -n "${LAB_NAMESPACE}" create secret generic gitea-review-hook --from-file=secret=/dev/stdin
fi

# 3. Apply manifest and wait for rollout
printf 'Deploying orchestrator...\n'
kubectl apply -f "${LAB_DIR}/manifests/20-orchestrator.yaml"
kubectl -n "${LAB_NAMESPACE}" rollout restart deployment/orchestrator
kubectl -n "${LAB_NAMESPACE}" rollout status deployment/orchestrator --timeout=3m

kubectl -n "${LAB_NAMESPACE}" exec deploy/orchestrator -- \
  python3 -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/healthz").read().decode())'
