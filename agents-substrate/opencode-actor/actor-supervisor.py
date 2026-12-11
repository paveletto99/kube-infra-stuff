#!/usr/bin/env python3
"""Lightweight supervisor inside the OpenCode Substrate actor.

Manages the `opencode serve` process on :4096 and exposes an authenticated
control API on :4097 so the orchestrator can deterministically load a pinned
bot-profiles commit and optional target repo/branch before sending prompts.
"""

import base64
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

OPENCODE_PORT = int(os.environ.get("OPENCODE_PORT", "4096"))
CONTROL_PORT = int(os.environ.get("ACTOR_CONTROL_PORT", "4097"))
SERVER_PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD", "lab-local")
GITEA_BASE_URL = os.environ.get("GITEA_BASE_URL", "http://gitea.opencode-lab.svc.cluster.local:3000")
GITEA_ORG = os.environ.get("GITEA_ORG", "opencode-lab")

WORKSPACE = pathlib.Path("/workspace")
REPO_DIR = WORKSPACE / "repo"
PROFILE_DIR = WORKSPACE / "profile"
HOME_DIR = WORKSPACE / "home"
ACTIVE_CONFIG = HOME_DIR / ".config" / "opencode" / "opencode.jsonc"
DEFAULT_CONFIG = pathlib.Path("/etc/opencode/opencode.jsonc")
STATE_FILE = WORKSPACE / "bootstrap-state.json"

LOCK = threading.Lock()
OPENCODE_PROC: subprocess.Popen | None = None
OPENCODE_READY = False


def prepare_ca_env() -> dict[str, str]:
    env = os.environ.copy()
    sys_ca = pathlib.Path("/etc/ssl/certs/ca-certificates.crt")
    ate_ca = pathlib.Path("/run/ate/egress-trust-bundle/trust-bundle.pem")
    merged_ca = pathlib.Path("/tmp/ca-bundle.pem")
    if ate_ca.is_file():
        merged_ca.write_text(sys_ca.read_text() + "\n" + ate_ca.read_text())
        env["SSL_CERT_FILE"] = str(merged_ca)
        env["CURL_CA_BUNDLE"] = str(merged_ca)
        env["GIT_SSL_CAINFO"] = str(merged_ca)
        env["NODE_EXTRA_CA_CERTS"] = str(ate_ca)
    return env


def ensure_dirs() -> None:
    for d in (
        HOME_DIR / ".config" / "opencode",
        REPO_DIR,
        PROFILE_DIR,
        WORKSPACE / "xdg-data",
        WORKSPACE / "xdg-state",
        WORKSPACE / "xdg-cache",
    ):
        d.mkdir(parents=True, exist_ok=True)


def wait_opencode_ready(max_attempts: int = 150, interval_s: float = 0.2) -> None:
    for _ in range(max_attempts):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{OPENCODE_PORT}/", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(interval_s)
    raise RuntimeError(f"opencode serve did not become ready on :{OPENCODE_PORT}")


def start_opencode(config_path: pathlib.Path, cwd: pathlib.Path) -> None:
    global OPENCODE_PROC, OPENCODE_READY
    OPENCODE_READY = False
    if OPENCODE_PROC is not None and OPENCODE_PROC.poll() is None:
        OPENCODE_PROC.terminate()
        try:
            OPENCODE_PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            OPENCODE_PROC.kill()
            OPENCODE_PROC.wait(timeout=3)

    env = prepare_ca_env()
    env["OPENCODE_CONFIG"] = str(config_path)
    env["OPENCODE_SERVER_PASSWORD"] = SERVER_PASSWORD
    env["HOME"] = str(HOME_DIR)
    env["XDG_DATA_HOME"] = str(WORKSPACE / "xdg-data")
    env["XDG_STATE_HOME"] = str(WORKSPACE / "xdg-state")
    env["XDG_CACHE_HOME"] = str(WORKSPACE / "xdg-cache")

    OPENCODE_PROC = subprocess.Popen(
        ["opencode", "serve", "--hostname", "0.0.0.0", "--port", str(OPENCODE_PORT)],
        cwd=str(cwd),
        env=env,
    )
    wait_opencode_ready()
    OPENCODE_READY = True


def run_git(args: list[str], cwd: pathlib.Path, env: dict[str, str], with_auth: bool = False) -> str:
    cmd = ["git"]
    if with_auth:
        cmd += ["-c", f"http.{GITEA_BASE_URL}/.extraHeader=Authorization: Basic substrate-egress-injected"]
    cmd += args
    res = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip()


