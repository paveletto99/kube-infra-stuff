"""Telegram cursor, pending reply and command consistency across SQLite reopens."""

import pathlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

from orchestrator.store import OrchestratorStore
from orchestrator.telegram import telegram_request
from orchestrator.tests.test_orchestrator import FakeGitea

REGISTRY = pathlib.Path(__file__).resolve().parents[2] / "repos/bot-profiles/registry/bots.yaml"


class TelegramStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "lab.db"
        self.store = OrchestratorStore(self.path, REGISTRY)
        self.notify = Mock()
        task, _ = self.store.create_task("advisor", "profile", "Initial")
        self.tell = dict(bot_id=17, update_id=50, chat_id=42, action="tell",
                         task_id=task["task_id"], prompt="Continue")
        self.ack = dict(bot_id=17, update_id=50, chat_id=42, action="ack", message_id=123)

    def request(self, body):
        return telegram_request(self.store, self.notify, body, FakeGitea())

    def operator_action(self, number, action, **fields):
        return self.request(dict(bot_id=17, chat_id=42, update_id=number, action=action, **fields))

    def reply_and_ack(self, number, action, **fields):
        response = self.operator_action(number, action, **fields)["pending"]
        self.operator_action(number, "ack", message_id=number + 1000)
        return response

    def test_concurrent_delivery_and_replay_after_ack(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            received = list(pool.map(self.request, [self.tell] * 8))
        self.assertEqual({r["pending"]["command_id"] for r in received}, {"CMD-0002"})
        self.assertEqual({r["next_offset"] for r in received}, {0})
        self.assertEqual(self.store.get_command("CMD-0002")["idempotency_key"], "telegram:17:50")
        self.store = OrchestratorStore(self.path, REGISTRY)
        self.assertEqual(self.request(self.tell), received[0])
        self.assertEqual(self.request(self.ack), {"next_offset": 51, "pending": None})
        self.assertEqual(self.request(self.tell)["command_id"], "CMD-0002")
        self.assertEqual(len(self.store.list_commands("T-001")), 2)
        self.store.create_task("advisor", "profile", "Reassigned")
        self.assertEqual(self.store.telegram_reply_task(17, 42, 123), "T-001")
        self.assertIsNone(self.store.telegram_reply_task(18, 42, 123))
        self.assertEqual(self.request(dict(self.tell, bot_id=18))["pending"]["command_id"], "CMD-0004")

    def test_failed_commit_leaves_no_command_or_cursor(self):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("""CREATE TRIGGER fail_reply BEFORE UPDATE OF reply ON telegram_cursors
                              BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.request(self.tell)
        self.notify.assert_not_called()
        self.assertEqual(self.store.telegram_cursor(17), {"next_offset": 0, "pending": None})
        self.assertEqual(len(self.store.list_commands("T-001")), 1)

    def test_wrong_ack_or_later_update_cannot_skip_a_pending_reply(self):
        pending = self.request(self.tell)
        for changed in ({"chat_id": 43}, {"bot_id": 18}, {"update_id": 51}, {"message_id": 0}):
            with self.assertRaises(ValueError):
                self.request({**self.ack, **changed})
        self.assertEqual(self.request(dict(action="ignore", bot_id=17, update_id=51)), pending)
        self.assertEqual(self.request(self.ack)["next_offset"], 51)
        self.request(dict(self.tell, update_id=51))
        self.assertEqual(self.request(self.ack)["pending"]["update_id"], 51)
        with self.assertRaises(sqlite3.IntegrityError):
            self.request(dict(self.ack, update_id=51))
        self.assertEqual(self.store.telegram_cursor(17)["next_offset"], 51)

    def test_invalid_input_and_closed_tasks_never_start_work(self):
        for changed in ({"update_id": True}, {"chat_id": -1}, {"bot_id": 0}, {"prompt": " "},
                        {"prompt": "x" * 4097}, {"task_id": "advisor"}, {"mode": "interrupt_and_send"}):
            with self.assertRaises(ValueError):
                self.request({**self.tell, **changed})
        with self.assertRaises(ValueError):
            self.store.enqueue_command("T-001", "followup", "Other", "telegram:17:50")
        self.store.update_task("T-001", status="closed")
        self.assertIn("closed", self.request(self.tell)["pending"]["reply"])
        self.assertEqual(len(self.store.list_commands("T-001")), 1)
        self.notify.assert_not_called()

    def test_new_and_ask_use_pinned_assignments_and_deduplicate(self):
        self.store.telegram_inbox(17, 42)
        bad = self.reply_and_ack(1, "new", coder="coder-04", repo="other", prompt="No")
        self.assertIn("Unknown repository alias", bad["reply"])
        new = dict(coder="coder-04", repo="orders-api", prompt="T-002: Add timeout handling")
        receipt = self.reply_and_ack(2, "new", **new)
        self.assertEqual(self.operator_action(2, "new", **new)["command_id"], receipt["command_id"])
        task = self.store.get_task("T-002")
        self.assertEqual((task["exercise_id"], task["base_commit"], task["profile_commit"]),
                         ("T-002", "base0000", "prof0000"))
        self.assertIn("Assigned TASKS.md exercise: T-002.", self.store.get_command(receipt["command_id"])["prompt"])
        self.assertIn("unfinished", self.reply_and_ack(3, "new", **new)["reply"])
        first = self.reply_and_ack(4, "ask", prompt="How does it work?")
        self.store = OrchestratorStore(self.path, REGISTRY)
        second = self.reply_and_ack(5, "ask", prompt="And the trade-off?")
        chat = self.store.get_task("T-003")
        self.assertIsNone(chat["target_repo"])
        self.assertIsNone(chat["branch"])
        self.assertEqual([c["command_id"] for c in self.store.list_commands("T-003")],
                         [first["command_id"], second["command_id"]])

    def test_stop_confirmation_expires_and_cannot_stop_a_later_turn(self):
        self.store.update_command("CMD-0001", delivery_state="delivered", completion_state="running")
        prompt = self.reply_and_ack(1, "stop", task_id="T-001")["reply"]
        code = prompt.split("/confirm ")[1].split()[0]
        self.assertIn("CMD-0001", prompt)
        self.assertEqual(len(self.store.list_commands("T-001")), 1)
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute("UPDATE telegram_stop_confirmations SET expires_at=0")
        self.assertIn("No matching", self.reply_and_ack(2, "confirm", code=code)["reply"])
        prompt = self.reply_and_ack(3, "stop", task_id="T-001")["reply"]
        code = prompt.split("/confirm ")[1].split()[0]
        self.store = OrchestratorStore(self.path, REGISTRY)
        confirmed = self.reply_and_ack(4, "confirm", code=code)
        stop = self.store.get_command(confirmed["command_id"])
        self.assertEqual(stop["interrupt_target_id"], "CMD-0001")
        self.store.update_command("CMD-0001", completion_state="interrupted")
        later = self.store.enqueue_command("T-001", "followup", "Later")
        self.store.update_command(later["command_id"], delivery_state="delivered", completion_state="running")
        self.assertEqual(self.operator_action(4, "confirm", code=code)["command_id"], stop["command_id"])
        self.assertIn("No matching", self.reply_and_ack(5, "confirm", code=code)["reply"])
        self.assertIsNone(self.store.claim_interrupt(later["command_id"]))
        next_prompt = self.reply_and_ack(6, "stop", task_id="T-001")["reply"]
        self.store.update_command(later["command_id"], completion_state="completed")
        stale = next_prompt.split("/confirm ")[1].split()[0]
        self.assertIn("turn ended", self.reply_and_ack(7, "confirm", code=stale)["reply"])

    def test_retry_notification_and_reply_to_original_task_after_reassignment(self):
        self.assertIsNone(self.store.telegram_inbox(17, 42)["notification"])
        with self.assertRaises(PermissionError):
            self.store.telegram_inbox(17, 43)
        self.store.update_task("T-001", status="needs_input", attention_state="needs_input")
        self.store.update_task("T-001", status="needs_input", attention_state="needs_input")
        self.store.update_task("T-001", status="failed")
        pending = self.store.telegram_inbox(17, 42)["notification"]
        self.assertIn("Needs input", pending["reply"])
        self.store = OrchestratorStore(self.path, REGISTRY)
        self.assertEqual(self.store.telegram_inbox(17, 42)["notification"], pending)
        ack = dict(action="ack_notification", bot_id=17, chat_id=42, id=pending["id"], message_id=8)
        self.request(ack)
        self.request(ack)
        self.assertIn("Task failed", self.store.telegram_inbox(17, 42)["notification"]["reply"])
        self.store.create_task("advisor", "profile", "New assignment")
        result = self.reply_and_ack(1, "thread_reply", message_id=8, prompt="Answer for the original task")
        self.assertEqual(self.store.get_command(result["command_id"])["task_id"], "T-001")
        self.assertEqual(len(self.store.list_commands("T-002")), 1)
