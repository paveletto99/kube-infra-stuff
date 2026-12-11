#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"

kubectl apply -f "${LAB_DIR}/manifests/00-namespace.yaml"
kubectl apply -f "${LAB_DIR}/manifests/10-gitea.yaml"
kubectl apply -f "${LAB_DIR}/manifests/20-orchestrator.yaml"
kubectl apply -f "${LAB_DIR}/manifests/30-telegram-adapter.yaml"

printf 'Waiting for Gitea and orchestrator rollouts...\n'
kubectl -n "${LAB_NAMESPACE}" rollout status deployment/gitea --timeout=3m
kubectl -n "${LAB_NAMESPACE}" rollout status deployment/orchestrator --timeout=3m

kubectl -n "${LAB_NAMESPACE}" get deploy,po,svc,pvc
