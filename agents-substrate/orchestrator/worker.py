"""Per-task FIFO command dispatcher with explicit interrupt-and-send and timeout reconciliation."""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from orchestrator.review_a2a import ReviewGateway
from orchestrator.store import OrchestratorStore
from orchestrator.substrate_client import TransportUncertainError


def _extract_messages(raw_items: list[dict]) -> list[dict]:
    """Convert OpenCode newest-first message items into chronological display messages."""
    chronological = list(reversed(raw_items))
    out: list[dict] = []
    for item in chronological:
        mtype = item.get("type")
        oc_id = str(item.get("id") or "")
        meta = item.get("metadata") or {}
        cmd_id = meta.get("command_id") if isinstance(meta, dict) else None
        if mtype == "user":
            text = str(item.get("text") or item.get("payload", {}).get("text") or "").strip()
            if text:
                out.append({"opencode_message_id": oc_id, "command_id": cmd_id, "role": "user", "content": text})
        elif mtype == "assistant":
            parts = item.get("content") or []
            text = "\n".join(
                str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("type") == "text"
            ).strip()
            if text:
                out.append({"opencode_message_id": oc_id, "command_id": cmd_id, "role": "assistant", "content": text})
    return out


def _find_delivered_user_message(raw_items: list[dict], command_id: str, prompt: str) -> dict | None:
    """Search OpenCode session history for a previously sent command before retrying."""
    for item in raw_items:
        if item.get("type") != "user":
            continue
        meta = item.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("command_id") == command_id:
            return item
    # Fallback match on exact prompt text if metadata wasn't echoed
    norm = prompt.strip()
    for item in raw_items:
        if item.get("type") != "user":
            continue
        text = str(item.get("text") or item.get("payload", {}).get("text") or "").strip()
        if text == norm:
            return item
    return None


def _turn_settled_after_user_msg(raw_items: list[dict], user_msg_id: str) -> tuple[bool, str, str]:
    """Check if OpenCode emitted an idle marker after user_msg_id.

    Returns (settled, outcome, latest_assistant_text).
    OpenCode returns messages newest-first (index 0 is latest).
    """
    user_idx: int | None = None
    for idx, item in enumerate(raw_items):
        if str(item.get("id") or "") == user_msg_id:
            user_idx = idx
            break
    if user_idx is None:
        return False, "", ""

    newer = raw_items[:user_idx]
    idle = next((m for m in newer if m.get("type") == "idle"), None)
    if idle is None:
        return False, "", ""

    assistant_text = ""
    for item in newer:
        if item.get("type") == "assistant":
            parts = item.get("content") or []
            txt = "\n".join(
                str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("type") == "text"
            ).strip()
            if txt:
                assistant_text = txt
                break
    return True, str(idle.get("outcome") or "succeeded"), assistant_text


def _infer_test_result(reply_text: str) -> tuple[str, str]:
    low = reply_text.lower()
    m_pass = re.search(r"(\d+)\s+passed|ran\s+(\d+)\s+tests?.*?\bok\b", low, re.DOTALL)
    m_fail = re.search(r"failed\s*\((?:failures|errors)=\d+\)|(\d+)\s+failed", low)
    if m_fail:
        return "failed", m_fail.group(0)[:80]
    if m_pass:
        return "passed", m_pass.group(0).replace("\n", " ")[:80]
    return "unknown", ""


def _needs_human_input(reply_text: str) -> bool:
    low = reply_text.lower()
    return (
        "needs_input:" in low
        or "needs input:" in low
        or "please clarify" in low
        or "could you confirm" in low
    )


