"""Unit tests for stable bot identities, task isolation, optional repo, and advisor promotion."""

import pathlib
import tempfile
import unittest

from lab_control.assignments import AssignmentStore

REGISTRY_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "repos"
    / "bot-profiles"
    / "registry"
    / "bots.yaml"
)


class AssignmentStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AssignmentStore(
            pathlib.Path(self._tmp.name) / "assignments.db",
            REGISTRY_PATH,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_stable_ten_coder_identities_exist(self):
        for i in range(1, 11):
            bot_id = f"coder-{i:02d}"
            self.assertIn(bot_id, self.store.bots)
            self.assertEqual(self.store.bots[bot_id].profile, "coder")
        self.assertIn("reviewer", self.store.bots)
        self.assertIn("advisor", self.store.bots)
        self.assertFalse(self.store.bots["advisor"].requires_repo)

    def test_followup_reuses_task_while_new_assignment_creates_fresh_isolation(self):
        t1 = self.store.create_assignment(
            bot_id="coder-01",
            profile_commit="prof111",
            title="Implement T-001 retry limits",
            target_repo="orders-api",
            base_commit="baseaaa",
        )
        t1 = self.store.bind_session(t1.task_id, "ses_1")
        reused = self.store.record_followup(t1.task_id, "Also cover max_attempts=0")
        self.assertEqual(reused.task_id, t1.task_id)
        self.assertEqual(reused.actor_name, t1.actor_name)
        self.assertEqual(reused.branch, t1.branch)
        self.assertEqual(reused.opencode_session_id, "ses_1")
        self.assertEqual(len(self.store.list_commands(t1.task_id)), 2)

        t2 = self.store.create_assignment(
            bot_id="coder-01",
            profile_commit="prof111",
            title="Implement T-004 status codes",
            target_repo="orders-api",
            base_commit="baseaaa",
        )
        self.assertNotEqual(t2.task_id, t1.task_id)
        self.assertNotEqual(t2.actor_name, t1.actor_name)
        self.assertNotEqual(t2.branch, t1.branch)
        self.assertIsNone(t2.opencode_session_id)

    def test_repo_less_advisor_and_promotion_to_coding_assignment(self):
        with self.assertRaises(ValueError):
            self.store.create_assignment(
                bot_id="coder-01",
                profile_commit="prof111",
                title="Missing repo should fail",
            )

        adv = self.store.create_assignment(
            bot_id="advisor",
            profile_commit="prof111",
            title="Discuss retry vs timeout trade-offs",
            target_repo=None,
            base_commit=None,
        )
        self.assertIsNone(adv.target_repo)
        self.assertIsNone(adv.base_commit)
        self.assertIsNone(adv.branch)
        self.assertEqual(adv.profile, "advisor")

        promoted = self.store.promote_advisor_design(
            advisor_task_id=adv.task_id,
            target_bot_id="coder-03",
            target_repo="orders-api",
            base_commit="basebbb",
            profile_commit="prof111",
            title="Implement agreed retry backoff cap",
        )
        self.assertEqual(promoted.promoted_from_task_id, adv.task_id)
        self.assertEqual(promoted.bot_id, "coder-03")
        self.assertEqual(promoted.target_repo, "orders-api")
        self.assertEqual(promoted.base_commit, "basebbb")
        self.assertIsNotNone(promoted.branch)
        self.assertNotEqual(promoted.actor_name, adv.actor_name)


if __name__ == "__main__":
    unittest.main()
