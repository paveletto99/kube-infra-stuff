"""Review authorization, A2A HTTP binding, replay, and escalation with a temporary store."""

import json
import pathlib
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

from orchestrator.app import OrchestratorApp, make_handler
from orchestrator.review_a2a import ReviewGateway, correction_message
from orchestrator.store import OrchestratorStore
from orchestrator.worker import TaskCoordinator

REGISTRY = pathlib.Path(__file__).resolve().parents[2] / "repos/bot-profiles/registry/bots.yaml"
HEAD = "a" * 40
FINDING = "retry.py:5: include the last attempt"
FOLLOWUP = "T-002: Implement timeout conversion and boundary tests in the timeout module."


class ReviewGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = OrchestratorStore(pathlib.Path(tmp.name) / "test.db", REGISTRY)
        self.gitea = Mock()
        self.gitea.get_branch_sha.return_value = "b" * 40
        self.gitea.get_branch_sha_or_none.return_value = HEAD
        self.gitea.get_review_diff.return_value = "diff --git a/retry.py b/retry.py"
        self.notify = Mock()
        self.gateway = ReviewGateway(self.store, self.gitea, self.notify)
        self.coder = self.ready_task("coder-01")

    def ready_task(self, bot):
        task, command = self.store.create_task(
            bot, "profile", "Check the boundary", target_repo="orders-api", base_commit="0" * 40
        )
        self.complete(command["command_id"], "Done")
        self.store.update_task(
            task["task_id"], head_sha=HEAD, status="ready_for_review", opencode_session_id=f"test-{bot}"
        )
        return task["task_id"]

    def complete(self, command_id, response):
        self.store.update_command(
            command_id, delivery_state="delivered", completion_state="completed", response_text=response
        )

    def review(self, head=HEAD):
        review = self.gateway.start_review(self.coder, head)
        self.complete(review["review_command_id"], json.dumps({"decision": "request_correction", "summary": FINDING}))
        return review

    def delegation_review(self, coder=None):
        review = self.gateway.start_review(coder or self.coder, HEAD, allow_delegation=True)
        self.complete(review["review_command_id"], json.dumps({"decision": "delegate_task", "summary": FOLLOWUP}))
        return review

    def test_delegation_requires_explicit_consent_for_this_revision(self):
        app = OrchestratorApp(self.store, Mock(reviews=self.gateway), self.gitea)
        for extra in ({"allow_delegation": "false"}, {"allow_delegation": 1}, {"bot_id": "coder-03"}):
            with self.assertRaises(ValueError):
                app.handle_review(self.coder, {"head_sha": HEAD, **extra})
        review = self.gateway.start_review(self.coder, HEAD)
        with self.assertRaises(ValueError):
            self.gateway.start_review(self.coder, HEAD, allow_delegation=True)
        self.complete(review["review_command_id"], json.dumps({"decision": "delegate_task", "summary": FOLLOWUP}))
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual(len(self.store.list_tasks()), 2)

    def test_delegation_skips_busy_coders_even_with_newer_idle_history(self):
        older = self.ready_task("coder-02")
        self.store.update_task(older, status="idle")
        self.store.enqueue_command(older, "followup", "Queued on previous task")
        for i in range(2, 11):
            task_id = self.ready_task(f"coder-{i:02d}")
            self.store.update_task(task_id, status="idle" if i in (2, 4) else "needs_input")
        self.assertEqual([b["bot_id"] for b in self.store.list_bots() if b["available_for_delegation"]], ["coder-04"])
        review = self.delegation_review()
        self.gateway.advance(review["review_command_id"])
        record = self.store.correction_history(self.coder)[0]
        self.assertEqual(record["status"], "delegated")
        self.assertEqual(record["delegated_bot_id"], "coder-04")
        self.assertEqual(self.store.correction_history(record["delegated_task_id"]), [record])
        self.assertEqual(self.store.correction_history(review["reviewer_task_id"]), [record])
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)
        self.assertFalse(any(b["available_for_delegation"] for b in self.store.list_bots()))

    def test_automatic_review_does_not_inherit_delegation_consent(self):
        review = self.gateway.start_review(self.coder, HEAD, allow_delegation=True)
        self.complete(review["review_command_id"], json.dumps({"decision": "request_correction", "summary": FINDING}))
        self.gateway.advance(review["review_command_id"])
        correction_id = self.store.list_commands(self.coder)[-1]["command_id"]
        self.complete(correction_id, "Fixed")
        self.store.update_task(self.coder, head_sha="c" * 40)
        self.gitea.get_branch_sha_or_none.return_value = "c" * 40
        self.gateway.advance(correction_id)
        followup = self.store.correction_history(self.coder)[-1]
        self.assertFalse(followup["allow_delegation"])
        self.complete(followup["review_command_id"], json.dumps({"decision": "delegate_task", "summary": FOLLOWUP}))
        self.gateway.advance(followup["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[-1]["status"], "needs_input")
        self.assertEqual(len(self.store.list_tasks()), 3)

    def test_competing_reviews_reserve_the_last_coder_once(self):
        other = self.ready_task("coder-02")
        reviews = [self.delegation_review(), self.delegation_review(other)]
        for i in range(4, 11):
            self.store.create_task(f"coder-{i:02d}", "profile", "Busy", target_repo="orders-api", base_commit=HEAD)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.gateway.advance, [r["review_command_id"] for r in reviews]))
        results = [self.store.review_for_command(r["review_command_id"]) for r in reviews]
        self.assertCountEqual([r["status"] for r in results], ["delegated", "needs_input"])
        self.assertEqual([t["bot_id"] for t in self.store.list_tasks() if t["bot_id"] == "coder-03"], ["coder-03"])
        blocked = next(r for r in results if r["status"] == "needs_input")
        self.assertIn("available coder", blocked["summary"])
        self.assertEqual(self.store.active_review_commands(), [])

    def test_restart_and_concurrent_delegation_replays_reuse_assignment(self):
        review = self.delegation_review()
        reopened = OrchestratorStore(self.store.db_path, REGISTRY)
        coordinator = TaskCoordinator(reopened, Mock(), self.gitea)
        coordinator.reviews.notify = self.notify
        with ThreadPoolExecutor(max_workers=4) as pool:
            recovery = pool.submit(coordinator.reviews.advance, review["review_command_id"])
            list(pool.map(self.gateway.advance, [review["review_command_id"]] * 6))
            recovery.result()
        coordinator.notify_task = Mock()
        coordinator.recover_on_startup()
        self.assertEqual(len(reopened.list_tasks()), 3)
        coordinator.notify_task.assert_called_once_with("T-003")
        self.assertEqual(len(reopened.list_commands("T-003")), 1)

    def test_delegation_rechecks_source_before_allocating(self):
        review = self.delegation_review()
        self.gitea.get_branch_sha_or_none.return_value = "e" * 40
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual(len(self.store.list_tasks()), 2)

    def test_mixed_exercise_numbers_cannot_assign_the_reviewed_work_again(self):
        review = self.gateway.start_review(self.coder, HEAD, allow_delegation=True)
        reply = {"decision": "delegate_task", "summary": "T-007 rate limit passed. Delegate T-006 currency."}
        self.complete(review["review_command_id"], json.dumps(reply))
        self.gateway.advance(review["review_command_id"])
        record = self.store.review_for_command(review["review_command_id"])
        self.assertEqual(record["status"], "needs_input")
        self.assertIn("exercise", record["summary"])
        self.assertEqual(len(self.store.list_tasks()), 2)

    def test_missing_exercise_number_needs_input(self):
        review = self.gateway.start_review(self.coder, HEAD, allow_delegation=True)
        reply = {"decision": "delegate_task", "summary": "Implement another exercise."}
        self.complete(review["review_command_id"], json.dumps(reply))
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.review_for_command(review["review_command_id"])["status"], "needs_input")
        self.assertEqual(len(self.store.list_tasks()), 2)

    def test_delegation_separates_exercise_number_from_orchestrator_ids(self):
        review = self.delegation_review()
        self.gateway.advance(review["review_command_id"])
        record = self.store.review_for_command(review["review_command_id"])
        cmd = self.store.get_command(record["delegation_command_id"])
        self.assertIn("TASKS.md exercise: T-002", cmd["prompt"])
        self.assertIn("task/t-003/coder-02", cmd["prompt"])
        self.assertNotIn("T-003", cmd["prompt"])
        self.assertNotIn(self.coder, cmd["prompt"])
        self.assertNotIn(HEAD, cmd["prompt"])

    def http_client(self):
        app = OrchestratorApp(self.store, Mock(reviews=self.gateway), self.gitea)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)

        def call(path, body=None, status=200):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            headers = {"Content-Type": "application/a2a+json", "A2A-Version": "1.0"}
            conn.request("GET" if body is None else "POST", path, json.dumps(body) if body else None, headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, status)
            return json.loads(resp.read())

        return call

    def test_http_delegation_cannot_override_assignment_or_replay_as_correction(self):
        call = self.http_client()
        card = call("/.well-known/agent-card.json")
        self.assertIn("delegate_task", [s["id"] for s in card["skills"]])
        review = call(f"/api/tasks/{self.coder}/review", {"head_sha": HEAD, "allow_delegation": True}, 202)
        self.assertIs(review["allow_delegation"], True)
        self.complete(review["review_command_id"], json.dumps({"decision": "delegate_task", "summary": FOLLOWUP}))
        path = "/a2a/message:send"
        message = {
            "messageId": review["review_command_id"],
            "role": "ROLE_USER",
            "metadata": {"sourceTaskId": self.coder, "headSha": HEAD},
            "parts": [{"text": FOLLOWUP}],
        }
        request = {"configuration": {"returnImmediately": True}, "message": message}
        call(path, correction_message(review, FOLLOWUP), 400)
        for change in ({"contextId": self.coder}, {"botId": "coder-02"}, {"parts": [{"text": "Other task"}]}):
            call(path, {**request, "message": {**message, **change}}, 400)
        self.assertEqual(len(self.store.list_tasks()), 2)
        task = call(path, request)["task"]
        self.assertEqual(task["contextId"], "T-003")
        self.assertEqual(task["status"]["state"], "TASK_STATE_SUBMITTED")
        self.complete(task["id"], "Done")
        self.gitea.get_branch_sha.side_effect = OSError
        status = call("/a2a/tasks/" + task["id"])
        self.assertEqual(status["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(call(path, request)["task"], status)
        call("/a2a/tasks/CMD-0001", status=404)

    def test_http_only_relays_persisted_findings_and_exposes_correction_status(self):
        review = self.review()
        request = correction_message(review, FINDING)
        call = self.http_client()
        card = call("/.well-known/agent-card.json")
        self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "HTTP+JSON")
        self.assertEqual(card["skills"][0]["id"], "request_correction")
        path = "/a2a/message:send"
        for change in (
            {"contextId": self.ready_task("coder-02")},
            {"parts": [{"text": "Different finding"}]},
            {"role": "ROLE_AGENT"},
            {"metadata": {"headSha": "f" * 40}},
        ):
            call(path, {**request, "message": {**request["message"], **change}}, 400)
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)
        task = call(path, request)["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_SUBMITTED")
        self.assertEqual(task["contextId"], self.coder)
        self.assertEqual(call(path, request)["task"]["id"], task["id"])
        self.assertEqual(len(self.store.list_commands(self.coder)), 2)
        self.complete(task["id"], "Updated the branch")
        status = call("/a2a/tasks/" + task["id"])
        self.assertEqual(status["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertNotIn("response_text", status)
        call("/a2a/tasks/" + review["review_command_id"], status=404)

    def test_concurrent_relay_is_idempotent(self):
        review = self.review()
        self.assertEqual(self.gateway.start_review(self.coder, HEAD), review)
        request = correction_message(review, FINDING)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = {reply["task"]["id"] for reply in pool.map(self.gateway.send_message, [request] * 8)}
        self.assertEqual(len(ids), 1)
        self.assertEqual(len(self.store.list_commands(self.coder)), 2)

    def test_recover_after_review_completed_before_relay(self):
        review = self.review()
        reopened = OrchestratorStore(self.store.db_path, REGISTRY)
        coordinator = TaskCoordinator(reopened, Mock(), self.gitea)
        coordinator.reviews.notify = self.notify
        coordinator.recover_on_startup()
        self.gateway.send_message(correction_message(review, FINDING))
        self.assertEqual(len(self.store.list_commands(self.coder)), 2)
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "correcting")

    def test_unresolved_review_waits_for_confirmed_completion(self):
        review = self.gateway.start_review(self.coder, HEAD)
        cid = review["review_command_id"]
        self.store.update_command(cid, delivery_state="delivered", completion_state="unresolved")
        self.gateway.advance(cid)
        self.assertEqual(self.store.review_for_command(cid)["status"], "reviewing")
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)
        self.store.mark_unresolved_for_reconcile(review["reviewer_task_id"])
        self.complete(cid, json.dumps({"decision": "request_correction", "summary": FINDING}))
        self.gateway.advance(cid)
        self.assertEqual(self.store.review_for_command(cid)["status"], "correcting")
        self.assertEqual(len(self.store.list_commands(self.coder)), 2)

    def test_operator_work_supersedes_review(self):
        review = self.review()
        self.store.enqueue_command(self.coder, "followup", "Wait for operator input")
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual([c["kind"] for c in self.store.list_commands(self.coder)], ["assign", "followup"])

    def test_interrupted_review_never_dispatches_partial_findings(self):
        review = self.review()
        cmd = self.store.get_command(review["review_command_id"])
        coordinator = TaskCoordinator(self.store, Mock(), self.gitea)
        coordinator._finalize_settled_command(
            self.store.get_task(review["reviewer_task_id"]), cmd, "interrupted", cmd["response_text"]
        )
        self.gateway.advance(cmd["command_id"])
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")

    def test_stale_head_and_non_coders_are_ineligible(self):
        for task_id in (self.ready_task("reviewer"), self.ready_task("advisor")):
            with self.assertRaises(ValueError):
                self.gateway.start_review(task_id, HEAD)
        with self.assertRaises(ValueError):
            self.gateway.start_review(self.coder, "e" * 40)
        review = self.review()
        self.gitea.get_branch_sha_or_none.return_value = "f" * 40
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)

    def test_ordinary_and_malformed_reviewer_responses_cannot_assign_work(self):
        ordinary = self.ready_task("reviewer")
        command = self.store.list_commands(ordinary)[0]
        with self.assertRaises(KeyError):
            self.gateway.send_message({"message": {"messageId": command["command_id"]}})
        review = self.review()
        self.complete(review["review_command_id"], "Please fix retry.py:5")
        self.gateway.advance(review["review_command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual(len(self.store.list_commands(self.coder)), 1)

    def test_correction_without_new_commit_stops(self):
        review = self.review()
        self.gateway.advance(review["review_command_id"])
        correction = self.store.list_commands(self.coder)[-1]
        self.complete(correction["command_id"], "No change")
        self.gateway.advance(correction["command_id"])
        self.assertEqual(self.store.correction_history(self.coder)[0]["status"], "needs_input")
        self.assertEqual(self.store.active_review_commands(), [])

    def test_limit_escalates_to_human_after_two_corrections(self):
        self.review()
        for new_head in ("c" * 40, "d" * 40):
            review = self.store.correction_history(self.coder)[-1]
            self.complete(
                review["review_command_id"], json.dumps({"decision": "request_correction", "summary": FINDING})
            )
            self.gateway.advance(review["review_command_id"])
            correction = self.store.list_commands(self.coder)[-1]
            self.complete(correction["command_id"], "Fixed")
            self.store.update_task(self.coder, head_sha=new_head)
            self.gitea.get_branch_sha_or_none.return_value = new_head
            self.gateway.advance(correction["command_id"])
        final = self.store.correction_history(self.coder)[-1]
        self.complete(final["review_command_id"], json.dumps({"decision": "request_correction", "summary": FINDING}))
        self.gateway.advance(final["review_command_id"])
        self.assertEqual(len(self.store.list_commands(self.coder)), 3)
        history = self.store.correction_history(self.coder)
        self.assertEqual([r["status"] for r in history], ["revised", "revised", "needs_input"])
        self.assertIn("limit", history[-1]["summary"])
        self.assertEqual(self.store.get_task(final["reviewer_task_id"])["attention_state"], "needs_input")
