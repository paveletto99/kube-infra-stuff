#!/usr/bin/env python3
"""Check published orders-api heads in Docker; optionally test a local merge tree without merging."""

import argparse
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

LAB = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB))

from orchestrator.exercises import EXERCISES, exercise_paths

API = "http://127.0.0.1:18080/api/tasks"
REMOTE = "http://127.0.0.1:13000/opencode-lab/orders-api.git"
IMAGE = "python:3.13-slim"


def task_api(path: str, report: dict | None = None) -> dict:
    """Only send check evidence through the lab's local port forward."""
    request = urllib.request.Request(
        API + path,
        data=json.dumps(report).encode() if report else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def isolated_tests(tree: pathlib.Path, *tests: str) -> str:
    """Use a separate container for trusted acceptance tests, without host credentials or network."""
    command = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=32",
        "--memory=128m",
        "--cpus=1",
        "--log-driver=none",
        "--mount",
        f"type=bind,src={tree},dst=/src,readonly",
        "--workdir=/src",
        IMAGE,
        "timeout",
        "-k",
        "2",
        "25",
        "python",
        "-B",
        "-m",
        "unittest",
        *tests,
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=75,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"Check container unavailable or interrupted ({result.returncode}); no evidence submitted"
        )
    return "passed" if result.returncode == 0 else "failed"


def check_revision(task: dict, head: str, integrate: bool = False) -> dict:
    """Fetch the exact branch, optionally merge in memory, and export Python blobs as regular files."""
    branch, exercise = task["branch"], task["exercise_id"]
    if not re.fullmatch(r"task/t-\d+/coder-\d+", branch) or not re.fullmatch(
        "[0-9a-f]{40}", head
    ):
        raise ValueError("Invalid orders-api branch or revision")
    module, _ = exercise_paths(exercise)
    with tempfile.TemporaryDirectory() as folder:
        repo = pathlib.Path(folder) / "repo"
        tree = pathlib.Path(folder) / "src"
        tree.mkdir(mode=0o755)

        def git(*args: str) -> bytes:
            return subprocess.check_output(["git", *args], cwd=repo, timeout=45)

        repo.mkdir()
        git("init", "--bare", "-q")
        git(
            "fetch",
            "--no-tags",
            "-q",
            REMOTE,
            f"refs/heads/{branch}:refs/heads/candidate",
            "refs/heads/main:refs/heads/main",
        )
        if git("rev-parse", "candidate").decode().strip() != head:
            raise ValueError("Candidate moved; wait for inbox reconciliation")
        main = git("rev-parse", "main").decode().strip()
        paths = set(
            git("diff", "--name-only", "--no-renames", "main...candidate")
            .decode()
            .splitlines()
        )
        if module not in paths or not paths.issubset(exercise_paths(exercise)):
            raise ValueError("Candidate changes do not match the assigned exercise")
        revision = (
            git("merge-tree", "--write-tree", main, head).decode().strip()
            if integrate
            else head
        )
        for name in (
            git("ls-tree", "-r", "--name-only", revision, "orders_api", "tests")
            .decode()
            .splitlines()
        ):
            if not re.fullmatch(r"(orders_api|tests)/\w+\.py", name):
                raise ValueError("Unexpected orders-api source or test path")
            target = tree / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(git("show", f"{revision}:{name}"))
            target.chmod(0o644)
        acceptance = tree / "test_acceptance.py"
        acceptance.write_bytes(
            (LAB / "repos/orders-api/acceptance/test_acceptance.py").read_bytes()
        )
        acceptance.chmod(0o644)
        unit = isolated_tests(tree, "discover", "-s", "tests")
        case = EXERCISES[exercise][1]
        acceptance_result = isolated_tests(
            tree, f"test_acceptance.AcceptanceTests.{case}"
        )
        status = "passed" if unit == acceptance_result == "passed" else "failed"
        report = {
            "head_sha": head,
            "status": status,
            "summary": f"Unit tests: {unit}; {case}: {acceptance_result}",
        }
        if integrate:
            report.update(main_sha=main, merge_tree=revision)
        return report


