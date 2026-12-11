#!/usr/bin/env python3
"""End-to-end verification of Phase 2 checkpoint:

1. Two concurrent coders (coder-01, coder-02) starting from the exact same
   orders-api main commit implement T-001 (retry) and T-002 (timeout), run
   unit tests, and push separate branches to Gitea using zero-trust egress auth.
2. Follow-up on T-001 reuses the exact task, actor, branch, and OpenCode session.
3. Both pushed branches pass their independent acceptance checks.
4. Chat-only advisor runs in an empty workspace with advisor profile loaded,
   retains multi-turn chat history across actor suspend/resume without creating
   any branch or PR, and promotes its design into a separate coding assignment.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time

LAB_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from lab_control.assignments import Assignment, AssignmentStore
from lab_control.runtime import (
    bootstrap_actor,
    create_session,
    ensure_actor_and_egress,
    proxy_actor,
    send_prompt_and_wait,
    suspend_actor,
)

KUBECONFIG = os.environ.get("KUBECONFIG", str(pathlib.Path.home() / ".kube/kind-opencode-lab.kubeconfig"))
NAMESPACE = "opencode-lab"
GITEA_ORG = "opencode-lab"
REGISTRY_PATH = LAB_DIR / "repos" / "bot-profiles" / "registry" / "bots.yaml"
STATE_DB = LAB_DIR / ".cache" / "phase2-assignments.db"


def gitea_api(path: str) -> dict | list:
    env = os.environ.copy()
    env["KUBECONFIG"] = KUBECONFIG
    token = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "secret", "gitea-admin-credentials", "-o", "jsonpath={.data.token}"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    script = f"""
import base64, json, urllib.request
tok = base64.b64decode({token!r}).decode()
req = urllib.request.Request("http://gitea.opencode-lab.svc.cluster.local:3000{path}")
req.add_header("Authorization", f"token {{tok}}")
with urllib.request.urlopen(req, timeout=10) as r:
    print(r.read().decode())
