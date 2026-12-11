"""SQLite-backed stable bot identities and task assignments for OpenCode lab."""

from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import sqlite3
from datetime import datetime, timezone
from typing import Iterator

import yaml


@dataclasses.dataclass(frozen=True)
class BotIdentity:
    id: str
    profile: str
    git_name: str
    git_email: str
    requires_repo: bool


@dataclasses.dataclass(frozen=True)
class Assignment:
    task_id: str
    bot_id: str
    profile: str
    profile_commit: str
    actor_name: str
    target_repo: str | None
    base_commit: str | None
    branch: str | None
    checkout_path: str
    opencode_session_id: str | None
    title: str
    status: str
    promoted_from_task_id: str | None
    created_at: str


def load_bot_registry(registry_path: pathlib.Path) -> dict[str, BotIdentity]:
    data = yaml.safe_load(registry_path.read_text())
    bots: dict[str, BotIdentity] = {}
    for entry in data.get("bots", []):
        bot = BotIdentity(
            id=str(entry["id"]),
            profile=str(entry["profile"]),
            git_name=str(entry["git_name"]),
            git_email=str(entry["git_email"]),
            requires_repo=bool(entry.get("requires_repo", True)),
        )
        bots[bot.id] = bot
    return bots


class AssignmentStore:
    def __init__(self, db_path: pathlib.Path, registry_path: pathlib.Path) -> None:
        self.db_path = db_path
        self.bots = load_bot_registry(registry_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS assignments (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    bot_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    profile_commit TEXT NOT NULL,
                    actor_name TEXT UNIQUE NOT NULL,
                    target_repo TEXT,
                    base_commit TEXT,
                    branch TEXT UNIQUE,
                    checkout_path TEXT NOT NULL,
                    opencode_session_id TEXT,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    promoted_from_task_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES assignments(task_id),
                    kind TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def _row_to_assignment(self, row: sqlite3.Row) -> Assignment:
        return Assignment(
            task_id=row["task_id"],
            bot_id=row["bot_id"],
            profile=row["profile"],
            profile_commit=row["profile_commit"],
            actor_name=row["actor_name"],
            target_repo=row["target_repo"],
            base_commit=row["base_commit"],
            branch=row["branch"],
            checkout_path=row["checkout_path"],
            opencode_session_id=row["opencode_session_id"],
            title=row["title"],
            status=row["status"],
            promoted_from_task_id=row["promoted_from_task_id"],
            created_at=row["created_at"],
        )

    def create_assignment(
        self,
        bot_id: str,
        profile_commit: str,
        title: str,
        target_repo: str | None = None,
        base_commit: str | None = None,
        promoted_from_task_id: str | None = None,
    ) -> Assignment:
        if bot_id not in self.bots:
            raise ValueError(f"unknown bot_id: {bot_id}")
        if not profile_commit:
            raise ValueError("profile_commit must be recorded on every assignment")

        bot = self.bots[bot_id]
        if bot.requires_repo and not target_repo:
            raise ValueError(f"bot {bot_id} requires target_repo")
        if target_repo and not base_commit:
            raise ValueError("base_commit must be recorded when target_repo is set")
        if not target_repo and base_commit:
            raise ValueError("base_commit cannot be set when target_repo is omitted")

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            next_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM assignments").fetchone()[0]
            task_id = f"T-{next_seq:03d}"
            slug = task_id.lower()
            actor_name = f"task-{slug}-{bot.id}"
            branch = f"task/{slug}/{bot.id}" if target_repo else None
            checkout_path = "/workspace/repo"

            conn.execute(
                """
                INSERT INTO assignments (
                    task_id, bot_id, profile, profile_commit, actor_name,
                    target_repo, base_commit, branch, checkout_path,
                    opencode_session_id, title, status, promoted_from_task_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 'created', ?, ?)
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
                    checkout_path,
                    title,
                    promoted_from_task_id,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO task_commands (task_id, kind, prompt, created_at) VALUES (?, 'assign', ?, ?)",
                (task_id, title, now),
            )
            row = conn.execute("SELECT * FROM assignments WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_assignment(row)

    def bind_session(self, task_id: str, session_id: str, status: str = "active") -> Assignment:
        with self._connect() as conn:
            conn.execute(
                "UPDATE assignments SET opencode_session_id = ?, status = ? WHERE task_id = ?",
                (session_id, status, task_id),
            )
            row = conn.execute("SELECT * FROM assignments WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown task_id: {task_id}")
        return self._row_to_assignment(row)

    def record_followup(self, task_id: str, prompt: str) -> Assignment:
        """Reuse an existing task, actor, branch, and OpenCode session for a follow-up."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM assignments WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id: {task_id}")
            conn.execute(
                "INSERT INTO task_commands (task_id, kind, prompt, created_at) VALUES (?, 'followup', ?, ?)",
                (task_id, prompt, now),
            )
        return self._row_to_assignment(row)

    def promote_advisor_design(
        self,
        advisor_task_id: str,
        target_bot_id: str,
        target_repo: str,
        base_commit: str,
        profile_commit: str,
        title: str,
    ) -> Assignment:
        """Turn an agreed repo-less advisor design into a separate coding assignment."""
        advisor_task = self.get(advisor_task_id)
        if advisor_task.profile != "advisor" or advisor_task.target_repo is not None:
            raise ValueError(f"{advisor_task_id} is not a repo-less advisor session")
        return self.create_assignment(
            bot_id=target_bot_id,
            profile_commit=profile_commit,
            title=title,
            target_repo=target_repo,
            base_commit=base_commit,
            promoted_from_task_id=advisor_task_id,
        )

    def get(self, task_id: str) -> Assignment:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM assignments WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown task_id: {task_id}")
        return self._row_to_assignment(row)

    def list_commands(self, task_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, task_id, kind, prompt, created_at FROM task_commands WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]
