"""Telegram cursor, pending reply and command consistency across SQLite reopens."""

import pathlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from orchestrator.store import OrchestratorStore
from orchestrator.telegram import telegram_request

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
        return telegram_request(self.store, self.notify, body)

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
        with sqlite3.connect(self.path) as db:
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
