"""Durable SQLite persistence for bots, tasks, sessions, commands, messages, and reviews."""

from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Iterator

import yaml


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclasses.dataclass(frozen=True)
class BotSpec:
    id: str
    profile: str
    git_name: str
    git_email: str
    requires_repo: bool


def load_bot_specs(registry_path: pathlib.Path) -> dict[str, BotSpec]:
    data = yaml.safe_load(registry_path.read_text())
    out: dict[str, BotSpec] = {}
    for entry in data.get("bots", []):
        bot = BotSpec(
            id=str(entry["id"]),
            profile=str(entry["profile"]),
            git_name=str(entry["git_name"]),
            git_email=str(entry["git_email"]),
            requires_repo=bool(entry.get("requires_repo", True)),
        )
        out[bot.id] = bot
    return out


class OrchestratorStore:
    """Thread-safe SQLite store owning all orchestrator state on the PVC."""

    def __init__(self, db_path: pathlib.Path, registry_path: pathlib.Path) -> None:
        self.db_path = db_path
        self.bots = load_bot_specs(registry_path)
        self._lock = threading.RLock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS boots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pod_name TEXT NOT NULL,
                    started_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    bot_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    profile_commit TEXT NOT NULL,
                    actor_name TEXT UNIQUE NOT NULL,
                    target_repo TEXT,
                    base_commit TEXT,
                    branch TEXT UNIQUE,
                    head_sha TEXT,
                    pr_number INTEGER,
                    pr_url TEXT,
                    opencode_session_id TEXT,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attention_state TEXT NOT NULL DEFAULT 'none',
                    last_test_status TEXT NOT NULL DEFAULT 'unknown',
                    last_test_summary TEXT NOT NULL DEFAULT '',
                    promoted_from_task_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS commands (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    command_id TEXT UNIQUE NOT NULL,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    kind TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    delivery_state TEXT NOT NULL,
                    completion_state TEXT NOT NULL,
                    opencode_message_id TEXT,
                    response_text TEXT,
                    error_detail TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    command_id TEXT,
                    opencode_message_id TEXT UNIQUE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    reviewer_session_id TEXT,
                    review_id INTEGER,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(repo, pr_number, head_sha)
                );
                """
            )

    def record_boot(self, pod_name: str) -> tuple[int, list[dict]]:
        now = utc_now()
        with self._conn() as conn:
            conn.execute("INSERT INTO boots (pod_name, started_at) VALUES (?, ?)", (pod_name, now))
            count = int(conn.execute("SELECT COUNT(*) FROM boots").fetchone()[0])
            rows = conn.execute("SELECT pod_name, started_at FROM boots ORDER BY id DESC LIMIT 5").fetchall()
            return count, [dict(r) for r in rows]

    def get_boot_info(self) -> tuple[int, list[dict]]:
        with self._conn() as conn:
            count = int(conn.execute("SELECT COUNT(*) FROM boots").fetchone()[0])
            rows = conn.execute("SELECT pod_name, started_at FROM boots ORDER BY id DESC LIMIT 5").fetchall()
            return count, [dict(r) for r in rows]

    def reconcile_after_restart(self) -> list[str]:
        """Mark any mid-flight delivering commands as uncertain for session-history reconciliation."""
        now = utc_now()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE commands
                SET delivery_state = 'uncertain',
                    error_detail = COALESCE(error_detail, 'orchestrator restarted during delivery'),
                    updated_at = ?
                WHERE delivery_state = 'delivering'
                """,
                (now,),
            )
            rows = conn.execute(
                """
                SELECT DISTINCT task_id FROM commands
                WHERE delivery_state IN ('queued', 'uncertain')
                   OR (delivery_state = 'delivered' AND completion_state IN ('pending', 'running'))
                ORDER BY task_id
                """
            ).fetchall()
            return [str(r["task_id"]) for r in rows]

    def create_task(
        self,
        bot_id: str,
        profile_commit: str,
        prompt: str,
        title: str | None = None,
        target_repo: str | None = None,
        base_commit: str | None = None,
        promoted_from_task_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict, dict]:
        if bot_id not in self.bots:
            raise ValueError(f"unknown bot_id: {bot_id}")
        if not profile_commit:
            raise ValueError("profile_commit is required")
        if not prompt.strip():
            raise ValueError("prompt must not be empty")

        bot = self.bots[bot_id]
        if bot.requires_repo and not target_repo:
            raise ValueError(f"bot {bot_id} requires target_repo")
        if target_repo and not base_commit:
            raise ValueError("base_commit is required when target_repo is set")
        if not target_repo and base_commit:
            raise ValueError("base_commit cannot be set when target_repo is omitted")

        now = utc_now()
        with self._conn() as conn:
            if idempotency_key:
                existing_cmd = conn.execute(
                    "SELECT * FROM commands WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing_cmd is not None:
                    existing_task = conn.execute(
                        "SELECT * FROM tasks WHERE task_id = ?", (existing_cmd["task_id"],)
                    ).fetchone()
                    return dict(existing_task), dict(existing_cmd)

            next_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM tasks").fetchone()[0])
            task_id = f"T-{next_seq:03d}"
            slug = task_id.lower()
            actor_name = f"task-{slug}-{bot.id}"
            branch = f"task/{slug}/{bot.id}" if target_repo else None
            effective_title = (title or prompt.strip().splitlines()[0])[:120]

            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, bot_id, profile, profile_commit, actor_name,
                    target_repo, base_commit, branch, head_sha,
                    title, status, attention_state, promoted_from_task_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'none', ?, ?, ?)
                """,
                (
                    task_id,
                    bot.id,
                    bot.profile,
                    profile_commit,
                    actor_name,
                    target_repo,
                    base_commit,
                    branch,
                    base_commit,
                    effective_title,
                    promoted_from_task_id,
                    now,
                    now,
                ),
            )
            cmd = self._insert_command_locked(
                conn,
                task_id=task_id,
                kind="assign",
                prompt=prompt,
                idempotency_key=idempotency_key,
                now=now,
            )
            task = dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
            return task, cmd

    def _insert_command_locked(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        kind: str,
        prompt: str,
        idempotency_key: str | None,
        now: str,
    ) -> dict:
        if idempotency_key:
            existing = conn.execute(
                "SELECT * FROM commands WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                return dict(existing)

        next_cmd_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM commands").fetchone()[0])
        command_id = f"CMD-{next_cmd_seq:04d}"
        conn.execute(
            """
            INSERT INTO commands (
                command_id, task_id, kind, prompt, idempotency_key,
                delivery_state, completion_state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', 'pending', ?, ?)
            """,
            (command_id, task_id, kind, prompt, idempotency_key, now, now),
        )
        return dict(conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone())

    def enqueue_command(
        self,
        task_id: str,
        kind: str,
        prompt: str,
        idempotency_key: str | None = None,
    ) -> dict:
        if kind not in ("followup", "interrupt_and_send", "interrupt"):
            raise ValueError(f"unsupported command kind: {kind}")
        if kind != "interrupt" and not prompt.strip():
            raise ValueError("prompt must not be empty")
        now = utc_now()
        with self._conn() as conn:
            task = conn.execute("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise KeyError(f"unknown task_id: {task_id}")
            return self._insert_command_locked(conn, task_id, kind, prompt, idempotency_key, now)

    def get_task(self, task_id: str) -> dict:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id: {task_id}")
            return dict(row)

    def list_tasks(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                ORDER BY
                    CASE attention_state
                        WHEN 'needs_input' THEN 0
                        WHEN 'unresolved_delivery' THEN 1
                        WHEN 'ready_for_review' THEN 2
                        ELSE 3
                    END,
                    seq DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def list_bots(self) -> list[dict]:
        """List all stable bots with their latest task, sorted with Needs input first."""
        with self._conn() as conn:
            latest_by_bot: dict[str, dict] = {}
            rows = conn.execute("SELECT * FROM tasks ORDER BY seq DESC").fetchall()
            for r in rows:
                d = dict(r)
                if d["bot_id"] not in latest_by_bot:
                    latest_by_bot[d["bot_id"]] = d

        priority = {"needs_input": 0, "unresolved_delivery": 1, "ready_for_review": 2, "none": 3}
        result: list[dict] = []
        for bot in self.bots.values():
            task = latest_by_bot.get(bot.id)
            attention = task["attention_state"] if task else "none"
            result.append(
                {
                    "bot_id": bot.id,
                    "profile": bot.profile,
                    "requires_repo": bot.requires_repo,
                    "current_task_id": task["task_id"] if task else None,
                    "status": task["status"] if task else "idle",
                    "attention_state": attention,
                    "target_repo": task["target_repo"] if task else None,
                    "branch": task["branch"] if task else None,
                    "pr_number": task["pr_number"] if task else None,
                    "pr_url": task["pr_url"] if task else None,
                    "last_test_status": task["last_test_status"] if task else "unknown",
                    "last_test_summary": task["last_test_summary"] if task else "",
                    "title": task["title"] if task else "",
                }
            )
        result.sort(key=lambda b: (priority.get(b["attention_state"], 3), b["bot_id"]))
        return result

    def update_task(self, task_id: str, **fields) -> dict:
        allowed = {
            "opencode_session_id",
            "status",
            "attention_state",
            "head_sha",
            "pr_number",
            "pr_url",
            "last_test_status",
            "last_test_summary",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = utc_now()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [task_id]
        with self._conn() as conn:
            conn.execute(f"UPDATE tasks SET {set_clause} WHERE task_id = ?", params)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id: {task_id}")
            return dict(row)

    def get_command(self, command_id: str) -> dict:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown command_id: {command_id}")
            return dict(row)

    def list_commands(self, task_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM commands WHERE task_id = ? ORDER BY seq ASC", (task_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def next_pending_command(self, task_id: str) -> dict | None:
        """Return the oldest FIFO command needing reconciliation, delivery, or completion."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM commands
                WHERE task_id = ?
                  AND (
                      delivery_state IN ('uncertain', 'queued')
                      OR (delivery_state = 'delivered' AND completion_state IN ('pending', 'running'))
                  )
                ORDER BY seq ASC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def update_command(self, command_id: str, **fields) -> dict:
        allowed = {
            "delivery_state",
            "completion_state",
            "opencode_message_id",
            "response_text",
            "error_detail",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = utc_now()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [command_id]
        with self._conn() as conn:
            conn.execute(f"UPDATE commands SET {set_clause} WHERE command_id = ?", params)
            row = conn.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
            return dict(row)

    def mark_unresolved_for_reconcile(self, task_id: str) -> int:
        now = utc_now()
        with self._conn() as conn:
            cur = conn.execute(
                """
                UPDATE commands
                SET delivery_state = 'uncertain', completion_state = 'pending', updated_at = ?
                WHERE task_id = ? AND delivery_state = 'unresolved'
                """,
                (now, task_id),
            )
            return cur.rowcount

    def upsert_messages(self, task_id: str, messages: list[dict]) -> None:
        now = utc_now()
        with self._conn() as conn:
            for msg in messages:
                oc_id = msg.get("opencode_message_id")
                role = str(msg.get("role", "assistant"))
                content = str(msg.get("content", ""))
                cmd_id = msg.get("command_id")
                created = str(msg.get("created_at") or now)
                if not content.strip():
                    continue
                if oc_id:
                    conn.execute(
                        """
                        INSERT INTO messages (task_id, command_id, opencode_message_id, role, content, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(opencode_message_id) DO UPDATE SET
                            content = excluded.content,
                            command_id = COALESCE(messages.command_id, excluded.command_id)
                        """,
                        (task_id, cmd_id, oc_id, role, content, created),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO messages (task_id, command_id, opencode_message_id, role, content, created_at)
                        VALUES (?, ?, NULL, ?, ?, ?)
                        """,
                        (task_id, cmd_id, role, content, created),
                    )

    def list_messages(self, task_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, task_id, command_id, opencode_message_id, role, content, created_at "
                "FROM messages WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_review(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        status: str,
        summary: str = "",
        reviewer_session_id: str | None = None,
        review_id: int | None = None,
    ) -> dict:
        now = utc_now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO reviews (repo, pr_number, head_sha, reviewer_session_id, review_id, status, summary, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, pr_number, head_sha) DO UPDATE SET
                    reviewer_session_id = COALESCE(excluded.reviewer_session_id, reviews.reviewer_session_id),
                    review_id = COALESCE(excluded.review_id, reviews.review_id),
                    status = excluded.status,
                    summary = excluded.summary,
                    updated_at = excluded.updated_at
                """,
                (repo, pr_number, head_sha, reviewer_session_id, review_id, status, summary, now, now),
            )
            row = conn.execute(
                "SELECT * FROM reviews WHERE repo = ? AND pr_number = ? AND head_sha = ?",
                (repo, pr_number, head_sha),
            ).fetchone()
            return dict(row)
