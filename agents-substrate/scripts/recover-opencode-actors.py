#!/usr/bin/env python3
"""Revert crashed OpenCode actors to their durable snapshots and resume them."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def _run_actor_command(action, actor, env):
    command = ["kubectl", "ate", "--context", "kind-opencode-lab", action, "actor", "-a", "opencode-lab"]
    if action == "get":
        command.extend(["-o", "json"])
    command.extend(["--", actor])
    try:
        return subprocess.run(
            command, env=env, check=True, text=True,
            stdout=subprocess.PIPE if action == "get" else None, timeout=180,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{action} failed: {exc}; check the actor state before retrying") from exc


def _read_actor_status(actor, env):
    try:
        return json.loads(_run_actor_command("get", actor, env))["status"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise RuntimeError("kubectl ate did not return an actor status") from exc


def main(argv=None):
    """Preview recovery by default; only --apply changes named actors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="restore snapshots; newer local work may be lost")
    parser.add_argument("actors", nargs="+", metavar="ACTOR")
    args = parser.parse_args(argv)

    lab_bin = Path(__file__).resolve().parents[1] / "bin"
    env = os.environ | {
        "PATH": f"{lab_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
        "KUBECONFIG": str(Path.home() / ".kube/kind-opencode-lab.kubeconfig"),
    }

    for actor in args.actors:
        try:
            status = _read_actor_status(actor, env)
            state = status.get("state")
            if not state:
                raise RuntimeError("actor status is missing its state")
            if state != "ACTOR_STATE_CRASHED":
                print(f"{actor}: skipped ({state})")
                continue
            if not any(
                snapshot.get("durableSnapshot", {}).get("state") == "SNAPSHOT_STORAGE_STATE_COMPLETED"
                for snapshot in status.get("snapshots", [])
            ):
                raise RuntimeError("no completed durable snapshot; refusing to revert")
            if not args.apply:
                print(f"{actor}: would revert and resume from its last durable snapshot (use --apply)")
                continue
            print(f"{actor}: reverting to its last durable snapshot; newer local work may be lost", flush=True)
            _run_actor_command("revert", actor, env)
            _run_actor_command("resume", actor, env)
            state = _read_actor_status(actor, env).get("state")
            if state != "ACTOR_STATE_RUNNING":
                raise RuntimeError(f"expected ACTOR_STATE_RUNNING after resume, got {state}")
            print(f"{actor}: recovered ({state})")
        except RuntimeError as exc:
            print(f"OpenCode actor recovery: {actor}: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
