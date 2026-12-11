"""Substrate + OpenCode actor driver for Phase 2 assignment execution."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import pathlib
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Iterator

from lab_control.assignments import Assignment, BotIdentity

LAB_DIR = pathlib.Path(__file__).resolve().parent.parent
ATESPACE = "opencode-lab"
TEMPLATE_NAME = "opencode-coder"
SERVER_PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD", "lab-local")


def _auth_header() -> str:
    tok = base64.b64encode(f"opencode:{SERVER_PASSWORD}".encode("utf-8")).decode("ascii")
    return f"Basic {tok}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_ate(kubeconfig: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    env["PATH"] = f"{LAB_DIR / 'bin'}:{env.get('PATH', '')}"
    return subprocess.run(
        ["kubectl", "ate", *args],
        env=env,
        check=check,
        capture_output=True,
        text=True,
    )


def ensure_actor_and_egress(kubeconfig: str, assignment: Assignment) -> None:
    _run_ate(
        kubeconfig,
        "create",
        "actor",
        assignment.actor_name,
        "-a",
        ATESPACE,
        "--template",
        TEMPLATE_NAME,
        check=False,
    )
    egress_file = (
        LAB_DIR / "opencode-actor" / "egress-policy-advisor.yaml"
        if assignment.profile == "advisor"
        else LAB_DIR / "opencode-actor" / "egress-policy.yaml"
    )
    _run_ate(kubeconfig, "delete", "egress-policy", assignment.actor_name, "-a", ATESPACE, check=False)
    _run_ate(
        kubeconfig,
        "create",
        "egress-policy",
        assignment.actor_name,
        "-a",
        ATESPACE,
        "-f",
        str(egress_file),
        check=True,
    )


def suspend_actor(kubeconfig: str, actor_name: str) -> None:
    _run_ate(kubeconfig, "suspend", "actor", actor_name, "-a", ATESPACE, "--mode=sync", check=True)


@contextlib.contextmanager
def proxy_actor(kubeconfig: str, actor_name: str) -> Iterator[tuple[int, int]]:
    """Open local tunnels to an actor's opencode (:4096) and supervisor (:4097) ports."""
    p_opencode = _free_port()
    p_control = _free_port()
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    env["PATH"] = f"{LAB_DIR / 'bin'}:{env.get('PATH', '')}"

    proc = subprocess.Popen(
        [
            "kubectl",
            "ate",
            "proxy",
            "actor",
            actor_name,
            f"{p_opencode}:4096",
            f"{p_control}:4097",
            "-a",
            ATESPACE,
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for port in (p_opencode, p_control):
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                raise RuntimeError(f"proxy port {port} for actor {actor_name} did not open")
        yield p_opencode, p_control
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def http_json(method: str, url: str, body: dict | None = None, timeout: float = 120.0) -> dict:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method)
    req.add_header("Authorization", _auth_header())
    if raw is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {err_body}") from exc


def bootstrap_actor(control_port: int, assignment: Assignment, bot: BotIdentity) -> dict:
    return http_json(
        "POST",
        f"http://127.0.0.1:{control_port}/bootstrap",
        {
            "task_id": assignment.task_id,
            "bot_id": bot.id,
            "git_name": bot.git_name,
            "git_email": bot.git_email,
            "profile": bot.profile,
            "profile_commit": assignment.profile_commit,
            "target_repo": assignment.target_repo,
            "base_commit": assignment.base_commit,
            "branch": assignment.branch,
        },
        timeout=120.0,
    )


def create_session(opencode_port: int, title: str) -> str:
    res = http_json("POST", f"http://127.0.0.1:{opencode_port}/api/session", {"title": title})
    return str(res["data"]["id"])


def send_prompt_and_wait(
    opencode_port: int,
    session_id: str,
    text: str,
    timeout_s: float = 180.0,
) -> tuple[str, list[dict]]:
    # Count existing idle markers so follow-ups wait for the NEW turn to settle.
    before = http_json("GET", f"http://127.0.0.1:{opencode_port}/api/session/{session_id}/message")
    before_idle_ids = {m["id"] for m in before.get("data", []) if m.get("type") == "idle"}

    http_json(
        "POST",
        f"http://127.0.0.1:{opencode_port}/api/session/{session_id}/prompt",
        {"text": text},
    )

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        msgs = http_json("GET", f"http://127.0.0.1:{opencode_port}/api/session/{session_id}/message")
        items = msgs.get("data", [])
        new_idles = [m for m in items if m.get("type") == "idle" and m["id"] not in before_idle_ids]
        if new_idles:
            # Messages are returned newest-first; grab the latest assistant text
            for m in items:
                if m.get("type") == "assistant":
                    parts = m.get("content") or []
                    reply = "\n".join(
                        p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if reply:
                        return reply, items
            return "(turn settled with no text content)", items
        time.sleep(1.5)

    raise TimeoutError(f"session {session_id} did not settle within {timeout_s}s")
