"""Focused unit tests for the SQLite orchestrator, FIFO routing, interrupt, and timeout reconciliation."""

from __future__ import annotations

import json
import pathlib
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from orchestrator.app import OrchestratorApp
from orchestrator.store import OrchestratorStore
from orchestrator.substrate_client import GiteaClient, TransportUncertainError
from orchestrator.worker import TaskCoordinator

REGISTRY_PATH = (
    pathlib.Path(__file__).resolve().parent.parent.parent
    / "repos"
    / "bot-profiles"
    / "registry"
    / "bots.yaml"
)


class FakeGitea(GiteaClient):
    def __init__(self) -> None:
        self.branches: dict[tuple[str, str], str] = {
            ("orders-api", "main"): "base0000",
            ("bot-profiles", "main"): "prof0000",
        }

    def is_healthy(self) -> bool:
        return True

    def get_branch_sha(self, repo: str, branch: str = "main") -> str:
        return self.branches[(repo, branch)]

    def get_branch_sha_or_none(self, repo: str, branch: str) -> str | None:
        return self.branches.get((repo, branch))

    def get_review_diff(self, repo: str, base: str, head: str) -> str:
        return f"diff --git a/retry.py b/retry.py\n+change from {base} to {head}"


class FakeActorClient:
    """Thread-safe fake OpenCode actor server supporting timeouts, interrupts, and multi-bot isolation."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sessions: dict[str, list[dict]] = {}  # newest-first per session_id
        self.sent_calls: list[tuple[str, str, str]] = []  # (actor, cmd_id, text)
        self.interrupted: list[str] = []
        self.timeout_once_already_delivered: set[str] = set()
        self.timeout_once_not_delivered: set[str] = set()
        self.fail_history_for_actor: set[str] = set()
        self.block_gate: dict[str, threading.Event] = {}  # actor -> event releasing turn completion
        self.replies: dict[str, str] = {}
        self._msg_seq = 0

    def _next_id(self, prefix: str) -> str:
        self._msg_seq += 1
        return f"{prefix}_{self._msg_seq}"

    def ensure_actor(self, actor_name: str, profile: str) -> None:
        pass

    def bootstrap_actor(self, actor_name: str, payload: dict) -> dict:
        return {"status": "ready", **payload}

    def create_session(self, actor_name: str, title: str) -> str:
        with self.lock:
            sid = f"ses_{actor_name}"
            self.sessions.setdefault(sid, [])
            return sid

    def send_prompt(self, actor_name: str, session_id: str, text: str, command_id: str, timeout: float = 25.0) -> str:
        with self.lock:
            self.sent_calls.append((actor_name, command_id, text))

            if command_id in self.timeout_once_already_delivered:
                self.timeout_once_already_delivered.remove(command_id)
                # Server actually accepted the prompt, then connection dropped!
                self._record_turn_locked(actor_name, session_id, command_id, text)
                raise TransportUncertainError("simulated read timeout after delivery")

            if command_id in self.timeout_once_not_delivered:
                self.timeout_once_not_delivered.remove(command_id)
                raise TransportUncertainError("simulated timeout before server received prompt")

            msg_id = self._record_turn_locked(actor_name, session_id, command_id, text)
            return msg_id

    def _record_turn_locked(self, actor_name: str, session_id: str, command_id: str, text: str) -> str:
        uid = self._next_id("user")
        self.sessions[session_id].insert(
            0, {"id": uid, "type": "user", "text": text, "metadata": {"command_id": command_id}}
        )
        gate = self.block_gate.get(actor_name)
        if gate is None or gate.is_set():
            self._finish_turn_locked(session_id, text)
        else:
            # Settle asynchronously once the test releases gate
            def _finish():
                gate.wait(timeout=5.0)
                with self.lock:
                    self._finish_turn_locked(session_id, text)

            threading.Thread(target=_finish, daemon=True).start()
        return uid

    def _finish_turn_locked(self, session_id: str, text: str) -> None:
        aid = self._next_id("asst")
        iid = self._next_id("idle")
        self.sessions[session_id].insert(
            0, {"id": aid, "type": "assistant", "content": [{"type": "text", "text": self.replies.get(session_id, f"ACK: {text} (3 passed)")}]}
        )
        self.sessions[session_id].insert(0, {"id": iid, "type": "idle", "outcome": "succeeded"})

    def interrupt_session(self, actor_name: str, session_id: str) -> None:
        with self.lock:
            self.interrupted.append(actor_name)

    def list_session_messages(self, actor_name: str, session_id: str, timeout: float = 20.0) -> list[dict]:
        with self.lock:
            if actor_name in self.fail_history_for_actor:
                raise TransportUncertainError("actor unreachable during reconcile")
            return list(self.sessions.get(session_id, []))


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = pathlib.Path(self._tmp.name) / "orchestrator.db"
        self.store = OrchestratorStore(self.db_path, REGISTRY_PATH)
        self.fake_actors = FakeActorClient()
        self.fake_gitea = FakeGitea()
        self.coord = TaskCoordinator(
            self.store, self.fake_actors, self.fake_gitea, poll_interval_s=0.05, turn_timeout_s=5.0
        )

    def tearDown(self) -> None:
        self.coord.shutdown()
        for gate in self.fake_actors.block_gate.values():
            gate.set()
        for worker in list(self.coord._active_workers.values()):
            worker.join(timeout=1)
        self._tmp.cleanup()

    def _wait_cmd(self, command_id: str, target_states: tuple[str, ...], timeout: float = 4.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            c = self.store.get_command(command_id)
            if c["completion_state"] in target_states:
                return c
            time.sleep(0.05)
        self.fail(f"command {command_id} stuck at {self.store.get_command(command_id)}")

    def test_reviewer_correction_reuses_coder_session_and_reviews_new_head(self) -> None:
        task, cmd = self.store.create_task(
            "coder-01", "prof0000", "Check retry policy", target_repo="orders-api", base_commit="0" * 40
        )
        branch = ("orders-api", task["branch"])
        self.fake_gitea.branches[branch] = "a" * 40
        self.coord.notify_task(task["task_id"])
        self._wait_cmd(cmd["command_id"], ("completed",))
        original = self.store.get_task(task["task_id"])
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        self.fake_actors.replies["ses_task-t-002-reviewer"] = json.dumps(
            {"decision": "request_correction", "summary": "retry.py:5: include the last attempt"}
        )
        self.fake_actors.replies["ses_task-t-003-reviewer"] = json.dumps(
            {"decision": "no_findings", "summary": "Boundary covered"}
        )
        gate = threading.Event()
        self.fake_actors.block_gate[task["actor_name"]] = gate
        status, review = app.handle_review(task["task_id"], {"head_sha": original["head_sha"]})
        self.assertEqual(status, 202)
        self.assertEqual(review["reviewer_task_id"], "T-002")
        self.assertEqual(self.store.get_task("T-002")["base_commit"], original["head_sha"])
        self.assertIn("diff --git", self.store.list_commands("T-002")[0]["prompt"])
        deadline = time.monotonic() + 4
        while len(self.fake_actors.sent_calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.fake_actors.sent_calls), 3)
        actor, correction_id, prompt = self.fake_actors.sent_calls[-1]
        self.assertEqual(actor, original["actor_name"])
        self.assertIn("include the last attempt", prompt)
        self.fake_gitea.branches[branch] = "b" * 40
        gate.set()
        while self.coord.active_worker_count() and time.monotonic() < deadline:
            time.sleep(0.02)
        _, detail = app.handle_get_task(task["task_id"], sync=False)
        self.assertEqual([r["status"] for r in detail["reviews"]], ["revised", "no_findings"])
        self.assertEqual(detail["reviews"][0]["correction_command_id"], correction_id)
        self.assertEqual(detail["task"]["opencode_session_id"], original["opencode_session_id"])
        self.assertEqual(detail["task"]["branch"], original["branch"])
        self.assertEqual(len(self.fake_actors.sent_calls), 4)
        self.assertEqual(self.fake_actors.interrupted, [])

    def test_reviewer_delegates_to_a_fresh_coder_session_from_main(self) -> None:
        source, cmd = self.store.create_task(
            "coder-01", "prof0000", "Check retry policy", target_repo="orders-api", base_commit="0" * 40
        )
        self.fake_gitea.branches["orders-api", source["branch"]] = "a" * 40
        self.fake_gitea.branches["orders-api", "main"] = "b" * 40
        self.coord.notify_task(source["task_id"])
        self._wait_cmd(cmd["command_id"], ("completed",))
        original = self.store.get_task(source["task_id"])
        self.fake_actors.replies["ses_task-t-002-reviewer"] = json.dumps(
            {"decision": "delegate_task", "summary": "T-002: Implement timeout conversion with tests"}
        )
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        app.handle_review(source["task_id"], {"head_sha": original["head_sha"], "allow_delegation": True})
        deadline = time.monotonic() + 4
        while self.coord.active_worker_count() and time.monotonic() < deadline:
            time.sleep(0.02)
        _, detail = app.handle_get_task(source["task_id"], sync=False)
        self.assertEqual(detail["task"]["opencode_session_id"], original["opencode_session_id"])
        self.assertEqual(len(detail["commands"]), 1)
        review = detail["reviews"][0]
        self.assertEqual(review["delegation_state"], "completed")
        delegated = self.store.get_task(review["delegated_task_id"])
        self.assertEqual(delegated["bot_id"], "coder-02")
        self.assertEqual(delegated["target_repo"], "orders-api")
        self.assertEqual(delegated["base_commit"], "b" * 40)
        for key in ("opencode_session_id", "actor_name", "branch"):
            self.assertTrue(delegated[key])
            self.assertNotEqual(delegated[key], original[key])
        self.assertEqual(len(self.fake_actors.sent_calls), 3)
        self.assertIn("Implement timeout conversion", self.fake_actors.sent_calls[-1][2])
        self.assertIn(delegated["branch"], self.fake_actors.sent_calls[-1][2])

    def test_fifo_queue_and_cross_bot_isolation(self) -> None:
        gate_b = threading.Event()
        self.fake_actors.block_gate["task-t-002-coder-02"] = gate_b

        t_a, c_a1 = self.store.create_task("coder-01", "prof0000", "A-turn-1", target_repo="orders-api", base_commit="base0000")
        t_b, c_b1 = self.store.create_task("coder-02", "prof0000", "B-turn-1", target_repo="orders-api", base_commit="base0000")
        self.coord.notify_task(t_a["task_id"])
        self.coord.notify_task(t_b["task_id"])

        self._wait_cmd(c_a1["command_id"], ("completed",))
        # While bot B is still editing (blocked on gate_b), send a follow-up to bot A
        c_a2 = self.store.enqueue_command(t_a["task_id"], "followup", "A-turn-2")
        self.coord.notify_task(t_a["task_id"])
        self._wait_cmd(c_a2["command_id"], ("completed",))

        # Verify ONLY bot A received A-turn-2, while bot B is still running B-turn-1
        self.assertEqual(self.store.get_command(c_b1["command_id"])["completion_state"], "running")
        b_prompts = [txt for actor, _, txt in self.fake_actors.sent_calls if actor == t_b["actor_name"]]
        self.assertEqual(b_prompts, ["B-turn-1"])

        # Release bot B and confirm clean completion
        gate_b.set()
        self._wait_cmd(c_b1["command_id"], ("completed",))

    def test_explicit_interrupt_and_send(self) -> None:
        gate_a = threading.Event()
        self.fake_actors.block_gate["task-t-001-coder-01"] = gate_a

        t_a, c1 = self.store.create_task("coder-01", "prof0000", "Long turn", target_repo="orders-api", base_commit="base0000")
        self.coord.notify_task(t_a["task_id"])

        # Wait until c1 is delivered & running
        deadline = time.monotonic() + 3.0
        while self.store.get_command(c1["command_id"])["delivery_state"] != "delivered" and time.monotonic() < deadline:
            time.sleep(0.03)

        # Operator explicitly interrupts and sends a new instruction
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        body = {"mode": "interrupt_and_send", "prompt": "Urgent steering", "idempotency_key": "steer:1"}
        c2 = app.handle_send_command(t_a["task_id"], body)[1]["command"]

        c1_final = self._wait_cmd(c1["command_id"], ("interrupted",))
        self._wait_cmd(c2["command_id"], ("running",))
        replay = app.handle_send_command(t_a["task_id"], body)[1]["command"]
        self.assertEqual(replay["command_id"], c2["command_id"])
        gate_a.set()
        c2_final = self._wait_cmd(c2["command_id"], ("completed",))
        self.assertEqual(c1_final["completion_state"], "interrupted")
        self.assertEqual(c2_final["completion_state"], "completed")
        self.assertEqual(self.fake_actors.interrupted, [t_a["actor_name"]])
        self.assertEqual(len(self.fake_actors.sent_calls), 2)

    def test_stop_replay_cannot_interrupt_next_turn(self) -> None:
        task, first = self.store.create_task("advisor", "profile", "First")
        tid = task["task_id"]
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        self.fake_actors.block_gate[task["actor_name"]] = threading.Event()
        self.coord.notify_task(tid)
        self._wait_cmd(first["command_id"], ("running",))
        body = {"idempotency_key": "stop:1"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            stops = list(pool.map(lambda _: app.handle_interrupt(tid, body)[1]["command"], range(4)))
        self.assertEqual(len({c["command_id"] for c in stops}), 1)
        self.assertEqual(stops[0]["interrupt_target_id"], first["command_id"])
        self._wait_cmd(first["command_id"], ("interrupted",))
        second = app.handle_send_command(tid, {"prompt": "Second"})[1]["command"]
        self._wait_cmd(second["command_id"], ("running",))
        replay = app.handle_interrupt(tid, body)[1]["command"]
        self.assertEqual(replay["command_id"], stops[0]["command_id"])
        with self.assertRaisesRegex(ValueError, "Active turn changed"):
            app.handle_interrupt(tid, {"interrupt_target_id": first["command_id"]})
        with self.assertRaisesRegex(ValueError, "Idempotency key"):
            app.handle_send_command(tid, {**body, "prompt": "Different"})
        self.fake_actors.block_gate[task["actor_name"]].set()
        self._wait_cmd(second["command_id"], ("completed",))
        self.assertEqual(self.fake_actors.interrupted, [task["actor_name"]])

    def test_unconfirmed_stop_does_not_mark_turn_interrupted_or_retry(self) -> None:
        task, first = self.store.create_task("advisor", "profile", "First")
        tid = task["task_id"]
        self.fake_actors.block_gate[task["actor_name"]] = threading.Event()
        self.coord.notify_task(tid)
        self._wait_cmd(first["command_id"], ("running",))
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        with patch.object(self.fake_actors, "interrupt_session", side_effect=TimeoutError) as interrupt:
            body = {"idempotency_key": "stop:2"}
            stop = app.handle_interrupt(tid, body)[1]["command"]
            self._wait_cmd(stop["command_id"], ("failed",))
            app.handle_interrupt(tid, body)
            self.fake_actors.block_gate[task["actor_name"]].set()
            self._wait_cmd(first["command_id"], ("completed",))
            interrupt.assert_called_once()

    def test_restart_after_claiming_stop_never_repeats_session_interrupt(self) -> None:
        task, first = self.store.create_task("advisor", "profile", "First")
        tid = task["task_id"]
        session = self.fake_actors.create_session(task["actor_name"], tid)
        self.store.update_task(tid, opencode_session_id=session)
        mid = self.fake_actors.send_prompt(task["actor_name"], session, "First", first["command_id"])
        self.store.update_command(first["command_id"], delivery_state="delivered", completion_state="running",
                                  opencode_message_id=mid)
        stop = self.store.enqueue_command(tid, "interrupt", "interrupt active turn", "stop:crash")
        self.assertEqual(self.store.claim_interrupt(first["command_id"])["command_id"], stop["command_id"])
        self.fake_actors.interrupt_session(task["actor_name"], session)
        second = self.store.enqueue_command(tid, "followup", "Second")
        store = OrchestratorStore(self.db_path, REGISTRY_PATH)
        self.assertEqual(store.reconcile_after_restart(), [tid])
        TaskCoordinator(store, self.fake_actors, self.fake_gitea)._run_task_loop(tid)
        self.assertEqual(self.fake_actors.interrupted, [task["actor_name"]])
        self.assertEqual(store.get_command(stop["command_id"])["completion_state"], "failed")
        self.assertEqual(store.get_command(second["command_id"])["completion_state"], "completed")

    def test_earlier_unbound_message_cannot_confirm_repeated_prompt(self) -> None:
        task, first = self.store.create_task("advisor", "profile", "Repeat")
        tid = task["task_id"]
        self.coord._run_task_loop(tid)
        session = self.store.get_task(tid)["opencode_session_id"]
        self.fake_actors.sessions[session][-1].pop("metadata")
        self.store.update_command(first["command_id"], opencode_message_id=None, completion_state="interrupted")
        second = self.store.enqueue_command(tid, "followup", "Repeat")
        self.fake_actors.timeout_once_not_delivered.add(second["command_id"])
        self.coord._run_task_loop(tid)
        self.assertEqual(self.store.get_command(second["command_id"])["completion_state"], "unresolved")
        self.assertEqual(len(self.fake_actors.sent_calls), 2)

    def test_repeated_text_cannot_reuse_an_earlier_turn(self) -> None:
        for metadata in (True, False):
            with self.subTest(metadata=metadata):
                task, first = self.store.create_task("advisor", "profile", "Repeat")
                tid = task["task_id"]
                self.coord._run_task_loop(tid)
                if not metadata:
                    session = self.store.get_task(tid)["opencode_session_id"]
                    self.fake_actors.sessions[session][-1].pop("metadata")
                second = self.store.enqueue_command(tid, "followup", "Repeat")
                self.fake_actors.timeout_once_not_delivered.add(second["command_id"])
                self.coord._run_task_loop(tid)
                before, after = self.store.list_commands(tid)
                self.assertEqual(after["completion_state"], "completed")
                self.assertNotEqual(before["opencode_message_id"], after["opencode_message_id"])
                self.assertEqual([cmd for actor, cmd, _ in self.fake_actors.sent_calls if actor == task["actor_name"]],
                                 [first["command_id"], second["command_id"], second["command_id"]])

    def test_unattributed_duplicate_messages_require_reconciliation(self) -> None:
        task, cmd = self.store.create_task("advisor", "profile", "Repeat")
        tid = task["task_id"]
        session = self.fake_actors.create_session(task["actor_name"], tid)
        self.store.update_task(tid, opencode_session_id=session)
        self.store.update_command(cmd["command_id"], delivery_state="uncertain")
        self.fake_actors.sessions[session] = [
            {"id": message_id, "type": "user", "text": "Repeat"} for message_id in ("u2", "u1")
        ]
        self.coord._run_task_loop(tid)
        self.assertEqual(self.store.get_command(cmd["command_id"])["completion_state"], "unresolved")
        self.assertFalse(self.fake_actors.sent_calls)

    def test_resume_delivered_turn_preserves_fifo_and_never_resends(self) -> None:
        task, first = self.store.create_task("advisor", "profile", "First")
        tid = task["task_id"]
        next_cmd = self.store.enqueue_command(tid, "followup", "Second")
        self.coord.turn_timeout_s = 0
        self.coord._run_task_loop(tid)
        app = OrchestratorApp(self.store, self.coord, self.fake_gitea)
        self.assertEqual(app.handle_get_healthz()[1]["unresolved_commands"], 1)
        self.assertEqual(self.store.get_command(next_cmd["command_id"])["delivery_state"], "queued")
        self.coord.turn_timeout_s = 5
        self.assertEqual(app.handle_reconcile(tid)[1]["requeued_for_reconcile"], 1)
        self._wait_cmd(next_cmd["command_id"], ("completed",))
        self.assertEqual(app.handle_get_healthz()[1]["unresolved_commands"], 0)
        self.assertEqual([c[1] for c in self.fake_actors.sent_calls], [first["command_id"], next_cmd["command_id"]])
        self.assertIsNone(self.store.get_command(first["command_id"])["error_detail"])

    def test_transport_timeout_reconciles_without_duplicate_send(self) -> None:
        t1, c1 = self.store.create_task("coder-01", "prof0000", "First turn", target_repo="orders-api", base_commit="base0000")
        self.fake_actors.timeout_once_already_delivered.add(c1["command_id"])
        self.coord.notify_task(t1["task_id"])

        done = self._wait_cmd(c1["command_id"], ("completed",))
        self.assertEqual(done["delivery_state"], "delivered")
        # Must NOT have retried send_prompt because reconcile found the message in session history!
        sends_for_c1 = [x for x in self.fake_actors.sent_calls if x[1] == c1["command_id"]]
        self.assertEqual(len(sends_for_c1), 1)

    def test_transport_timeout_retries_when_absent_and_surfaces_unresolved_when_unreachable(self) -> None:
        # Case 1: absent from session history -> retries once and completes
        t1, c1 = self.store.create_task("coder-01", "prof0000", "Retryable timeout", target_repo="orders-api", base_commit="base0000")
        self.fake_actors.timeout_once_not_delivered.add(c1["command_id"])
        self.coord.notify_task(t1["task_id"])
        done = self._wait_cmd(c1["command_id"], ("completed",))
        self.assertEqual(done["delivery_state"], "delivered")
        self.assertEqual(len([x for x in self.fake_actors.sent_calls if x[1] == c1["command_id"]]), 2)

        # Case 2: timeout AND session history unreachable -> surfaced as unresolved delivery
        t2, c2 = self.store.create_task("coder-02", "prof0000", "Unreachable actor", target_repo="orders-api", base_commit="base0000")
        self.fake_actors.timeout_once_not_delivered.add(c2["command_id"])
        self.fake_actors.fail_history_for_actor.add(t2["actor_name"])
        self.coord.notify_task(t2["task_id"])
        unres = self._wait_cmd(c2["command_id"], ("unresolved",))
        self.assertEqual(unres["delivery_state"], "unresolved")
        self.assertEqual(self.store.get_task(t2["task_id"])["attention_state"], "unresolved_delivery")

    def test_idempotency_key_and_coordinator_restart_recovery(self) -> None:
        t1, c1 = self.store.create_task(
            "coder-01", "prof0000", "Initial", target_repo="orders-api", base_commit="base0000", idempotency_key="tg:100"
        )
        t1_dup, c1_dup = self.store.create_task(
            "coder-01", "prof0000", "Initial", target_repo="orders-api", base_commit="base0000", idempotency_key="tg:100"
        )
        self.assertEqual(t1["task_id"], t1_dup["task_id"])
        self.assertEqual(c1["command_id"], c1_dup["command_id"])

        # Simulate crash mid-delivery: bind session, record delivering command, then restart coordinator
        sid = self.fake_actors.create_session(t1["actor_name"], "T-001")
        self.store.update_task(t1["task_id"], opencode_session_id=sid)
        self.store.update_command(c1["command_id"], delivery_state="delivering")

        # Fresh store + coordinator reading the same SQLite file
        store2 = OrchestratorStore(self.db_path, REGISTRY_PATH)
        coord2 = TaskCoordinator(store2, self.fake_actors, self.fake_gitea, poll_interval_s=0.05)
        try:
            recovered = coord2.recover_on_startup()
            self.assertEqual(recovered, [t1["task_id"]])
            deadline = time.monotonic() + 4.0
            while store2.get_command(c1["command_id"])["completion_state"] != "completed" and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(store2.get_command(c1["command_id"])["completion_state"], "completed")
            self.assertEqual(store2.get_task(t1["task_id"])["opencode_session_id"], sid)
            self.assertEqual(store2.get_task(t1["task_id"])["branch"], t1["branch"])
        finally:
            coord2.shutdown()


if __name__ == "__main__":
    unittest.main()
