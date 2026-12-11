#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=../versions.env
source "${LAB_DIR}/versions.env"

export KUBECONFIG="${KIND_KUBECONFIG_FILE}"

GITEA_ORG="opencode-lab"
GITEA_LOCAL_PORT="${GITEA_SEED_PORT:-13099}"

ADMIN_TOKEN="$(kubectl -n "${LAB_NAMESPACE}" get secret gitea-admin-credentials -o jsonpath='{.data.token}' | base64 -d)"
BASIC_AUTH="$(printf 'lab-admin:%s' "${ADMIN_TOKEN}" | base64 -w0)"
unset ADMIN_TOKEN

# Run a self-contained python helper that spawns kubectl port-forward cleanly and pushes both repos
python3 - "${LAB_DIR}" "${KIND_KUBECONFIG_FILE}" "${LAB_NAMESPACE}" "${GITEA_ORG}" "${GITEA_LOCAL_PORT}" "${BASIC_AUTH}" <<'PY'
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time

lab_dir = pathlib.Path(sys.argv[1])
kubeconfig = sys.argv[2]
namespace = sys.argv[3]
org = sys.argv[4]
port = int(sys.argv[5])
basic_auth = sys.argv[6]

env = {"KUBECONFIG": kubeconfig, "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}

pf = subprocess.Popen(
    ["kubectl", "-n", namespace, "port-forward", "--address", "127.0.0.1", "svc/gitea", f"{port}:3000"],
    env=env,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.PIPE,
)
try:
    for _ in range(40):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.25)
    else:
        raise RuntimeError(f"port-forward to gitea:{port} did not become ready")

    for repo_name in ("orders-api", "bot-profiles"):
        src = lab_dir / "repos" / repo_name
        remote = f"http://127.0.0.1:{port}/{org}/{repo_name}.git"
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp) / repo_name
            shutil.copytree(src, work)
            def git(*args):
                subprocess.run(
                    ["git", "-c", f"http.extraHeader=Authorization: Basic {basic_auth}", *args],
                    cwd=work,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            # Clone existing remote if main already exists; else init fresh main
            check = subprocess.run(
                ["git", "-c", f"http.extraHeader=Authorization: Basic {basic_auth}", "ls-remote", "--heads", remote, "main"],
                check=True,
                capture_output=True,
                text=True,
            )
            if check.stdout.strip():
                clone_dir = pathlib.Path(tmp) / f"{repo_name}-clone"
                subprocess.run(
                    ["git", "-c", f"http.extraHeader=Authorization: Basic {basic_auth}", "clone", "-b", "main", remote, str(clone_dir)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                # Sync tracked files cleanly
                for p in list(clone_dir.iterdir()):
                    if p.name == ".git":
                        continue
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                for p in src.iterdir():
                    dst = clone_dir / p.name
                    if p.is_dir():
                        shutil.copytree(p, dst)
                    else:
                        shutil.copy2(p, dst)
                work = clone_dir
                git("config", "user.name", "lab-admin")
                git("config", "user.email", "lab-admin@opencode.lab")
                git("add", "-A")
                diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=work)
                if diff.returncode != 0:
                    git("commit", "-m", f"Sync {repo_name} baseline")
                    git("push", "origin", "main")
                sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True, text=True).stdout.strip()
                print(f"{org}/{repo_name} main={sha} (synced)")
            else:
                git("init", "-b", "main")
                git("config", "user.name", "lab-admin")
                git("config", "user.email", "lab-admin@opencode.lab")
                git("add", "-A")
                git("commit", "-m", f"Initial {repo_name} baseline")
                git("remote", "add", "origin", remote)
                git("push", "-u", "origin", "main")
                sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True, text=True).stdout.strip()
                print(f"{org}/{repo_name} main={sha} (initialized)")
finally:
    pf.terminate()
    try:
        pf.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pf.kill()
PY