def bootstrap_workspace(payload: dict) -> dict:
    bot_id = str(payload["bot_id"])
    profile = str(payload["profile"])
    profile_commit = str(payload["profile_commit"])
    git_name = str(payload.get("git_name") or bot_id)
    git_email = str(payload.get("git_email") or f"{bot_id}@opencode.lab")
    target_repo = payload.get("target_repo")
    base_commit = payload.get("base_commit")
    branch = payload.get("branch")
    task_id = str(payload.get("task_id") or "")

    env = prepare_ca_env()
    ensure_dirs()

    # 1. Clone pinned bot-profiles commit and materialize profile files into /workspace/profile
    profiles_checkout = WORKSPACE / "bot-profiles-src"
    if profiles_checkout.exists():
        shutil.rmtree(profiles_checkout)
    profiles_url = f"{GITEA_BASE_URL}/{GITEA_ORG}/bot-profiles.git"
    run_git(["clone", profiles_url, str(profiles_checkout)], WORKSPACE, env, with_auth=False)
    run_git(["checkout", profile_commit], profiles_checkout, env, with_auth=False)
    resolved_profile_sha = run_git(["rev-parse", "HEAD"], profiles_checkout, env)

    src_profile = profiles_checkout / "profiles" / profile
    if not src_profile.is_dir():
        raise RuntimeError(f"profile '{profile}' not found in bot-profiles@{resolved_profile_sha}")

    if PROFILE_DIR.exists():
        shutil.rmtree(PROFILE_DIR)
    shutil.copytree(src_profile, PROFILE_DIR)

    profile_cfg = PROFILE_DIR / "opencode.profile.jsonc"
    if not profile_cfg.is_file():
        raise RuntimeError(f"missing {profile_cfg}")
    ACTIVE_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(profile_cfg, ACTIVE_CONFIG)

    # 2. Prepare /workspace/repo (either target repo checkout on dedicated branch, or empty workspace)
    if REPO_DIR.exists():
        shutil.rmtree(REPO_DIR)
    REPO_DIR.mkdir(parents=True, exist_ok=True)

    resolved_base_sha = None
    if target_repo:
        repo_url = f"{GITEA_BASE_URL}/{GITEA_ORG}/{target_repo}.git"
        run_git(["clone", repo_url, str(REPO_DIR)], WORKSPACE, env, with_auth=True)
        if base_commit:
            run_git(["checkout", str(base_commit)], REPO_DIR, env)
        resolved_base_sha = run_git(["rev-parse", "HEAD"], REPO_DIR, env)
        if branch:
            run_git(["checkout", "-B", str(branch)], REPO_DIR, env)
        run_git(["config", "user.name", git_name], REPO_DIR, env)
        run_git(["config", "user.email", git_email], REPO_DIR, env)
        run_git(
            ["config", f"http.{GITEA_BASE_URL}/.extraHeader", "Authorization: Basic substrate-egress-injected"],
            REPO_DIR,
            env,
        )

    # 3. Restart opencode serve with the materialized profile config
    start_opencode(ACTIVE_CONFIG, REPO_DIR)

    state = {
        "status": "ready",
        "task_id": task_id,
        "bot_id": bot_id,
        "profile": profile,
        "profile_commit": resolved_profile_sha,
        "target_repo": target_repo,
        "base_commit": resolved_base_sha,
        "branch": branch,
        "workspace": str(REPO_DIR),
        "config_path": str(ACTIVE_CONFIG),
    }
    STATE_FILE.write_text(json.dumps(state, indent=2))
    return state


def check_auth(header_val: str | None) -> bool:
    if not header_val or not header_val.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header_val[6:]).decode("utf-8")
        _, pw = decoded.split(":", 1)
        return pw == SERVER_PASSWORD
    except Exception:
        return False


class ControlHandler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            running = OPENCODE_PROC is not None and OPENCODE_PROC.poll() is None
            if OPENCODE_READY and running:
                self._send(200, {"status": "ok", "opencode_running": True})
            else:
                self._send(503, {"status": "starting", "opencode_running": running})
            return
        if not check_auth(self.headers.get("Authorization")):
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/bootstrap/status":
            if STATE_FILE.is_file():
                self._send(200, json.loads(STATE_FILE.read_text()))
            else:
                self._send(200, {"status": "uninitialized"})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not check_auth(self.headers.get("Authorization")):
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/bootstrap":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            try:
                payload = json.loads(raw)
                with LOCK:
                    state = bootstrap_workspace(payload)
                self._send(200, state)
            except Exception as exc:
                self._send(500, {"error": str(exc)})
            return
        self._send(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[actor-supervisor] {self.address_string()} - {fmt % args}", flush=True)


def handle_sigterm(_signum, _frame) -> None:
    if OPENCODE_PROC is not None and OPENCODE_PROC.poll() is None:
        OPENCODE_PROC.terminate()
    sys.exit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)
    ensure_dirs()
    # Bind :4097 before starting opencode so wakeupProbe on :4097/healthz
    # returns 200 only once BOTH control API (:4097) and opencode (:4096) are ready.
    server = HTTPServer(("0.0.0.0", CONTROL_PORT), ControlHandler)
    initial_cfg = ACTIVE_CONFIG if ACTIVE_CONFIG.is_file() else DEFAULT_CONFIG
    threading.Thread(target=start_opencode, args=(initial_cfg, REPO_DIR), daemon=True).start()
    print(f"[actor-supervisor] control API listening on :{CONTROL_PORT}, starting opencode on :{OPENCODE_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
