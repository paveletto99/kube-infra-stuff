#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"
export KUBECTL_CONTEXT="kind-${KIND_CLUSTER_NAME}"
export ATE_INSTALL_KIND="true"
export KO_DOCKER_REPO="localhost:${KIND_REGISTRY_PORT}"

BIN_DIR="${LAB_DIR}/bin"
CACHE_DIR="${LAB_DIR}/.cache"
SUBSTRATE_DIR="${CACHE_DIR}/substrate-${SUBSTRATE_VERSION}"

mkdir -p "${BIN_DIR}" "${CACHE_DIR}"

# 1. Install pinned kubectl-ate binary with SHA256 verification
KUBECTL_ATE_BIN="${BIN_DIR}/kubectl-ate"
if [[ ! -x "${KUBECTL_ATE_BIN}" ]] || ! "${KUBECTL_ATE_BIN}" --version 2>/dev/null | grep -q "${SUBSTRATE_VERSION}"; then
  printf 'Downloading kubectl-ate %s...\n' "${SUBSTRATE_VERSION}"
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf "${tmp_dir}"' EXIT
  base_url="https://github.com/agent-substrate/substrate/releases/download/${SUBSTRATE_VERSION}"
  curl -fsSL -o "${tmp_dir}/kubectl-ate-linux-amd64" "${base_url}/kubectl-ate-linux-amd64"
  curl -fsSL -o "${tmp_dir}/kubectl-ate-linux-amd64.sha256" "${base_url}/kubectl-ate-linux-amd64.sha256"
  (cd "${tmp_dir}" && sha256sum -c kubectl-ate-linux-amd64.sha256)
  install -m 0755 "${tmp_dir}/kubectl-ate-linux-amd64" "${KUBECTL_ATE_BIN}"
  mkdir -p "${HOME}/.local/bin"
  install -m 0755 "${tmp_dir}/kubectl-ate-linux-amd64" "${HOME}/.local/bin/kubectl-ate"
  rm -rf "${tmp_dir}"
  trap - EXIT
fi

# 2. Clone pinned Agent Substrate checkout for ate-setup & manifests
if [[ ! -d "${SUBSTRATE_DIR}/.git" ]]; then
  printf 'Cloning agent-substrate/substrate %s...\n' "${SUBSTRATE_VERSION}"
  git clone --depth 1 --branch "${SUBSTRATE_VERSION}" \
    https://github.com/agent-substrate/substrate.git "${SUBSTRATE_DIR}"
fi

# 3. Wait for core cluster pods before installing Substrate
printf 'Waiting for CoreDNS and local-path-provisioner...\n'
kubectl -n kube-system rollout status deployment/coredns --timeout=2m
kubectl -n local-path-storage rollout status deployment/local-path-provisioner --timeout=2m

# 4. Deploy Agent Substrate control plane using prebuilt GHCR images
printf 'Deploying Agent Substrate %s (prebuilt images from %s)...\n' \
  "${SUBSTRATE_VERSION}" "${SUBSTRATE_IMAGE_REPO}"
(
  cd "${SUBSTRATE_DIR}"
  go run ./cmd/ate-setup deploy ate-system \
    --config "${LAB_DIR}/substrate-install.yaml" \
    --kubeconfig "${KIND_KUBECONFIG_FILE}"
)

# 5. Deploy the Counter demo (built via ko into localhost:${KIND_REGISTRY_PORT})
printf 'Deploying Agent Substrate Counter demo...\n'
(
  cd "${SUBSTRATE_DIR}"
  go run ./cmd/ate-setup deploy demo counter \
    --kind \
    --context "${KUBECTL_CONTEXT}" \
    --kubeconfig "${KIND_KUBECONFIG_FILE}" \
    --rollout-timeout 5m
)

printf '\nAgent Substrate %s and counter demo deployed.\n' "${SUBSTRATE_VERSION}"
printf 'kubectl-ate version: %s\n' "$("${KUBECTL_ATE_BIN}" --version)"
