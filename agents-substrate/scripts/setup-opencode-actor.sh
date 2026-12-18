#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"
export PATH="${LAB_DIR}/bin:${PATH}"

OPENCODE_CONFIG_SRC="${OPENCODE_CONFIG_SRC:-${LAB_DIR}/opencode.jsonc}"
[[ -f "${OPENCODE_CONFIG_SRC}" ]] || {
  printf 'error: %s not found; place local OpenCode config there (gitignored)\n' "${OPENCODE_CONFIG_SRC}" >&2
  exit 1
}

# 1. Extract model-router apiKey from local gitignored opencode.jsonc directly into a K8s Secret
printf 'Syncing model-router API key into Secret %s/model-router-credentials...\n' "${LAB_NAMESPACE}"
api_key="$(python3 - "${OPENCODE_CONFIG_SRC}" <<'PY'
import json, pathlib, re, sys
raw = pathlib.Path(sys.argv[1]).read_text()
out, i, in_str, esc, n = [], 0, False, False, len(raw)
while i < n:
    ch = raw[i]
    if in_str:
        out.append(ch)
        if esc: esc = False
        elif ch == '\\': esc = True
        elif ch == '"': in_str = False
        i += 1
    else:
        if ch == '"': in_str = True; out.append(ch); i += 1
        elif ch == '/' and i + 1 < n and raw[i+1] == '/':
            while i < n and raw[i] != '\n': i += 1
        elif ch == '/' and i + 1 < n and raw[i+1] == '*':
            i += 2
            while i + 1 < n and not (raw[i] == '*' and raw[i+1] == '/'): i += 1
            i += 2
        else: out.append(ch); i += 1
cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
cfg = json.loads(cleaned)
key = cfg["providers"]["model-router"]["settings"]["apiKey"]
if not key:
    raise SystemExit("model-router apiKey is empty")
sys.stdout.write(key)
PY
)"

kubectl -n "${LAB_NAMESPACE}" create secret generic model-router-credentials \
  --from-literal="api-key=${api_key}" \
  --dry-run=client -o yaml | kubectl apply -f -
unset api_key

# 2. Grant atespace opencode-lab read access to Secrets in namespace opencode-lab
printf 'Configuring k8s-credential-provider namespace policy for atespace %s...\n' "${LAB_NAMESPACE}"
kubectl -n ate-system apply -f - <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: k8s-credential-provider-namespace-policy
  namespace: ate-system
data:
  namespace-policy.yaml: |
    policies:
    - atespace: ${LAB_NAMESPACE}
      allowedNamespaces:
      - ${LAB_NAMESPACE}
EOF
kubectl -n ate-system rollout restart deployment/k8s-credential-provider
kubectl -n ate-system rollout status deployment/k8s-credential-provider --timeout=2m

# 3. Build and push the OpenCode actor image into the local kind registry and resolve digest
IMAGE_TAG="localhost:${KIND_REGISTRY_PORT}/opencode-actor:${OPENCODE_VERSION}"
printf 'Building and pushing %s...\n' "${IMAGE_TAG}"
docker build -t "${IMAGE_TAG}" "${LAB_DIR}/opencode-actor"
docker push "${IMAGE_TAG}"
IMAGE_DIGEST="$(docker inspect --format '{{index .RepoDigests 0}}' "${IMAGE_TAG}")"
printf 'Pinned actor image: %s\n' "${IMAGE_DIGEST}"

# 4. Deploy WorkerPool for OpenCode actors
printf 'Deploying WorkerPool opencode-coders in %s...\n' "${LAB_NAMESPACE}"
worker_replicas="$(kubectl apply -f "${LAB_DIR}/manifests/40-opencode-workerpool.yaml" -o jsonpath='{.spec.replicas}')"
if ! kubectl -n "${LAB_NAMESPACE}" wait --for="jsonpath={.status.readyReplicas}=${worker_replicas}" workerpool/opencode-coders --timeout=3m; then
  kubectl -n "${LAB_NAMESPACE}" get pods -l ate.dev/worker-pool=opencode-coders
  exit 1
fi

# 5. Create atespace and immutable ActorTemplate opencode-coder
printf 'Creating Substrate atespace %s and actor-template opencode-coder...\n' "${LAB_NAMESPACE}"
kubectl ate create atespace "${LAB_NAMESPACE}" 2>/dev/null || true

if ! kubectl ate get actor-template opencode-coder -a "${LAB_NAMESPACE}" >/dev/null 2>&1; then
  sed "s|\${OPENCODE_ACTOR_IMAGE}|${IMAGE_DIGEST}|g" \
    "${LAB_DIR}/opencode-actor/actor-template.yaml.tmpl" \
    | kubectl ate create actor-template -f -
else
  printf 'ActorTemplate opencode-coder already exists in %s; keeping existing template.\n' "${LAB_NAMESPACE}"
fi

printf 'Waiting for opencode-coder golden snapshot to become ready...\n'
for i in $(seq 1 60); do
  tpl_out="$(kubectl ate get actor-template opencode-coder -a "${LAB_NAMESPACE}" -o yaml 2>/dev/null || true)"
  if grep -q 'goldenTag:' <<< "${tpl_out}"; then
    printf 'Golden snapshot ready.\n'
    break
  fi
  if grep -q 'errorMessage:' <<< "${tpl_out}"; then
    printf 'Golden snapshot failed:\n%s\n' "${tpl_out}" >&2
    exit 1
  fi
  sleep 2
done
kubectl ate get actor-template opencode-coder -a "${LAB_NAMESPACE}"

# 6. Create smoke-test actor and attach EgressPolicy
printf 'Creating actor opencode-smoke and applying egress policy...\n'
kubectl ate create actor opencode-smoke -a "${LAB_NAMESPACE}" --template opencode-coder 2>/dev/null || true
kubectl ate delete egress-policy opencode-smoke -a "${LAB_NAMESPACE}" 2>/dev/null || true
kubectl ate create egress-policy opencode-smoke -a "${LAB_NAMESPACE}" \
  -f "${LAB_DIR}/opencode-actor/egress-policy.yaml"
kubectl ate get egress-policy opencode-smoke -a "${LAB_NAMESPACE}" -o yaml
