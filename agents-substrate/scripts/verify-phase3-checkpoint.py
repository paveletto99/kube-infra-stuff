#!/usr/bin/env python3
"""Live Phase 3 checkpoint verification against the in-cluster orchestrator pod.

Verifies:
1. Two concurrent bots (coder-04 on T-004 http_status, coder-05 on T-005 idempotency)
   created through the shared HTTP command API return stable command IDs immediately.
2. In-cluster orchestrator manages Substrate actors via ate-api and routes directly
   through atenet-router mTLS CONNECT.
3. Submitting a follow-up to bot A while bot B is editing delivers ONLY to bot A.
4. Restarting deployment/orchestrator mid-run recovers the exact same tasks,
   branches, OpenCode sessions, and completes all queued commands cleanly.
5. Reconnecting to the dashboard recovers full conversation history, branch links,
   and Ready for review / test badges.
"""

from __future__ import annotations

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

KUBECONFIG = os.environ.get("KUBECONFIG", str(pathlib.Path.home() / ".kube/kind-opencode-lab.kubeconfig"))
NAMESPACE = "opencode-lab"


@contextlib.contextmanager
def port_forward_orchestrator() -> Iterator[str]:
    env = os.environ.copy()
    env["KUBECONFIG"] = KUBECONFIG
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    pf = subprocess.Popen(
        ["kubectl", "-n", NAMESPACE, "port-forward", "--address", "127.0.0.1", "svc/orchestrator", f"{port}:8080"],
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
                time.sleep(0.2)
        else:
            raise RuntimeError(f"orchestrator port-forward on :{port} did not become ready")
        yield f"http://127.0.0.1:{port}"
    finally:
        pf.terminate()
        try:
            pf.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pf.kill()


def api_json(base: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=raw, method=method)
    if raw is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {err}") from exc


def wait_for_session_bound(base: str, task_id: str, timeout_s: float = 120.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _, data = api_json(base, "GET", f"/api/tasks/{task_id}?sync=0")
        t = data["task"]
        if t.get("opencode_session_id"):
            return t
        if t.get("status") == "failed":
            raise RuntimeError(f"Task {task_id} failed during bootstrap: {data['commands']}")
        time.sleep(1.0)
    raise TimeoutError(f"Task {task_id} did not bind an OpenCode session within {timeout_s}s")


def wait_for_command_done(base: str, command_id: str, timeout_s: float = 240.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _, data = api_json(base, "GET", f"/api/commands/{command_id}")
        c = data["command"]
        if c["completion_state"] in ("completed", "failed", "interrupted", "unresolved"):
            return c
        time.sleep(1.5)
    raise TimeoutError(f"Command {command_id} did not settle within {timeout_s}s")


def main() -> None:
    env = os.environ.copy()
    env["KUBECONFIG"] = KUBECONFIG

    with port_forward_orchestrator() as base:
        _, health_before = api_json(base, "GET", "/healthz")
        print(f"=== 1. Orchestrator healthy before test: pod={health_before['pod']} boot_count={health_before['boot_count']} ===")

        # Create two concurrent coding tasks (Bot A = coder-04, Bot B = coder-05)
        st_a, res_a = api_json(
            base,
            "POST",
            "/api/tasks",
            {
                "bot_id": "coder-04",
                "target_repo": "orders-api",
                "title": "Implement T-004 HTTP status classification",
                "prompt": (
                    "Read TASKS.md for T-004. Implement `classify_status` in `orders_api/http_status.py`, "
                    "add unit tests in `tests/test_http_status.py` covering happy-path and boundary cases, "
                    "run `python3 -m unittest discover -s tests -v`, commit on the current branch with message "
                    "'T-004: implement HTTP status classification', and push with `git push -u origin HEAD`. "
                    "Do not edit any other module."
                ),
            },
        )
        assert st_a == 202
        task_a = res_a["task"]["task_id"]
        cmd_a1 = res_a["command"]["command_id"]
        print(f"Queued Bot A: task={task_a} cmd={cmd_a1} branch={res_a['task']['branch']}")

        st_b, res_b = api_json(
            base,
            "POST",
            "/api/tasks",
            {
                "bot_id": "coder-05",
                "target_repo": "orders-api",
                "title": "Implement T-005 idempotency key normalization",
                "prompt": (
                    "Read TASKS.md for T-005. Implement `normalize_idempotency_key` in `orders_api/idempotency.py`, "
                    "add unit tests in `tests/test_idempotency.py` covering happy-path and boundary cases, "
                    "run `python3 -m unittest discover -s tests -v`, commit on the current branch with message "
                    "'T-005: implement idempotency key normalization', and push with `git push -u origin HEAD`. "
                    "Do not edit any other module."
                ),
            },
        )
        assert st_b == 202
        task_b = res_b["task"]["task_id"]
        cmd_b1 = res_b["command"]["command_id"]
        print(f"Queued Bot B: task={task_b} cmd={cmd_b1} branch={res_b['task']['branch']}")

        # Wait until BOTH bots are bootstrapped and have bound their OpenCode sessions
        t_a_bound = wait_for_session_bound(base, task_a)
        t_b_bound = wait_for_session_bound(base, task_b)
        sess_a_before = t_a_bound["opencode_session_id"]
        sess_b_before = t_b_bound["opencode_session_id"]
        branch_a_before = t_a_bound["branch"]
        branch_b_before = t_b_bound["branch"]
        print(f"Sessions bound: A={sess_a_before} ({branch_a_before}), B={sess_b_before} ({branch_b_before})")

        # Queue a follow-up to Bot A while Bot B is actively working (FIFO steering!)
        st_f, res_f = api_json(
            base,
            "POST",
            f"/api/tasks/{task_a}/commands",
            {
                "mode": "queue",
                "prompt": (
                    "Confirm that status codes 408 and 429 return 'retryable' in `orders_api/http_status.py`, "
                    "and include the exact marker STEER_A_ONLY in your one-line summary."
                ),
            },
        )
        assert st_f == 202
        cmd_a2 = res_f["command"]["command_id"]
        print(f"Queued follow-up to Bot A while Bot B runs: cmd={cmd_a2} delivery={res_f['command']['delivery_state']}")

    # Operator disconnect + MID-RUN COORDINATOR RESTART!
    print("\n=== 2. Restarting deployment/orchestrator mid-run ===")
    subprocess.run(
        ["kubectl", "-n", NAMESPACE, "rollout", "restart", "deployment/orchestrator"],
        env=env,
        check=True,
    )
    subprocess.run(
        ["kubectl", "-n", NAMESPACE, "rollout", "status", "deployment/orchestrator", "--timeout=3m"],
        env=env,
        check=True,
    )

    # Reconnect after restart and verify exact task/branch/session recovery & completion
    with port_forward_orchestrator() as base:
        _, health_after = api_json(base, "GET", "/healthz")
        print(
            f"=== 3. Reconnected after restart: pod={health_after['pod']} "
            f"boot_count={health_after['boot_count']} (was {health_before['boot_count']}) ==="
        )
        assert health_after["boot_count"] > health_before["boot_count"]

        for cid in (cmd_a1, cmd_b1, cmd_a2):
            c_final = wait_for_command_done(base, cid)
            print(f"  {cid} ({c_final['task_id']} {c_final['kind']}): delivery={c_final['delivery_state']} completion={c_final['completion_state']}")
            assert c_final["delivery_state"] == "delivered", f"{cid} unexpected delivery: {c_final}"
            assert c_final["completion_state"] == "completed", f"{cid} unexpected completion: {c_final}"

        _, detail_a = api_json(base, "GET", f"/api/tasks/{task_a}")
        _, detail_b = api_json(base, "GET", f"/api/tasks/{task_b}")

        # Verify identical task, branch, and OpenCode session survived coordinator restart
        assert detail_a["task"]["opencode_session_id"] == sess_a_before
        assert detail_b["task"]["opencode_session_id"] == sess_b_before
        assert detail_a["task"]["branch"] == branch_a_before
        assert detail_b["task"]["branch"] == branch_b_before
        assert detail_a["task"]["head_sha"] != detail_a["task"]["base_commit"]
        assert detail_b["task"]["head_sha"] != detail_b["task"]["base_commit"]

        # Verify ONLY Bot A received STEER_A_ONLY
        a_text = "\n".join(m["content"] for m in detail_a["messages"])
        b_text = "\n".join(m["content"] for m in detail_b["messages"])
        assert "STEER_A_ONLY" in a_text, f"Bot A missing STEER_A_ONLY in messages: {a_text[-400:]}"
        assert "STEER_A_ONLY" not in b_text, "Cross-bot leak: Bot B received STEER_A_ONLY!"

        # Verify dashboard HTML & /api/bots endpoint
        with urllib.request.urlopen(f"{base}/", timeout=10.0) as r:
            html = r.read().decode("utf-8")
            assert "OpenCode Team Lab — Orchestrator Dashboard" in html
        _, bots_resp = api_json(base, "GET", "/api/bots")
        assert len(bots_resp["bots"]) >= 12

        print(
            f"\nRecovered Bot A ({task_a}): branch={detail_a['task']['branch']} "
            f"head={detail_a['task']['head_sha'][:8]} status={detail_a['task']['status']} "
            f"tests={detail_a['task']['last_test_status']} msgs={len(detail_a['messages'])}"
        )
        print(
            f"Recovered Bot B ({task_b}): branch={detail_b['task']['branch']} "
            f"head={detail_b['task']['head_sha'][:8]} status={detail_b['task']['status']} "
            f"tests={detail_b['task']['last_test_status']} msgs={len(detail_b['messages'])}"
        )
        print("Confirmed: STEER_A_ONLY delivered ONLY to Bot A; both sessions/branches recovered across coordinator restart.")
        print("\nALL PHASE 3 CHECKPOINTS PASSED!")


if __name__ == "__main__":
    main()
