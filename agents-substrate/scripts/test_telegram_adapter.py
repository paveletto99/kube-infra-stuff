"""Phase 5A: run the Rust binary and the real command API against a loopback Bot API."""

import json
import pathlib
import subprocess
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from orchestrator.app import OrchestratorApp, make_handler
from orchestrator.store import OrchestratorStore
from orchestrator.tests.test_orchestrator import FakeActorClient, FakeGitea, REGISTRY_PATH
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
            result = [lab.updates.pop(0)]
        elif method == "sendmessage":
            if "CMD-" in body["text"] and not lab.crash.is_set():
                # Block after SQLite accepted /tell, before Telegram received the reply.
                lab.crash.set()
                lab.release.wait(10)
                return
            lab.replies.append(body)
            result = {"message_id": 100 + len(lab.replies), "date": 1700000000,
                      "from": BOT, "chat": CHAT, "text": body["text"]}
        else:
            self.send_error(404)
            return
        raw = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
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
        self.addCleanup(coordinator.shutdown)
        task, _ = self.store.create_task("coder-02", "profile", "Initial", target_repo="orders-api", base_commit="base")
        self.tid = task["task_id"]
        coordinator._run_task_loop(self.tid)
        self.store.update_task(self.tid, pr_number=7, status="needs_input", attention_state="needs_input")
        self.store.record_review("orders-api", 7, "a" * 40, "changes_requested", review_id=17)
        self.webhook = ""
        self.updates, self.polls, self.replies = [], [], []
        self.crash, self.done, self.release = threading.Event(), threading.Event(), threading.Event()
        self.app = OrchestratorApp(self.store, coordinator, git, telegram_credential="test-only")
        self.api = self.serve(make_handler(self.app))
        self.telegram = self.serve(FakeTelegram)
        self.addCleanup(self.release.set)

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

    def test_adapter_authentication_and_scope(self):
        for path, credential, status in (
            ("/api/telegram", "", 403),
            ("/api/telegram", "Bearer other", 403),
            ("/api/tasks/T-001/interrupt", "Bearer test-only", 403),
            ("/api/telegram", "Bearer test-only", 400),
        ):
            conn = HTTPConnection("127.0.0.1", self.api, timeout=3)
            conn.request("POST", path, json.dumps({"action": "stop", "bot_id": BOT_ID, "update_id": 1, "chat_id": 42}),
                         {"Authorization": credential, "Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, status)
            conn.close()
        self.assertEqual(len(self.store.list_commands(self.tid)), 1)


if __name__ == "__main__":
    unittest.main()