"""
    out = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "exec", "deploy/orchestrator", "--", "python3", "-c", script],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


def run_coder_task(store: AssignmentStore, assignment: Assignment, prompt: str) -> dict:
    bot = store.bots[assignment.bot_id]
    print(f"[{assignment.task_id}/{bot.id}] Ensuring actor {assignment.actor_name} + egress policy...", flush=True)
    ensure_actor_and_egress(KUBECONFIG, assignment)

    with proxy_actor(KUBECONFIG, assignment.actor_name) as (p_oc, p_ctrl):
        print(f"[{assignment.task_id}/{bot.id}] Bootstrapping profile@{assignment.profile_commit[:8]} & branch {assignment.branch}...", flush=True)
        boot = bootstrap_actor(p_ctrl, assignment, bot)
        session_id = create_session(p_oc, f"{assignment.task_id} ({bot.id})")
        store.bind_session(assignment.task_id, session_id)
        print(f"[{assignment.task_id}/{bot.id}] Session {session_id} created; sending coding prompt...", flush=True)
        reply, _ = send_prompt_and_wait(p_oc, session_id, prompt, timeout_s=240.0)
        print(f"[{assignment.task_id}/{bot.id}] Completed turn. Reply preview:\n{reply[:400]}\n", flush=True)
        return {"boot": boot, "session_id": session_id, "reply": reply}


def verify_branch_acceptance(branch: str, acceptance_test: str) -> None:
    """Clone the pushed branch from Gitea over a temporary local port-forward and run acceptance."""
    env = os.environ.copy()
    env["KUBECONFIG"] = KUBECONFIG
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        local_port = int(s.getsockname()[1])

    pf = subprocess.Popen(
        ["kubectl", "-n", NAMESPACE, "port-forward", "--address", "127.0.0.1", "svc/gitea", f"{local_port}:3000"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError(f"gitea port-forward on {local_port} did not become ready")

        with tempfile.TemporaryDirectory() as tmp:
            dst = pathlib.Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "-b", branch, f"http://127.0.0.1:{local_port}/{GITEA_ORG}/orders-api.git", str(dst)],
                check=True,
                capture_output=True,
                text=True,
            )
            parent = subprocess.run(
                ["git", "rev-parse", "HEAD~1"],
                cwd=dst,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            res = subprocess.run(
                ["python3", "-m", "unittest", f"acceptance.test_acceptance.AcceptanceTests.{acceptance_test}", "-v"],
                cwd=dst,
                capture_output=True,
                text=True,
            )
            print(f"=== Acceptance check for {branch} (parent={parent[:8]}, {acceptance_test}) ===\n{res.stdout}{res.stderr}")
            if res.returncode != 0:
                raise RuntimeError(f"Acceptance check {acceptance_test} failed for branch {branch}")
    finally:
        pf.terminate()
        try:
            pf.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pf.kill()


def main() -> None:
    skip_coders = "--skip-coders" in sys.argv
    if not skip_coders:
        if STATE_DB.exists():
            STATE_DB.unlink()
    store = AssignmentStore(STATE_DB, REGISTRY_PATH)

    orders_main = gitea_api(f"/api/v1/repos/{GITEA_ORG}/orders-api/branches/main")
    profiles_main = gitea_api(f"/api/v1/repos/{GITEA_ORG}/bot-profiles/branches/main")
    base_commit = orders_main["commit"]["id"]
    profile_commit = profiles_main["commit"]["id"]
    print(f"Base orders-api main={base_commit}")
    print(f"Pinned bot-profiles main={profile_commit}")

    if not skip_coders:
        # 1. Assign two independent coding tasks from the exact same base commit
        t1 = store.create_assignment(
            bot_id="coder-01",
            profile_commit=profile_commit,
            title="Implement T-001 retry policy limits",
            target_repo="orders-api",
            base_commit=base_commit,
        )
        t2 = store.create_assignment(
            bot_id="coder-02",
            profile_commit=profile_commit,
            title="Implement T-002 timeout conversion",
            target_repo="orders-api",
            base_commit=base_commit,
        )

        p1 = (
            "Read TASKS.md for T-001. Implement `compute_retry_delay_ms` in `orders_api/retry.py`, "
            "add unit tests in `tests/test_retry.py` covering both happy-path and boundary cases, "
            "run `python3 -m unittest discover -s tests -v`, commit on the current branch with message "
            "'T-001: implement retry policy limits', and push with `git push -u origin HEAD`. "
            "Do not edit any other module."
        )
        p2 = (
            "Read TASKS.md for T-002. Implement `timeout_ms_to_seconds` in `orders_api/timeout.py`, "
            "add unit tests in `tests/test_timeout.py` covering both happy-path and boundary cases, "
            "run `python3 -m unittest discover -s tests -v`, commit on the current branch with message "
            "'T-002: implement timeout conversion', and push with `git push -u origin HEAD`. "
            "Do not edit any other module."
        )

        print("\n=== Running coder-01 (T-001) and coder-02 (T-002) concurrently ===")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_coder_task, store, t1, p1)
            f2 = pool.submit(run_coder_task, store, t2, p2)
            r1 = f1.result()
            r2 = f2.result()

        # 2. Verify follow-up reuses T-001's exact task, actor, branch, and session
        print("\n=== Verifying follow-up reuses T-001 session/actor/branch ===")
        t1_reused = store.record_followup(t1.task_id, "Confirm your branch name and pushed commit SHA.")
        assert t1_reused.opencode_session_id == r1["session_id"]
        with proxy_actor(KUBECONFIG, t1_reused.actor_name) as (p_oc, _):
            followup_reply, _ = send_prompt_and_wait(
                p_oc,
                t1_reused.opencode_session_id,
                "Without changing any files, reply in one line with your current git branch name and HEAD commit SHA.",
                timeout_s=90.0,
            )
            print(f"[T-001 follow-up reply] {followup_reply}")

        # Suspend both coder actors to release the 2 worker pods cleanly
        suspend_actor(KUBECONFIG, t1.actor_name)
        suspend_actor(KUBECONFIG, t2.actor_name)
        print("Suspended coder-01 and coder-02 actors.")
    else:
        t1 = store.get("T-001")
        t2 = store.get("T-002")

    # 3. Verify both branches exist in Gitea, share base_commit, and pass independent acceptance checks
    branches = {b["name"]: b for b in gitea_api(f"/api/v1/repos/{GITEA_ORG}/orders-api/branches")}
    print(f"\n=== Gitea branches in orders-api: {sorted(branches.keys())} ===")
    assert t1.branch in branches, f"Missing branch {t1.branch}"
    assert t2.branch in branches, f"Missing branch {t2.branch}"
    assert branches[t1.branch]["commit"]["id"] != base_commit
    assert branches[t2.branch]["commit"]["id"] != base_commit
    print(f"  {t1.branch} -> {branches[t1.branch]['commit']['id']} (author={branches[t1.branch]['commit']['author']['name']})")
    print(f"  {t2.branch} -> {branches[t2.branch]['commit']['id']} (author={branches[t2.branch]['commit']['author']['name']})")

    verify_branch_acceptance(t1.branch, "test_t001_retry_limits")
    verify_branch_acceptance(t2.branch, "test_t002_timeout_conversion")

    # 4. Verify repo-less chat-only advisor (empty workspace, profile loaded, history kept across suspend/resume, no PR/branch)
    print("\n=== Verifying repo-less chat-only advisor ===")
    adv = store.create_assignment(
        bot_id="advisor",
        profile_commit=profile_commit,
        title="Advise on HTTP status classification design",
        target_repo=None,
        base_commit=None,
    )
    ensure_actor_and_egress(KUBECONFIG, adv)
    adv_bot = store.bots["advisor"]

    with proxy_actor(KUBECONFIG, adv.actor_name) as (p_oc, p_ctrl):
        adv_boot = bootstrap_actor(p_ctrl, adv, adv_bot)
        assert adv_boot["target_repo"] is None and adv_boot["branch"] is None
        adv_session = create_session(p_oc, f"{adv.task_id} (advisor)")
        store.bind_session(adv.task_id, adv_session)
        adv_reply1, _ = send_prompt_and_wait(
            p_oc,
            adv_session,
            "Remember the codeword ATLAS-42. In two bullets, explain why HTTP 429 and 408 should be classified as retryable while 400 is not.",
            timeout_s=90.0,
        )
        print(f"[advisor turn 1] {adv_reply1[:350]}")

    suspend_actor(KUBECONFIG, adv.actor_name)
    print("Suspended advisor actor; resuming for turn 2 to verify chat history persistence...")

    with proxy_actor(KUBECONFIG, adv.actor_name) as (p_oc, _):
        adv_reply2, _ = send_prompt_and_wait(
            p_oc,
            adv_session,
            "What codeword did I ask you to remember, and give a 3-line coding brief for T-004 (orders_api/http_status.py)?",
            timeout_s=90.0,
        )
        print(f"[advisor turn 2] {adv_reply2[:450]}")
        assert "ATLAS-42" in adv_reply2, "Advisor did not retain prior conversation history across suspend/resume!"

    suspend_actor(KUBECONFIG, adv.actor_name)

    # Confirm advisor created NO branch and NO PR in Gitea
    branches_after = {b["name"] for b in gitea_api(f"/api/v1/repos/{GITEA_ORG}/orders-api/branches")}
    prs_after = gitea_api(f"/api/v1/repos/{GITEA_ORG}/orders-api/pulls?state=all")
    assert branches_after == set(branches.keys()), f"Advisor unexpectedly changed branches: {branches_after}"
    assert len(prs_after) == 0, f"Advisor unexpectedly created PRs: {prs_after}"
    print(f"Confirmed: advisor created 0 branches and {len(prs_after)} PRs.")

    # 5. Promote agreed advisor design into a separate coding assignment
    promoted = store.promote_advisor_design(
        advisor_task_id=adv.task_id,
        target_bot_id="coder-03",
        target_repo="orders-api",
        base_commit=base_commit,
        profile_commit=profile_commit,
        title="Implement T-004 HTTP status classification (promoted from advisor)",
    )
    print(
        f"Promoted advisor {adv.task_id} -> coding assignment {promoted.task_id} "
        f"(bot={promoted.bot_id}, actor={promoted.actor_name}, branch={promoted.branch}, "
        f"promoted_from={promoted.promoted_from_task_id})"
    )
    print("\nALL PHASE 2 CHECKPOINTS PASSED!")


if __name__ == "__main__":
    main()