def checkpoint(task_id: str, integrate: bool, show: bool) -> bool:
    detail = task_api(f"/{task_id}?sync=0")
    task, history = detail["task"], detail["pr_reviews"]
    if task["target_repo"] != "orders-api" or not task["pr_number"] or not history:
        raise ValueError("Select a published orders-api task")
    revision = next(row for row in history if row["status"] != "superseded")
    url = f"http://127.0.0.1:13000/api/v1/repos/opencode-lab/orders-api/pulls/{task['pr_number']}"
    with urllib.request.urlopen(url, timeout=10) as response:
        pull = json.load(response)
    open_pull = pull["state"] == "open" and not pull.get("merged")
    labelled = any(
        label["name"] == "ready-for-human" for label in pull.get("labels") or []
    )
    snapshot = {
        "task": task_id,
        "exercise": task["exercise_id"],
        "pr": task["pr_number"],
        "task_status": task["status"],
        "pr_status": "merged" if pull.get("merged") else pull["state"],
        "remote_head": pull["head"]["sha"],
        "ready_label": labelled,
        "ready_for_human": (
            open_pull
            and labelled
            and not pull.get("draft")
            and not task["pr_error"]
            and revision["status"] == "ready"
            and pull["head"]["sha"] == revision["head_sha"]
        ),
        "history": [
            {
                key: row[key]
                for key in (
                    "head_sha",
                    "status",
                    "check_status",
                    "review_command_id",
                    "review_id",
                    "operator_command_id",
                )
            }
            for row in history
        ],
    }
    if not open_pull:
        print(json.dumps(snapshot), flush=True)
        if show:
            return True
        raise ValueError("Select an open candidate")
    if task["pr_error"] or pull["head"]["sha"] != revision["head_sha"]:
        print(json.dumps(snapshot), flush=True)
        raise ValueError(task["pr_error"] or "Head moved; wait for reconciliation")
    if show or (not integrate and revision["status"] != "awaiting_checks"):
        print(json.dumps(snapshot), flush=True)
        return show or revision["check_status"] == "passed"
    report = check_revision(task, revision["head_sha"], integrate)
    if not integrate:
        task_api(f"/{task_id}/checks", report)
    print(
        json.dumps({**snapshot, "integration" if integrate else "checks": report}),
        flush=True,
    )
    return report["status"] == "passed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tasks", nargs="*", help="Published task IDs; defaults to all mapped open tasks"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--integration",
        action="store_true",
        help="Test the candidate merged with current main locally",
    )
    mode.add_argument(
        "--show",
        action="store_true",
        help="Read only: show revision history and command IDs",
    )
    mode.add_argument(
        "--watch", action="store_true", help="Check new revisions until stopped"
    )
    args = parser.parse_args()
    if any(not re.fullmatch(r"T-\d+", task) for task in args.tasks):
        parser.error("Expected orchestrator task IDs, e.g. T-005")
    while True:
        try:
            tasks = args.tasks or [
                t["task_id"]
                for t in task_api("")["tasks"]
                if t["target_repo"] == "orders-api"
                and t["pr_number"]
                and (args.show or t["status"] not in ("closed", "merged"))
            ]
            results = []
            for task in tasks:
                try:
                    results.append(checkpoint(task, args.integration, args.show))
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    subprocess.SubprocessError,
                ) as exc:
                    print(f"{task}: {exc}", file=sys.stderr)
                    results.append(False)
            if not args.watch:
                return 0 if results and all(results) else 1
        except OSError:
            if not args.watch:
                raise
            print("Lab unavailable; retrying", file=sys.stderr)
        time.sleep(15)


if __name__ == "__main__":
    sys.exit(main())
