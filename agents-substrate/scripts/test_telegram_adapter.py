"""Run the Rust binary and the real command API against a loopback Bot API."""

import json
import pathlib
import subprocess
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from orchestrator.app import OrchestratorApp, make_handler
from orchestrator.store import OrchestratorStore
from orchestrator.tests.test_orchestrator import FakeActorClient, FakeGitea, REGISTRY_PATH
from orchestrator.tests.test_pr_review import FakePulls, HEAD, NEXT
from orchestrator.worker import TaskCoordinator

CRATE = pathlib.Path(__file__).resolve().parents[1] / "telegram-adapter"
BOT_ID = 101
CHAT = {"type": "private", "id": 42, "first_name": "Operator"}
BOT = {"id": BOT_ID, "is_bot": True, "username": "lab_bot", "first_name": "Lab"}


def update(number, text, sender=42, chat=CHAT, kind="message"):
    return {
        "update_id": number,
        kind: {
            "message_id": number, "date": 1700000000, "chat": chat, "text": text,
            "from": {"id": sender, "first_name": "Test", "is_bot": False},
        },
    }


class FakeTelegram(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        lab = self.server.lab
        method = self.path.rsplit("/", 1)[-1].lower()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if method == "getwebhookinfo":
            result = {"url": lab.webhook, "pending_update_count": 0, "has_custom_certificate": False}
        elif method == "getme":
            result = dict(BOT, can_join_groups=False, can_read_all_group_messages=False,
                          supports_inline_queries=False, has_main_web_app=False)
        elif method == "getupdates":
            lab.polls.append(body)
            if not lab.updates:
                lab.done.set()
                lab.release.wait(10)
                return
            item = lab.updates.pop(0)
            result = [item() if callable(item) else item]
        elif method == "sendmessage":
            if lab.crash_on_receipt and "CMD-" in body["text"] and not lab.crash.is_set():
                # Block after SQLite accepted /tell, before Telegram received the reply.
                lab.crash.set()
                lab.release.wait(10)
                return
            if lab.limit_notice and "Needs input" in body["text"]:
                lab.limit_notice = False
                lab.rate_limited.set()
                self.send_json(429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                                     "parameters": {"retry_after": 1}})
                return
            lab.replies.append(body)
            result = {"message_id": 100 + len(lab.replies), "date": 1700000000,
                      "from": BOT, "chat": CHAT, "text": body["text"]}
        else:
            self.send_error(404)
            return
        self.send_json(200, {"ok": True, "result": result})

    def send_json(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TelegramAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        subprocess.run(["cargo", "build", "--locked", "--target-dir", "target"], cwd=CRATE, check=True)

    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.lab = self
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return server.server_port

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = OrchestratorStore(pathlib.Path(tmp.name) / "lab.db", REGISTRY_PATH)
        self.actor = FakeActorClient()
        git = FakeGitea()
        coordinator = TaskCoordinator(self.store, self.actor, git, poll_interval_s=0.01)
        self.addCleanup(self.stop_workers, coordinator)
        task, _ = self.store.create_task("coder-02", "profile", "Initial", target_repo="orders-api", base_commit="base")
        self.tid = task["task_id"]
        coordinator._run_task_loop(self.tid)
        self.store.update_task(self.tid, pr_number=7, status="needs_input", attention_state="needs_input")
        self.store.record_review("orders-api", 7, "a" * 40, "changes_requested", review_id=17)
        self.webhook = ""
        self.updates, self.polls, self.replies = [], [], []
        self.crash, self.done, self.release = threading.Event(), threading.Event(), threading.Event()
        self.crash_on_receipt = False
        self.limit_notice = False
        self.rate_limited = threading.Event()
        self.app = OrchestratorApp(self.store, coordinator, git, telegram_credential="test-only")
        self.api = self.serve(make_handler(self.app))
        self.telegram = self.serve(FakeTelegram)
        self.addCleanup(self.release.set)

    def stop_workers(self, coordinator):
        coordinator.shutdown()
        for gate in self.actor.block_gate.values():
            gate.set()
        for worker in list(coordinator._active_workers.values()):
            worker.join(timeout=2)

    def wait_for_command(self, command_id, state):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.store.get_command(command_id)["completion_state"] == state:
                return
            time.sleep(0.01)
        self.fail(f"{command_id} did not reach {state}")

    def start_adapter(self):
        process = subprocess.Popen(
            [CRATE / "target/debug/telegram-adapter"],
            env={
                "ORCHESTRATOR_URL": f"http://127.0.0.1:{self.api}",
                "TELEGRAM_TEST_API_URL": f"http://127.0.0.1:{self.telegram}",
                "TELEGRAM_ADAPTER_CREDENTIAL": "test-only",
                "TELEGRAM_BOT_TOKEN": "101:fake-only",
                "TELEGRAM_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "42",
            },
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(process.kill)
        return process

    def test_commands_crash_replay_and_cursor(self):
        self.crash_on_receipt = True
        tell = update(16, "/tell T-001 Also cover zero timeout")
        self.updates = [
            update(10, "/tell T-001 Unauthorized", sender=77),
            update(11, "/tell T-001 Wrong chat", chat=dict(CHAT, id=77)),
            update(12, "/tell T-001 Edited", kind="edited_message"),
            update(13, "/bots"),
            update(14, "/status T-001"),
            update(15, "/tell T-999 Unknown"),
            tell, tell,
        ]
        first = self.start_adapter()
        self.assertTrue(self.crash.wait(8), "adapter did not reach the acceptance checkpoint")
        first.kill()
        first.communicate(timeout=5)
        reopened = OrchestratorStore(self.store.db_path, REGISTRY_PATH)
        cursor = reopened.telegram_cursor(BOT_ID)
        self.assertEqual(cursor["next_offset"], 16)
        command_id = cursor["pending"]["command_id"]
        self.assertEqual(command_id, reopened.list_commands(self.tid)[1]["command_id"])
        self.assertEqual([p["offset"] for p in self.polls], [0, 11, 12, 13, 14, 15, 16])
        self.assertTrue(all(p["limit"] == 1 and p["timeout"] > 0 for p in self.polls))
        self.assertEqual(len(self.replies), 3)
        self.assertTrue(self.replies[0]["text"].startswith("coder-02 · T-001 · needs_input"))
        self.assertIn("PR #7 · changes_requested at aaaaaaaaaaaa · review #17", self.replies[1]["text"])
        self.assertIn("Unknown task", self.replies[2]["text"])

        self.start_adapter()
        self.assertTrue(self.done.wait(8), "adapter did not resume polling after restart")
        self.assertEqual([p["offset"] for p in self.polls[-2:]], [17, 17])
        self.assertEqual(len(self.replies), 4)
        self.assertEqual(self.replies[-1]["text"], f"T-001 · {command_id} · queued")
        self.assertTrue(all(r["chat_id"] == 42 for r in self.replies))
        self.assertEqual(reopened.telegram_cursor(BOT_ID), {"next_offset": 17, "pending": None})
        self.assertEqual(reopened.telegram_reply_task(BOT_ID, 42, 102), self.tid)
        self.assertEqual(reopened.telegram_reply_task(BOT_ID, 42, 104), self.tid)
        self.assertIsNone(reopened.telegram_reply_task(BOT_ID, 43, 104))
        for worker in list(self.app.coordinator._active_workers.values()):
            worker.join(timeout=2)
        _, detail = self.app.handle_get_task(self.tid, sync=False)
        self.assertEqual([c["prompt"] for c in detail["commands"]], ["Initial", "Also cover zero timeout"])
        self.assertEqual(detail["commands"][1]["completion_state"], "completed")
        self.assertEqual([c[1] for c in self.actor.sent_calls].count(command_id), 1)
        self.assertEqual(len(self.actor.sessions), 1)

    def test_existing_webhook_stops_before_polling(self):
        self.webhook = "https://example.invalid/webhook"
        process = self.start_adapter()
        _, stderr = process.communicate(timeout=5)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("webhook registered", stderr)
        self.assertNotIn("fake-only", stderr)
        self.assertEqual(self.polls, [])

    def test_rehearsal_keeps_old_reply_target_and_delivers_queued_notifications(self):
        self.store.telegram_inbox(BOT_ID, 42)
        self.store.update_task(self.tid, attention_state="none")
        self.store.update_task(self.tid, status="needs_input", attention_state="needs_input")
        self.limit_notice = True
        first = self.start_adapter()
        self.assertTrue(self.rate_limited.wait(8))
        self.assertTrue(self.done.wait(8), "notification failure blocked intake")
        first.kill()
        first.communicate(timeout=5)
        self.assertIsNotNone(self.store.telegram_inbox(BOT_ID, 42)["notification"])
        self.assertEqual(self.store.list_commands(self.tid)[0]["completion_state"], "completed")

        self.store.update_task(self.tid, status="idle", attention_state="none")
        self.done.clear()
        # Rate limits are also enforced by Telegram itself; the fake allows sends after restart.
        def reply_to_notice():
            reply = update(23, "Answer for the original task")
            reply["message"]["reply_to_message"] = {
                "message_id": 101, "date": 1700000000, "from": BOT, "chat": CHAT, "text": "Needs input",
            }
            return reply
        self.updates = [
            update(20, "/new coder-02 orders-api T-002: Add timeout handling"),
            update(21, "/ask advisor Explain the trade-off"),
            update(22, "/ask advisor And alternatives?"),
            reply_to_notice,
            update(24, "Which bot?"),
        ]
        self.start_adapter()
        self.assertTrue(self.done.wait(8))
        self.assertIn("Needs input", self.replies[0]["text"])
        self.assertEqual(self.store.telegram_reply_task(BOT_ID, 42, 101), self.tid)
        self.assertIsNone(self.store.telegram_inbox(BOT_ID, 42)["notification"])
        self.assertEqual(self.store.get_task("T-002")["exercise_id"], "T-002")
        self.assertEqual([c["prompt"] for c in self.store.list_commands("T-003")],
                         ["Explain the trade-off", "And alternatives?"])
        self.assertEqual(self.store.list_commands(self.tid)[-1]["prompt"], "Answer for the original task")
        self.assertIn("Targets:", self.replies[-1]["text"])

    def test_confirmed_stop_replay_leaves_later_turn_running(self):
        coordinator = self.app.coordinator
        actor_name = self.store.get_task(self.tid)["actor_name"]
        self.actor.block_gate[actor_name] = threading.Event()
        running = self.store.enqueue_command(self.tid, "followup", "First long turn")
        coordinator.notify_task(self.tid)
        self.wait_for_command(running["command_id"], "running")
        confirmation = None
        later = None

        def confirm():
            nonlocal confirmation
            code = self.replies[-1]["text"].split("/confirm ")[1].split()[0]
            confirmation = update(31, f"/confirm {code}")
            return confirmation

        def issue_replay():
            nonlocal later
            self.wait_for_command(running["command_id"], "interrupted")
            later = self.store.enqueue_command(self.tid, "followup", "Later long turn")
            coordinator.notify_task(self.tid)
            self.wait_for_command(later["command_id"], "running")
            return confirmation

        self.updates = [update(30, "/stop T-001"), confirm, issue_replay]
        self.start_adapter()
        self.assertTrue(self.done.wait(8))
        commands = self.store.list_commands(self.tid)
        stop = [cmd for cmd in commands if cmd["kind"] == "interrupt"]
        self.assertEqual(len(stop), 1)
        self.assertEqual(stop[0]["interrupt_target_id"], running["command_id"])
        self.assertEqual(self.actor.interrupted, [actor_name])
        self.assertEqual(self.store.get_command(later["command_id"])["completion_state"], "running")
        self.assertEqual([p["offset"] for p in self.polls], [0, 31, 32, 32])

    def test_correction_appears_in_dashboard_and_current_pr_ready_reaches_telegram(self):
        git = FakePulls()
        self.app.gitea = self.app.inbox.git = git
        self.app.coordinator.gitea_client = git
        self.app.inbox.notify = lambda _: None
        task, first = self.store.create_task(
            "coder-07", "profile", "Pagination", target_repo="orders-api", base_commit="0" * 40,
            exercise_id="T-003",
        )
        task_id = task["task_id"]
        self.app.coordinator._run_task_loop(task_id)
        # Keep this test's PR separate from the historical status fixture.
        git.create_pull("orders-api", task["branch"], "Pagination", "")
        git.pulls[0]["number"] = 8
        self.app.inbox.publish(task_id, HEAD, "T-003")
        self.app.inbox.record_checks(task_id, HEAD, "failed", "Acceptance: exact multiples failed")
        self.app.inbox.sync()
        before = self.store.pr_history(task_id)[0]
        self.store.update_command(
            before["review_command_id"], delivery_state="delivered", completion_state="completed",
            response_text=json.dumps({"summary": "Boundary error", "comments": []}),
        )
        self.app.inbox.sync()
        self.assertEqual(self.store.pr_history(task_id)[0]["status"], "changes_requested")

        def check_corrected_head():
            correction = self.store.list_commands(task_id)[1]
            self.wait_for_command(correction["command_id"], "completed")
            self.app.inbox.sync()
            self.app.inbox.record_checks(task_id, NEXT, "passed", "Acceptance: exact multiples passed")
            self.app.inbox.sync()
            after = self.store.pr_history(task_id)[-1]
            self.store.update_command(
                after["review_command_id"], delivery_state="delivered", completion_state="completed",
                response_text=json.dumps({"summary": "Fixed", "comments": []}),
            )
            self.app.inbox.sync()
            return update(41, f"/status {task_id}")

        # The test supplies the corrected push and independent evidence; an actor is never
        # asked to run or modify code during this loopback check.
        git.head = git.pulls[0]["head"]["sha"] = NEXT
        correction = update(40, f"/tell {task_id} Fix exact multiples")
        self.updates = [correction, check_corrected_head, correction]
        self.start_adapter()
        self.assertTrue(self.done.wait(8))
        _, detail = self.app.handle_get_task(task_id, sync=False)
        self.assertEqual([c["prompt"] for c in detail["commands"]], [first["prompt"], "Fix exact multiples"])
        self.assertEqual(detail["task"]["opencode_session_id"], f"ses_{task['actor_name']}")
        self.assertEqual([r["commit_id"] for r in git.reviews], [HEAD, NEXT])
        self.assertIn({"name": "ready-for-human"}, git.pulls[0]["labels"])
        self.assertEqual(sum(f"PR #8 ready for human review · {NEXT}" in r["text"] for r in self.replies), 1)

    def test_adapter_authentication_and_scope(self):
        for path, credential, status in (
            ("/api/telegram", "", 403),
            ("/api/telegram", "Bearer other", 403),
            ("/api/tasks/T-001/interrupt", "Bearer test-only", 403),
            ("/api/telegram", "Bearer test-only", 400),
        ):
            conn = HTTPConnection("127.0.0.1", self.api, timeout=3)
            conn.request("POST", path, json.dumps({"action": "merge", "bot_id": BOT_ID, "update_id": 1, "chat_id": 42}),
                         {"Authorization": credential, "Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, status)
            conn.close()
        self.assertEqual(len(self.store.list_commands(self.tid)), 1)


if __name__ == "__main__":
    unittest.main()
