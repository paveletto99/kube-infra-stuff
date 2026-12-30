"""Restricted Telegram operations. Responses never include prompts, chat history or credentials."""

from __future__ import annotations

import re
from collections.abc import Callable

from orchestrator.exercises import EXERCISES
from orchestrator.store import OrchestratorStore, TelegramAssignment
from orchestrator.substrate_client import GiteaClient

HELP = (
    "/bots · /status T-004 · /tell T-004 <instruction>\n"
    "/new coder-04 orders-api <assignment> · /ask advisor <question> · /stop T-004"
)
UNKNOWN_TASK = "Unknown task. Use /bots to list tasks."


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**52


def _task_status(store: OrchestratorStore, task_id: str) -> tuple[str | None, str]:
    try:
        task = store.get_task(task_id)
    except KeyError:
        return None, UNKNOWN_TASK
    facts = [task_id, task["bot_id"], task["status"]]
    if task["pr_number"]:
        facts.append(f"PR #{task['pr_number']}")
    history = store.pr_history(task_id)
    current = next((r for r in history if r["status"] != "superseded"), None)
    if current:
        facts.append(f"{current['status']} at {current['head_sha'][:12]}")
        if current["review_id"]:
            facts.append(f"review #{current['review_id']}")
        elif prior := next((r for r in reversed(history) if r["review_id"]), None):
            facts.append(f"previously reviewed {prior['head_sha'][:12]}")
    else:
        review = next((r for r in reversed(store.correction_history(task_id))
                       if r["coder_task_id"] == task_id and r["status"] != "reviewing"), None)
        if review:
            facts.append(f"reviewed {review['head_sha'][:12]}")
    return task_id, " · ".join(facts)


def _instruction(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError("Invalid Telegram instruction")
    return value.strip()


def _assignment(store: OrchestratorStore, git: GiteaClient, body: dict) -> tuple[TelegramAssignment | None, str]:
    prompt = _instruction(body["prompt"])
    if body["action"] == "ask":
        return TelegramAssignment("advisor", git.get_branch_sha("bot-profiles", "main"), prompt), ""
    repo = body["repo"]
    coder = body["coder"]
    if repo != "orders-api":
        return None, "Unknown repository alias. Use orders-api."
    if not isinstance(coder, str) or coder not in store.bots or store.bots[coder].profile != "coder":
        return None, "Unknown coder. Use /bots to list coders."
    exercise = None
    if match := re.match(r"^(T-[0-9]+):", prompt):
        exercise = match[1]
        prompt = prompt[match.end():].strip()
        if exercise not in EXERCISES or not prompt:
            return None, "Choose an exercise from T-001 to T-010 and include instructions."
    profile_commit = git.get_branch_sha("bot-profiles", "main")
    base_commit = git.get_branch_sha(repo, "main")
    return TelegramAssignment(coder, profile_commit, prompt, repo, base_commit, exercise), ""


def telegram_request(
    store: OrchestratorStore, notify: Callable[[str], None], body: dict, git: GiteaClient,
) -> dict:
    """Validate one adapter operation, then return only the durable cursor and pending reply."""
    if not isinstance(body, dict) or not _positive_id(body.get("bot_id")):
        raise ValueError("Invalid Telegram bot")
    bot_id, action = body["bot_id"], body.get("action")
    if action == "cursor" and set(body) == {"bot_id", "action"}:
        return store.telegram_cursor(bot_id)
    chat_id = body.get("chat_id")
    if action == "inbox" and set(body) == {"bot_id", "action", "chat_id"} and _positive_id(chat_id):
        return store.telegram_inbox(bot_id, chat_id)
    if action == "ack_notification" and set(body) == {"bot_id", "action", "chat_id", "id", "message_id"}:
        if not all(_positive_id(body[k]) for k in ("chat_id", "id", "message_id")):
            raise ValueError("Invalid Telegram notification acknowledgment")
        return store.acknowledge_telegram_notification(bot_id, chat_id, body["id"], body["message_id"])
    update_id = body.get("update_id")
    if type(update_id) is not int or not 0 <= update_id < 2**31 - 1:
        raise ValueError("Invalid Telegram update")
    fields = {"bot_id", "update_id", "action"}
    if action == "ignore" and set(body) == fields:
        return store.accept_telegram_update(bot_id, update_id)
    if not _positive_id(chat_id):
        raise ValueError("Invalid Telegram private chat")
    fields.add("chat_id")
    if action == "ack" and set(body) == fields | {"message_id"} and _positive_id(body["message_id"]):
        return store.acknowledge_telegram_reply(bot_id, update_id, chat_id, body["message_id"])

    task_id = prompt = None
    assignment = None
    confirmation_code = None
    reply = HELP
    if action == "bots" and set(body) == fields:
        reply = "\n".join(
            f"{b['bot_id']} · {b['current_task_id'] or '—'} · "
            f"{b['attention_state'] if b['attention_state'] != 'none' else b['status']}"
            for b in store.list_bots()
        ) or "No bots registered."
    elif action in ("status", "tell", "stop"):
        expected = fields | {"task_id"} | ({"prompt"} if action == "tell" else set())
        if set(body) != expected or not isinstance(body["task_id"], str) or not re.fullmatch(
            r"T-[0-9]{3,16}", body["task_id"]
        ):
            raise ValueError("Invalid Telegram task")
        task_id = body["task_id"]
        if action == "status":
            task_id, reply = _task_status(store, task_id)
        elif action == "tell":
            prompt = _instruction(body["prompt"])
    elif action == "confirm" and set(body) == fields | {"code"}:
        confirmation_code = body["code"]
        if not isinstance(confirmation_code, str) or not re.fullmatch(r"[a-f0-9]{16}", confirmation_code):
            raise ValueError("Invalid Telegram confirmation")
    elif action == "thread_reply" and set(body) == fields | {"message_id", "prompt"}:
        if not _positive_id(body["message_id"]):
            raise ValueError("Invalid Telegram reply ID")
        task_id = store.telegram_reply_task(bot_id, chat_id, body["message_id"])
        if task_id:
            prompt = _instruction(body["prompt"])
        else:
            reply = "This message is not linked to a task. Use /tell with an explicit task ID."
    elif (action == "new" and set(body) == fields | {"coder", "repo", "prompt"}) or (
        action == "ask" and set(body) == fields | {"prompt"}
    ):
        cursor = store.telegram_cursor(bot_id)
        if not cursor["pending"] and update_id >= cursor["next_offset"]:
            assignment, reply = _assignment(store, git, body)
    elif action == "targets" and set(body) == fields:
        active = [f"{b['current_task_id']} ({b['bot_id']})" for b in store.list_bots()
                  if b["current_task_id"] and b["status"] not in ("closed", "merged")]
        reply = HELP + ("\nTargets: " + ", ".join(active[:12]) if active else "\nNo current tasks.")
    elif action != "help" or set(body) != fields:
        raise ValueError("Unsupported Telegram operation")

    cursor = store.accept_telegram_update(
        bot_id, update_id, chat_id=chat_id, reply=reply, task_id=task_id, prompt=prompt,
        assignment=assignment, stop=action == "stop", confirmation_code=confirmation_code,
    )
    pending = cursor["pending"]
    if pending and pending["update_id"] == update_id and pending["command_id"]:
        notify(store.get_command(pending["command_id"])["task_id"])
    return cursor
