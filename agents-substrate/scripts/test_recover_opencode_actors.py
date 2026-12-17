import contextlib
import io
import json
import runpy
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch


recover_main = runpy.run_path(Path(__file__).with_name("recover-opencode-actors.py"))["main"]
ACTOR = "task-t-001-coder-04"


def actor_status(state, snapshot_state=None):
    status = {"state": f"ACTOR_STATE_{state}"}
    if snapshot_state:
        status["snapshots"] = [{"durableSnapshot": {"state": snapshot_state}}]
    return subprocess.CompletedProcess([], 0, stdout=json.dumps({"status": status}))


class RecoverOpenCodeActorsTests(unittest.TestCase):
    def run_recovery(self, results, apply=False):
        output = io.StringIO()
        errors = io.StringIO()
        args = ["--apply", ACTOR] if apply else [ACTOR]
        with (
            patch("subprocess.run", side_effect=results) as run,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            result = recover_main(args)
        operations = [call.args[0][4] for call in run.call_args_list]
        return result, operations, output.getvalue(), errors.getvalue()

    def test_preview_does_not_change_actor(self):
        crashed = actor_status("CRASHED", "SNAPSHOT_STORAGE_STATE_COMPLETED")
        result, operations, output, _ = self.run_recovery([crashed])
        self.assertEqual((result, operations), (0, ["get"]))
        self.assertIn("would revert and resume", output)

    def test_apply_reverts_then_resumes_and_checks_running_state(self):
        crashed = actor_status("CRASHED", "SNAPSHOT_STORAGE_STATE_COMPLETED")
        running = actor_status("RUNNING")
        result, operations, output, _ = self.run_recovery(
            [crashed, subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0), running],
            apply=True,
        )
        self.assertEqual((result, operations), (0, ["get", "revert", "resume", "get"]))
        self.assertIn("ACTOR_STATE_RUNNING", output)

    def test_apply_does_not_revert_running_actor_or_incomplete_snapshot(self):
        result, operations, _, _ = self.run_recovery([actor_status("RUNNING")], apply=True)
        self.assertEqual((result, operations), (0, ["get"]))

        crashed = actor_status("CRASHED", "SNAPSHOT_STORAGE_STATE_PENDING")
        result, operations, _, errors = self.run_recovery([crashed], apply=True)
        self.assertEqual((result, operations), (1, ["get"]))
        self.assertIn("no completed durable snapshot", errors)

    def test_resume_failure_is_not_reported_as_recovered(self):
        crashed = actor_status("CRASHED", "SNAPSHOT_STORAGE_STATE_COMPLETED")
        result, operations, output, errors = self.run_recovery(
            [crashed, subprocess.CompletedProcess([], 0), subprocess.CalledProcessError(1, ["resume"])],
            apply=True,
        )
        self.assertEqual((result, operations), (1, ["get", "revert", "resume"]))
        self.assertNotIn("recovered", output)
        self.assertIn("resume failed", errors)
