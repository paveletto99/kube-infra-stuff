#!/usr/bin/env bash
set -Eeuo pipefail

case "${*}" in
  ""|--credentials-only) ;;
  *) printf 'Usage: %s [--credentials-only]\n' "$0" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"

GITEA_ORG="opencode-lab"
GITEA_INTERNAL_URL="http://gitea.${LAB_NAMESPACE}.svc.cluster.local:3000"

ensure_user() {
  local username="$1"
  local email="$2"
  local user_type="$3"
  local is_admin="$4"
  local secret_name="$5"
  local scopes="$6"

  local existing_token=""
  existing_token="$(kubectl -n "${LAB_NAMESPACE}" get secret "${secret_name}" -o jsonpath='{.data.token}' 2>/dev/null | base64 -d 2>/dev/null || true)"

  local user_exists=0
  if kubectl -n "${LAB_NAMESPACE}" exec deploy/gitea -- gitea admin user list 2>/dev/null | awk '{print $2}' | grep -Fxq "${username}"; then
    user_exists=1
  fi

  local password=""
  if [[ "${user_exists}" -eq 0 ]]; then
    local create_flags=(
      --username "${username}"
      --email "${email}"
      --user-type "${user_type}"
    )
    if [[ "${user_type}" != "Bot" ]]; then
      password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
      create_flags+=(--password "${password}" --must-change-password=false)
    fi
    if [[ "${is_admin}" == "true" ]]; then
      create_flags+=(--admin)
    fi
    printf 'Creating Gitea user %s (%s)...\n' "${username}" "${user_type}"
    kubectl -n "${LAB_NAMESPACE}" exec deploy/gitea -- gitea admin user create "${create_flags[@]}" >/dev/null
  else
    password="$(kubectl -n "${LAB_NAMESPACE}" get secret "${secret_name}" -o jsonpath='{.data.password}' 2>/dev/null | base64 -d 2>/dev/null || true)"
  fi

  local token="${existing_token}"
  if [[ -z "${token}" ]]; then
    local token_name="lab-${username}-$(date +%s)"
    printf 'Generating scoped Gitea token for %s (%s)...\n' "${username}" "${scopes}"
    token="$(kubectl -n "${LAB_NAMESPACE}" exec deploy/gitea -- gitea admin user generate-access-token \
      --username "${username}" \
      --token-name "${token_name}" \
      --scopes "${scopes}" \
      --raw | tr -d '\r\n')"
  fi

  local basic_auth=""
  basic_auth="$(printf '%s:%s' "${username}" "${token}" | base64 -w0)"

  kubectl -n "${LAB_NAMESPACE}" create secret generic "${secret_name}" \
    --from-literal="username=${username}" \
    --from-literal="password=${password}" \
    --from-literal="token=${token}" \
    --from-literal="basic-auth=${basic_auth}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}

ensure_user "lab-admin" "lab-admin@opencode.lab" "User" "true" "gitea-admin-credentials" "all"
ensure_user "coder-bot" "coder-bot@opencode.lab" "Bot" "false" "gitea-coder-credentials" "write:repository,write:issue,read:organization"
ensure_user "reviewer-bot" "reviewer-bot@opencode.lab" "Bot" "false" "gitea-reviewer-credentials" "read:repository,write:issue,read:organization"

# A fresh orchestrator cannot start until the Gitea credential Secrets exist.
if [[ "${1:-}" == --credentials-only ]]; then
  exit 0
fi

ADMIN_TOKEN="$(kubectl -n "${LAB_NAMESPACE}" get secret gitea-admin-credentials -o jsonpath='{.data.token}' | base64 -d)"

# Provision organization, repositories, and bot collaborator permissions via Gitea REST API from inside the cluster
kubectl -n "${LAB_NAMESPACE}" exec -i deploy/orchestrator -- env \
  GITEA_URL="${GITEA_INTERNAL_URL}" \
  GITEA_ORG="${GITEA_ORG}" \
  ADMIN_TOKEN="${ADMIN_TOKEN}" \
  python3 - <<'PY'
import json
import os
import urllib.error
import urllib.request

BASE = os.environ["GITEA_URL"]
ORG = os.environ["GITEA_ORG"]
TOKEN = os.environ["ADMIN_TOKEN"]

def req(method, path, body=None, ok_codes=(200, 201, 204)):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(f"{BASE}{path}", data=data, method=method)
    r.add_header("Authorization", f"token {TOKEN}")
    if data is not None:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        if e.code in ok_codes:
            return e.code, raw
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {raw}")

# 1. Ensure org exists
code, _ = req("GET", f"/api/v1/orgs/{ORG}", ok_codes=(200, 404))
if code == 404:
    print(f"Creating org {ORG}...")
    req("POST", "/api/v1/orgs", {"username": ORG, "full_name": "OpenCode Team Lab", "visibility": "public"})
else:
    print(f"Org {ORG} already exists.")

# 2. Ensure repos exist
for repo_name, desc in [
    ("orders-api", "Local application repo with ten independently testable tasks for the OpenCode team lab"),
    ("bot-profiles", "Versioned coder, reviewer, and advisor profiles (AGENTS.md, skills, tool permissions)"),
]:
    code, _ = req("GET", f"/api/v1/repos/{ORG}/{repo_name}", ok_codes=(200, 404))
    if code == 404:
        print(f"Creating repo {ORG}/{repo_name}...")
        req("POST", f"/api/v1/orgs/{ORG}/repos", {
            "name": repo_name,
            "description": desc,
            "private": False,
            "auto_init": False,
            "default_branch": "main",
        })
    else:
        print(f"Repo {ORG}/{repo_name} already exists.")

# 3. Grant scoped collaborator permissions
grants = [
    ("orders-api", "coder-bot", "write"),
    ("orders-api", "reviewer-bot", "write"),
    ("bot-profiles", "coder-bot", "read"),
    ("bot-profiles", "reviewer-bot", "read"),
]
for repo_name, user, perm in grants:
    req("PUT", f"/api/v1/repos/{ORG}/{repo_name}/collaborators/{user}", {"permission": perm}, ok_codes=(200, 201, 204))
    print(f"Granted {user} ({perm}) on {ORG}/{repo_name}")
PY

unset ADMIN_TOKEN
printf 'Gitea bootstrap complete (org=%s, repos=orders-api, bot-profiles).\n' "${GITEA_ORG}"
