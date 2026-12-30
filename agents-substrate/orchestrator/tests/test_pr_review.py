"""Phase 4: exercise mapping, publication recovery and commit-specific Gitea reviews."""

import hashlib
import hmac
import json
import pathlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from orchestrator.app import OrchestratorApp
from orchestrator.pr_review import PullRequestInbox
from orchestrator.store import OrchestratorStore
from orchestrator.substrate_client import GiteaClient
from orchestrator.tests.test_orchestrator import FakeActorClient
from orchestrator.worker import TaskCoordinator

REGISTRY = (
    pathlib.Path(__file__).resolve().parents[2]
    / "repos/bot-profiles/registry/bots.yaml"
)
BASE, HEAD, NEXT = "0" * 40, "a" * 40, "b" * 40
DIFF = """diff --git a/orders_api/pagination.py b/orders_api/pagination.py
--- a/orders_api/pagination.py
+++ b/orders_api/pagination.py
@@ -1 +1 @@
-pass
+has_next = end <= total
"""


class FakePulls(GiteaClient):
    def __init__(self):
        super().__init__()
        self.head = HEAD
        self.diff = DIFF
        self.pulls = []
        self.reviews = []
        self.lost_create = False
        self.lost_review = False

    def get_branch_sha(self, repo, branch="main"):
        return BASE if branch == "main" else self.head

    def get_review_diff(self, repo, base, head):
        return self.diff

    def matching_pulls(self, repo, branch):
        return self.pulls

    def create_pull(self, repo, branch, title, body):
        info = {"full_name": f"{self.org}/{repo}"}
        pr = {
            "number": 7,
            "state": "open",
            "base": {"ref": "main", "repo": info},
            "head": {"ref": branch, "sha": self.head, "repo": info},
            "labels": [],
            "merge_base": BASE,
        }
        self.pulls.append(pr)
        if self.lost_create:
            raise TimeoutError
        return pr

    def get_pull(self, repo, number):
        return self.pulls[0]

    def list_pull_reviews(self, repo, number):
        return self.reviews

    def post_pull_review(self, repo, number, body):
        row = dict(body, id=17 + len(self.reviews), state=body["event"])
        self.reviews.append(row)
        if self.lost_review:
            raise TimeoutError
        return row

    def set_ready_label(self, repo, number, ready):
        self.pulls[0]["labels"] = [{"name": "ready-for-human"}] if ready else []


class PullRequestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = pathlib.Path(tmp.name) / "lab.db"
        self.git = FakePulls()
        self.notify = Mock()
        self.reopen()
        task, cmd = self.store.create_task(
            "coder-01", BASE, "Pagination", target_repo="orders-api", base_commit=BASE
        )
        self.tid = task["task_id"]
        self.complete(cmd["command_id"], "Done")
        self.store.update_task(
            self.tid,
            status="ready_for_review",
            head_sha=HEAD,
            opencode_session_id="original",
        )

    def reopen(self):
        self.store = OrchestratorStore(self.db, REGISTRY)
        self.inbox = PullRequestInbox(
            self.store, self.git, self.notify, webhook_secret=b"test", operators={42}
        )

    def complete(self, command_id, response):
        self.store.update_command(
            command_id,
            completion_state="completed",
            delivery_state="delivered",
            response_text=response,
        )

    def publish(self):
        return self.inbox.publish(self.tid, HEAD, "T-003")

    def test_publication_replay_and_crash_recovery(self):
        self.inbox.sync()
        self.assertFalse(self.git.pulls)
        self.git.lost_create = True
        with self.assertRaises(TimeoutError):
            self.publish()
        self.reopen()
        self.inbox.sync()
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = list(pool.map(lambda _: self.publish(), range(6)))
        self.assertEqual({t["pr_number"] for t in tasks}, {7})
        self.assertEqual(len(self.git.pulls), 1)
        self.assertEqual(self.store.get_task(self.tid)["exercise_id"], "T-003")
        self.assertEqual(
            self.store.pr_history(self.tid)[0]["status"], "awaiting_checks"
        )

    def test_scope_and_sha_checks_precede_creation(self):
        for head, exercise in ((NEXT, "T-003"), (HEAD, ""), (HEAD, "T-006")):
            with self.assertRaises(ValueError):
                self.inbox.publish(self.tid, head, exercise)
        self.git.diff += "diff --git a/other.py b/other.py\n"
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse(self.git.pulls)

    def test_mention_survives_lost_creation_and_failed_recovery_lookup(self):
        self.git.lost_create = True
        with self.assertRaises(TimeoutError):
            self.publish()
        self.store.save_gitea_delivery("one", "orders-api", "issue_comment", 7, 11, "@coder-01 Fix pagination")
        self.store.save_gitea_delivery("other", "orders-api", "issue_comment", 9, 12, "@coder-02 Unrelated")
        with patch.object(self.git, "matching_pulls", side_effect=TimeoutError):
            self.inbox.sync()
        pending = self.store.pending_gitea_deliveries()
        self.assertEqual([d["delivery_id"] for d in pending], ["one"])
        self.reopen()
        self.inbox.sync()
        self.store.save_gitea_delivery("replay", "orders-api", "issue_comment", 7, 11, "@coder-01 Fix pagination")
        self.inbox.sync()
        self.assertFalse(self.store.pending_gitea_deliveries())
        self.assertEqual([c["prompt"] for c in self.store.list_commands(self.tid)],
                         ["Pagination", "@coder-01 Fix pagination"])
        self.assertEqual(len(self.git.pulls), 1)

    def test_reject_ambiguous_and_closed_pr(self):
        self.git.create_pull("orders-api", "task/t-001/coder-01", "", "")
        self.git.pulls[0]["state"] = "closed"
        with self.assertRaises(ValueError):
            self.publish()
        self.git.pulls[0]["state"] = "open"
        self.git.pulls.append(self.git.pulls[0])
        with self.assertRaises(ValueError):
            self.publish()
        self.assertIsNone(self.store.get_task(self.tid)["pr_number"])

    def test_closed_pr_with_deleted_branch_retains_history_and_reopens(self):
        task = self.publish()
        pr = self.git.pulls[0]
        pr["state"] = "closed"
        pr["head"].update(ref="refs/pull/7/head", label=task["branch"])
        pr["labels"] = [{"name": "ready-for-human"}]
        history = self.store.pr_history(self.tid)
        self.inbox.sync()
        self.reopen()
        self.inbox.sync()
        closed = self.store.get_task(self.tid)
        self.assertEqual(
            (closed["status"], closed["attention_state"]), ("closed", "none")
        )
        self.assertIsNone(closed["pr_error"])
        self.assertEqual(self.store.pr_history(self.tid), history)
        self.assertTrue(pr["labels"])
        self.notify.assert_not_called()
        with patch.object(self.git, "_pages", return_value=[pr]):
            self.assertEqual(
                GiteaClient.matching_pulls(self.git, "orders-api", task["branch"]), [pr]
            )
        pr["state"] = "open"
        pr["head"]["ref"] = task["branch"]
        self.inbox.sync()
        self.assertEqual(self.store.get_task(self.tid)["status"], "ready_for_review")
        self.assertFalse(pr["labels"])

    def test_archive_ref_requires_matching_closed_pr_branch_and_number(self):
        task = self.publish()
        pr = self.git.pulls[0]
        for state, ref, label in (
            ("open", "refs/pull/7/head", task["branch"]),
            ("closed", "refs/pull/8/head", task["branch"]),
            ("closed", "refs/pull/7/head", "task/t-999/coder-01"),
        ):
            with self.subTest(state=state, ref=ref, label=label):
                pr["state"] = state
                pr["head"].update(ref=ref, label=label)
                self.inbox.sync()
                self.assertIn(
                    "no longer matches", self.store.get_task(self.tid)["pr_error"]
                )

    def test_closed_pr_does_not_override_unresolved_delivery(self):
        self.publish()
        self.store.update_task(
            self.tid, status="unresolved", attention_state="unresolved_delivery"
        )
        self.git.pulls[0]["state"] = "closed"
        self.inbox.sync()
        task = self.store.get_task(self.tid)
        self.assertEqual(
            (task["status"], task["attention_state"]),
            ("unresolved", "unresolved_delivery"),
        )

    def test_auto_publish_only_newly_completed_mapped_tasks(self):
        coordinator = TaskCoordinator(self.store, Mock(), self.git)
        coordinator.auto_publish = True
        task, cmd = self.store.create_task(
            "coder-02",
            BASE,
            "Pagination",
            target_repo="orders-api",
            base_commit=BASE,
            exercise_id="T-003",
        )
        self.store.update_task(task["task_id"], opencode_session_id="second")
        coordinator._finalize_settled_command(task, cmd, "succeeded", "Done")
        self.inbox.sync()
        self.assertEqual([p["head"]["ref"] for p in self.git.pulls], [task["branch"]])
        self.git.pulls[0].update(merged=True, state="closed")
        self.git.pulls[0]["head"].update(ref="refs/pull/7/head", label=task["branch"])
        self.inbox.sync()
        self.assertEqual(self.store.get_task(task["task_id"])["status"], "merged")
        self.assertTrue(
            next(b for b in self.store.list_bots() if b["bot_id"] == "coder-02")[
                "available_for_delegation"
            ]
        )

    def test_signed_out_of_order_push_uses_current_head(self):
        self.publish()
        self.git.head = self.git.pulls[0]["head"]["sha"] = NEXT
        for delivery, head in (("new", NEXT), ("old", HEAD), ("new", NEXT)):
            raw = json.dumps(
                {"repository": {"full_name": "opencode-lab/orders-api"}, "after": head}
            ).encode()
            self.inbox.receive(
                delivery,
                "push",
                hmac.new(b"test", raw, hashlib.sha256).hexdigest(),
                raw,
            )
        self.assertEqual(len(self.store.pending_gitea_deliveries()), 2)
        self.reopen()
        self.inbox.sync()
        self.assertEqual(self.store.pending_gitea_deliveries(), [])
        self.assertEqual(
            [r["head_sha"] for r in self.store.pr_history(self.tid)], [HEAD, NEXT]
        )

    def review(self, status="passed", head=HEAD):
        self.inbox.record_checks(self.tid, head, status, "Unit and acceptance checks")
        self.inbox.sync()
        return self.store.pr_history(self.tid)[-1]["review_command_id"]

    def test_timeout_restart_reuses_reviewer_and_releases_slot(self):
        self.publish()
        cid = self.review()
        reviewer = self.store.get_command(cid)["task_id"]
        actor = FakeActorClient()
        session = "ses_" + self.store.get_task(reviewer)["actor_name"]
        actor.replies[session] = json.dumps({"summary": "OK", "comments": []})
        coordinator = TaskCoordinator(self.store, actor, self.git, turn_timeout_s=0)
        coordinator._run_task_loop(reviewer)
        self.inbox.sync()
        self.assertEqual(self.store.pr_history(self.tid)[0]["status"], "reviewing")
        self.assertEqual(self.store.get_command(cid)["completion_state"], "unresolved")
        self.assertFalse(self.git.reviews)
        # Persist the terminal state written by the previous inbox on a timeout.
        self.store.record_review("orders-api", 7, HEAD, "needs_input", "Check the reviewer turn.")
        self.reopen()
        self.assertEqual(self.store.reconcile_after_restart(), [reviewer])
        TaskCoordinator(self.store, actor, self.git)._run_task_loop(reviewer)
        self.inbox.sync()
        self.assertEqual(len(actor.sent_calls), 1)
        self.assertEqual(self.store.pr_history(self.tid)[0]["status"], "ready")
        self.git.head = self.git.pulls[0]["head"]["sha"] = NEXT
        self.inbox.sync()
        new_command = self.review(head=NEXT)
        self.assertTrue(new_command)
        self.assertNotEqual(cid, new_command)

    def test_late_superseded_review_gets_one_automatic_poll_without_posting(self):
        self.publish()
        cid = self.review()
        reviewer = self.store.get_command(cid)["task_id"]
        actor = FakeActorClient()
        coordinator = TaskCoordinator(self.store, actor, self.git, turn_timeout_s=0)
        with patch("orchestrator.store.utc_now", return_value="2020-01-01T00:00:00+00:00"):
            coordinator._run_task_loop(reviewer)
        self.git.head = self.git.pulls[0]["head"]["sha"] = NEXT
        self.notify.reset_mock()
        self.inbox.sync()
        self.notify.assert_called_once_with(reviewer)
        self.assertIsNone(self.review(head=NEXT))
        with patch("orchestrator.store.utc_now", return_value="2020-01-01T00:00:00+00:00"):
            coordinator._run_task_loop(reviewer)
        self.inbox.sync()
        self.notify.assert_called_once_with(reviewer)
        self.assertEqual(self.store.get_command(cid)["completion_state"], "unresolved")
        self.assertEqual(self.store.mark_unresolved_for_reconcile(reviewer), 1)
        coordinator.turn_timeout_s = 1
        coordinator._run_task_loop(reviewer)
        self.inbox.sync()
        self.assertEqual(len(actor.sent_calls), 1)
        self.assertFalse(self.git.reviews)
        old, current = self.store.pr_history(self.tid)
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(current["status"], "reviewing")
        self.assertNotEqual(current["review_command_id"], cid)

    def test_uncertain_reviewer_delivery_requires_explicit_reconciliation(self):
        self.publish()
        cid = self.review()
        reviewer = self.store.get_command(cid)["task_id"]
        with patch("orchestrator.store.utc_now", return_value="2020-01-01T00:00:00+00:00"):
            self.store.update_command(cid, delivery_state="unresolved", completion_state="unresolved")
            self.store.record_review("orders-api", 7, HEAD, "needs_input")
        self.reopen()
        self.assertEqual(self.store.reconcile_after_restart(), [])
        self.inbox.sync()
        self.assertEqual(self.store.get_command(cid)["delivery_state"], "unresolved")
        self.assertEqual(self.store.mark_unresolved_for_reconcile(reviewer), 1)
        self.assertEqual(self.store.get_command(cid)["delivery_state"], "uncertain")
        self.assertEqual(self.store.pr_history(self.tid)[0]["status"], "reviewing")

    def test_health_includes_only_open_pending_revisions(self):
        app = OrchestratorApp(self.store, TaskCoordinator(self.store, Mock(), self.git), self.git)
        with patch.object(self.git, "is_healthy", return_value=True):
            self.assertIsNone(app.handle_get_healthz()[1]["oldest_pending_review_seconds"])
            with patch("orchestrator.store.utc_now", return_value="2020-01-01T00:00:00+00:00"):
                self.publish()
            health = app.handle_get_healthz()[1]
            self.assertEqual(health["review_queue_depth"], 0)
            self.assertGreater(health["oldest_pending_review_seconds"], 3600)
            self.inbox.record_checks(self.tid, HEAD, "passed", "OK")
            self.assertEqual(app.handle_get_healthz()[1]["review_queue_depth"], 1)
            self.git.pulls[0]["state"] = "closed"
            self.inbox.sync()
            health = app.handle_get_healthz()[1]
            self.assertEqual(health["review_queue_depth"], 0)
            self.assertIsNone(health["oldest_pending_review_seconds"])

    def test_comment_only_review_and_lost_response(self):
        self.publish()
        cmd = self.review()
        self.assertEqual(self.store.correction_history(self.tid), [])
        self.complete(cmd, json.dumps({"summary": "Looks good", "comments": []}))
        self.git.lost_review = True
        self.inbox.sync()
        self.reopen()
        self.inbox.sync()
        self.assertEqual(len(self.git.reviews), 1)
        review = self.git.reviews[0]
        self.assertEqual((review["event"], review["commit_id"]), ("COMMENT", HEAD))
        self.assertTrue(self.git.pulls[0]["labels"])
        self.assertEqual(self.store.pr_history(self.tid)[0]["review_id"], 17)
        self.assertEqual(len(self.store.list_commands(self.tid)), 1)

    def test_pr_ready_notification_uses_verified_head_and_is_not_requeued(self):
        self.store.telegram_inbox(10, 42)
        self.publish()
        cmd = self.review()
        self.complete(cmd, json.dumps({"summary": "Looks good", "comments": []}))
        with patch.object(self.git, "set_ready_label", side_effect=TimeoutError):
            self.inbox.sync()
        self.assertIsNone(self.store.telegram_inbox(10, 42)["notification"])
        self.reopen()
        self.inbox.sync()
        notice = self.store.telegram_inbox(10, 42)["notification"]
        self.assertIn(f"PR #7 ready for human review · {HEAD}", notice["reply"])
        self.store.acknowledge_telegram_notification(10, 42, notice["id"], 900)
        self.inbox.sync()
        self.assertIsNone(self.store.telegram_inbox(10, 42)["notification"])
        self.assertEqual(self.store.telegram_reply_task(10, 42, 900), self.tid)

    def test_review_and_label_events_cannot_authorize_coder_work(self):
        self.publish()
        raw = json.dumps(
            {
                "repository": {"full_name": "opencode-lab/orders-api"},
                "pull_request": {"number": 7},
                "action": "created",
                "comment": {
                    "id": 123,
                    "body": "@coder-01 Try again",
                    "user": {"id": 42},
                },
                "sender": {"id": 42},
            }
        ).encode()
        for event in (
            "pull_request_review_comment",
            "pull_request_label",
            "pull_request_review_rejected",
        ):
            self.inbox.receive(
                event, event, hmac.new(b"test", raw, hashlib.sha256).hexdigest(), raw
            )
        self.inbox.sync()
        self.assertEqual(len(self.store.list_commands(self.tid)), 1)

    def test_unresolved_gitea_review_and_dismissal_block_readiness(self):
        self.publish()
        cmd = self.review()
        self.complete(cmd, json.dumps({"summary": "OK", "comments": []}))
        self.inbox.sync()
        self.assertTrue(self.git.pulls[0]["labels"])
        self.git.reviews.append(
            {"commit_id": HEAD, "state": "REQUEST_CHANGES", "id": 40}
        )
        self.inbox.sync()
        self.assertFalse(self.git.pulls[0]["labels"])
        self.git.reviews[-1]["dismissed"] = True
        self.inbox.sync()
        self.assertTrue(self.git.pulls[0]["labels"])
        self.git.reviews[0]["dismissed"] = True
        self.inbox.sync()
        self.assertFalse(self.git.pulls[0]["labels"])

    def test_failed_checks_never_earn_ready_even_with_empty_review(self):
        self.publish()
        cmd = self.review("failed")
        self.complete(cmd, json.dumps({"summary": "OK", "comments": []}))
        self.inbox.sync()
        self.assertFalse(self.git.pulls[0]["labels"])
        self.assertEqual(
            self.store.pr_history(self.tid)[0]["status"], "changes_requested"
        )

    def test_dashboard_does_not_wake_a_finished_pr_reviewer(self):
        self.publish()
        cmd = self.review()
        reviewer = self.store.get_command(cmd)["task_id"]
        self.store.update_task(reviewer, opencode_session_id="finished", status="idle")
        self.complete(cmd, json.dumps({"summary": "OK", "comments": []}))
        actor = Mock()
        app = OrchestratorApp(
            self.store, TaskCoordinator(self.store, actor, self.git), self.git
        )
        self.assertEqual(app.handle_get_task(reviewer)[0], 200)
        actor.list_session_messages.assert_not_called()

    def test_new_head_supersedes_review_and_clears_ready(self):
        self.publish()
        cmd = self.review()
        self.complete(cmd, json.dumps({"summary": "OK", "comments": []}))
        self.git.head = self.git.pulls[0]["head"]["sha"] = NEXT
        self.git.pulls[0]["labels"] = [{"name": "ready-for-human"}]
        self.inbox.sync()
        self.assertFalse(self.git.pulls[0]["labels"])
        self.assertFalse(self.git.reviews)
        self.assertEqual(
            [r["status"] for r in self.store.pr_history(self.tid)],
            ["superseded", "awaiting_checks"],
        )
        with self.assertRaises(ValueError):
            self.review()
        new = self.review("failed", NEXT)
        self.assertNotEqual(cmd, new)
        comment = {
            "path": "orders_api/pagination.py",
            "new_position": 1,
            "body": "Use < for exact multiples.",
        }
        self.complete(
            new, json.dumps({"summary": "Boundary defect", "comments": [comment]})
        )
        self.inbox.sync()
        self.assertEqual(self.git.reviews[0]["comments"], [comment])
        self.assertFalse(self.git.pulls[0]["labels"])
        self.assertEqual(
            self.store.pr_history(self.tid)[-1]["status"], "changes_requested"
        )

    def test_signed_human_mention_routes_once_after_restart(self):
        self.publish()
        cmd = self.review()
        self.complete(cmd, json.dumps({"summary": "OK", "comments": []}))
        self.inbox.sync()
        self.assertTrue(self.git.pulls[0]["labels"])
        payload = {
            "repository": {"full_name": "opencode-lab/orders-api"},
            "action": "created",
            "issue": {"number": 7, "pull_request": {"url": "local"}},
            "comment": {
                "id": 3,
                "body": "@coder-01 Fix the boundary",
                "user": {"id": 42},
            },
            "sender": {"id": 42},
        }

        def send(delivery, valid=True):
            raw = json.dumps(payload).encode()
            signature = hmac.new(b"test", raw, hashlib.sha256).hexdigest()
            self.inbox.receive(
                delivery, "issue_comment", signature if valid else "bad", raw
            )

        with self.assertRaises(PermissionError):
            send("one", False)
        payload["sender"]["id"] = 5
        send("bot")
        self.inbox.sync()
        self.assertEqual(len(self.store.list_commands(self.tid)), 1)
        payload["sender"]["id"] = 42
        send("one")
        send("one")
        send("two")
        self.reopen()
        self.inbox.sync()
        self.inbox.sync()
        commands = self.store.list_commands(self.tid)
        self.assertEqual(len(commands), 2)
        self.assertIn("Fix the boundary", commands[1]["prompt"])
        self.assertEqual(
            self.store.get_task(self.tid)["opencode_session_id"], "original"
        )
        self.assertEqual(self.store.correction_history(self.tid), [])
        self.assertFalse(self.git.pulls[0]["labels"])
        self.assertEqual(
            self.store.pr_history(self.tid)[0]["status"], "changes_requested"
        )