class TaskCoordinator:
    """Owns per-task FIFO workers, interrupt-and-send, and startup recovery."""

    def __init__(
        self,
        store: OrchestratorStore,
        actor_client: Any,
        gitea_client: Any,
        poll_interval_s: float = 1.0,
        turn_timeout_s: float = 300.0,
    ) -> None:
        self.store = store
        self.actor_client = actor_client
        self.gitea_client = gitea_client
        self.poll_interval_s = poll_interval_s
        self.turn_timeout_s = turn_timeout_s

        self._workers_lock = threading.Lock()
        self._active_workers: dict[str, threading.Thread] = {}
        self._interrupt_events: dict[str, threading.Event] = {}
        self._stop_all = threading.Event()
        self.reviews = ReviewGateway(store, gitea_client, self.notify_task)
        self.pr_wake = threading.Event()
        self.auto_publish = False

    def recover_on_startup(self) -> list[str]:
        task_ids = self.store.reconcile_after_restart()
        for command_id in self.store.active_review_commands():
            self.reviews.advance(command_id)
        for tid in task_ids:
            self.notify_task(tid)
        return task_ids

    def active_worker_count(self) -> int:
        with self._workers_lock:
            return sum(1 for t in self._active_workers.values() if t.is_alive())

    def shutdown(self) -> None:
        self._stop_all.set()

    def notify_task(self, task_id: str) -> None:
        with self._workers_lock:
            existing = self._active_workers.get(task_id)
            if existing is not None and existing.is_alive():
                return
            self._interrupt_events.setdefault(task_id, threading.Event())
            t = threading.Thread(
                target=self._run_task_loop,
                args=(task_id,),
                name=f"worker-{task_id}",
                daemon=True,
            )
            self._active_workers[task_id] = t
            t.start()

    def trigger_interrupt(self, task_id: str, reason_command_id: str | None = None) -> None:
        """Explicitly interrupt the active OpenCode turn on task_id."""
        with self._workers_lock:
            ev = self._interrupt_events.setdefault(task_id, threading.Event())
            ev.set()
        task = self.store.get_task(task_id)
        if task.get("opencode_session_id"):
            try:
                self.actor_client.interrupt_session(task["actor_name"], task["opencode_session_id"])
            except Exception as exc:
                print(f"[coordinator] interrupt {task_id} best-effort error: {exc}", flush=True)
        if reason_command_id:
            self.store.update_command(
                reason_command_id, delivery_state="delivered", completion_state="completed"
            )

    def sync_task_history(self, task_id: str) -> list[dict]:
        """Refresh durable message mirror from live OpenCode session when reachable."""
        task = self.store.get_task(task_id)
        if task.get("opencode_session_id"):
            try:
                raw = self.actor_client.list_session_messages(
                    task["actor_name"], task["opencode_session_id"], timeout=10.0
                )
                self.store.upsert_messages(task_id, _extract_messages(raw))
            except Exception:
                pass
        return self.store.list_messages(task_id)

    def _ensure_task_bootstrapped(self, task: dict) -> dict:
        if task.get("opencode_session_id"):
            return task
        bot = self.store.bots[task["bot_id"]]
        self.store.update_task(task["task_id"], status="bootstrapping")
        self.actor_client.ensure_actor(task["actor_name"], bot.profile)
        self.actor_client.bootstrap_actor(
            task["actor_name"],
            {
                "task_id": task["task_id"],
                "bot_id": bot.id,
                "git_name": bot.git_name,
                "git_email": bot.git_email,
                "profile": bot.profile,
                "profile_commit": task["profile_commit"],
                "target_repo": task["target_repo"],
                "base_commit": task["base_commit"],
                "branch": task["branch"],
            },
        )
        session_id = self.actor_client.create_session(task["actor_name"], f"{task['task_id']} ({bot.id})")
        return self.store.update_task(task["task_id"], opencode_session_id=session_id, status="idle")

    def _reconcile_uncertain_command(self, task: dict, cmd: dict) -> dict:
        """Reconcile an uncertain transport timeout against session history before retrying."""
        cmd_id = cmd["command_id"]
        session_id = task["opencode_session_id"]
        try:
            raw = self.actor_client.list_session_messages(task["actor_name"], session_id, timeout=15.0)
        except Exception as exc:
            # Session history unreachable too -> surface unresolved delivery to the operator!
            updated = self.store.update_command(
                cmd_id,
                delivery_state="unresolved",
                completion_state="unresolved",
                error_detail=f"reconcile failed after transport timeout: {exc}",
            )
            self.store.update_task(
                task["task_id"], status="unresolved", attention_state="unresolved_delivery"
            )
            return updated

        self.store.upsert_messages(task["task_id"], _extract_messages(raw))
        found = _find_delivered_user_message(raw, cmd_id, cmd["prompt"])
        if found is not None:
            return self.store.update_command(
                cmd_id,
                delivery_state="delivered",
                completion_state="running",
                opencode_message_id=str(found["id"]),
                error_detail=None,
            )

        # Confirmed absent from session history -> safe to retry delivery once
        try:
            if cmd["kind"] == "correction":
                self.reviews.check_head(task, self.store.review_for_command(cmd_id)["head_sha"])
            oc_msg_id = self.actor_client.send_prompt(
                task["actor_name"], session_id, cmd["prompt"], cmd_id
            )
            return self.store.update_command(
                cmd_id,
                delivery_state="delivered",
                completion_state="running",
                opencode_message_id=oc_msg_id,
                error_detail=None,
            )
        except Exception as exc:
            updated = self.store.update_command(
                cmd_id,
                delivery_state="unresolved",
                completion_state="unresolved",
                error_detail=f"retry after reconcile failed: {exc}",
            )
            self.store.update_task(
                task["task_id"], status="unresolved", attention_state="unresolved_delivery"
            )
            return updated

    def _run_task_loop(self, task_id: str) -> None:
        while not self._stop_all.is_set():
            # A handoff arriving as a worker exits must start a new worker.
            with self._workers_lock:
                cmd = self.store.next_pending_command(task_id)
                if cmd is None:
                    self._active_workers.pop(task_id, None)
                    return

            try:
                task = self.store.get_task(task_id)
                if cmd["kind"] == "interrupt":
                    self.trigger_interrupt(task_id, cmd["command_id"])
                    continue

                task = self._ensure_task_bootstrapped(task)
                session_id = task["opencode_session_id"]

                # Clear any stale interrupt flag from an earlier turn before delivering this command
                with self._workers_lock:
                    int_ev = self._interrupt_events.setdefault(task_id, threading.Event())
                    int_ev.clear()

                if cmd["delivery_state"] == "uncertain":
                    cmd = self._reconcile_uncertain_command(task, cmd)
                    if cmd["delivery_state"] != "delivered":
                        return
                elif cmd["delivery_state"] == "queued":
                    if cmd["kind"] == "correction":
                        self.reviews.check_head(task, self.store.review_for_command(cmd["command_id"])["head_sha"])
                    if cmd["kind"] == "interrupt_and_send":
                        try:
                            self.actor_client.interrupt_session(task["actor_name"], session_id)
                        except Exception:
                            pass

                    self.store.update_command(cmd["command_id"], delivery_state="delivering")
                    self.store.update_task(task_id, status="running", attention_state="none")
                    try:
                        oc_msg_id = self.actor_client.send_prompt(
                            task["actor_name"], session_id, cmd["prompt"], cmd["command_id"]
                        )
                        cmd = self.store.update_command(
                            cmd["command_id"],
                            delivery_state="delivered",
                            completion_state="running",
                            opencode_message_id=oc_msg_id,
                        )
                    except TransportUncertainError as exc:
                        self.store.update_command(
                            cmd["command_id"],
                            delivery_state="uncertain",
                            error_detail=str(exc),
                        )
                        cmd = self._reconcile_uncertain_command(task, self.store.get_command(cmd["command_id"]))
                        if cmd["delivery_state"] != "delivered":
                            return
                    except Exception as exc:
                        self.store.update_command(
                            cmd["command_id"],
                            delivery_state="failed",
                            completion_state="failed",
                            error_detail=str(exc),
                        )
                        self.store.update_task(task_id, status="failed", attention_state="needs_input")
                        continue

                # Poll session history until this delivered command settles or is interrupted
                self._wait_for_completion(task, cmd)

            except Exception as exc:
                self.store.update_command(
                    cmd["command_id"],
                    delivery_state="failed" if cmd["delivery_state"] == "queued" else cmd["delivery_state"],
                    completion_state="failed",
                    error_detail=str(exc),
                )
                self.store.update_task(task_id, status="failed", attention_state="needs_input")
            finally:
                if cmd["kind"] in ("review", "correction"):
                    self.reviews.advance(cmd["command_id"])
                self.pr_wake.set()

    def _wait_for_completion(self, task: dict, cmd: dict) -> None:
        task_id = task["task_id"]
        session_id = task["opencode_session_id"]
        user_msg_id = cmd.get("opencode_message_id") or ""
        deadline = time.monotonic() + self.turn_timeout_s

        with self._workers_lock:
            int_ev = self._interrupt_events.setdefault(task_id, threading.Event())

        while not self._stop_all.is_set() and time.monotonic() < deadline:
            if int_ev.is_set():
                self.store.update_command(
                    cmd["command_id"],
                    completion_state="interrupted",
                    error_detail="interrupted by operator",
                )
                self.store.update_task(task_id, status="idle")
                return

            try:
                raw = self.actor_client.list_session_messages(task["actor_name"], session_id, timeout=15.0)
                self.store.upsert_messages(task_id, _extract_messages(raw))
                if not user_msg_id:
                    found = _find_delivered_user_message(raw, cmd["command_id"], cmd["prompt"])
                    if found:
                        user_msg_id = str(found["id"])
                        self.store.update_command(cmd["command_id"], opencode_message_id=user_msg_id)
                if user_msg_id:
                    settled, outcome, reply_text = _turn_settled_after_user_msg(raw, user_msg_id)
                    if settled:
                        self._finalize_settled_command(task, cmd, outcome, reply_text)
                        return
            except Exception:
                # Transient poll failure does not fail an already-delivered turn
                pass

            time.sleep(self.poll_interval_s)

        if not self._stop_all.is_set():
            self.store.update_command(
                cmd["command_id"],
                completion_state="unresolved",
                error_detail=f"turn did not settle within {int(self.turn_timeout_s)}s",
            )
            self.store.update_task(task_id, status="unresolved", attention_state="unresolved_delivery")

    def _finalize_settled_command(self, task: dict, cmd: dict, outcome: str, reply_text: str) -> None:
        task_id = task["task_id"]
        comp = {"succeeded": "completed", "interrupted": "interrupted"}.get(outcome, "failed")

        test_status, test_summary = _infer_test_result(reply_text)
        updates: dict[str, Any] = {}
        if test_status != "unknown":
            updates["last_test_status"] = test_status
            updates["last_test_summary"] = test_summary

        head_sha = task.get("head_sha")
        if task.get("target_repo") and task.get("branch"):
            branch_sha = self.gitea_client.get_branch_sha_or_none(task["target_repo"], task["branch"])
            if branch_sha:
                head_sha = branch_sha
                updates["head_sha"] = branch_sha

        if comp == "failed":
            updates["status"] = "failed"
            updates["attention_state"] = "needs_input"
        elif comp == "interrupted":
            updates["status"] = "idle"
            updates["attention_state"] = "none"
        elif _needs_human_input(reply_text):
            updates["status"] = "needs_input"
            updates["attention_state"] = "needs_input"
        elif task.get("target_repo") and head_sha and head_sha != task.get("base_commit"):
            updates["status"] = "ready_for_review"
            updates["attention_state"] = "ready_for_review"
            if self.auto_publish and task.get("exercise_id") and not task.get("pr_number"):
                updates["publish_head"] = head_sha
        else:
            updates["status"] = "idle"
            updates["attention_state"] = "none"

        self.store.update_task(task_id, **updates)
        self.store.update_command(cmd["command_id"], completion_state=comp, response_text=reply_text)
