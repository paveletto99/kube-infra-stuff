#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

"${LAB_DIR}/kind-cilium/kind-create-cluster-with-registry"

printf '\nCluster bootstrap complete.\n'
printf 'Use: export KUBECONFIG=%s\n' "${KIND_KUBECONFIG_FILE}"
