"""Restricted Telegram operations. Responses never include prompts, chat history or credentials."""

from __future__ import annotations

import re
from collections.abc import Callable

from orchestrator.store import OrchestratorStore

HELP = "Use /bots, /status T-004 or /tell T-004 <instruction>."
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


def telegram_request(store: OrchestratorStore, notify: Callable[[str], None], body: dict) -> dict:
    """Validate one adapter operation, then return only the durable cursor and pending reply."""
    if not isinstance(body, dict) or not _positive_id(body.get("bot_id")):
        raise ValueError("Invalid Telegram bot")
    bot_id, action = body["bot_id"], body.get("action")
    if action == "cursor" and set(body) == {"bot_id", "action"}:
        return store.telegram_cursor(bot_id)
    update_id = body.get("update_id")
    if type(update_id) is not int or not 0 <= update_id < 2**31 - 1:
        raise ValueError("Invalid Telegram update")
    fields = {"bot_id", "update_id", "action"}
    if action == "ignore" and set(body) == fields:
        return store.accept_telegram_update(bot_id, update_id)
    chat_id = body.get("chat_id")
    if not _positive_id(chat_id):
        raise ValueError("Invalid Telegram private chat")
    fields.add("chat_id")
    if action == "ack" and set(body) == fields | {"message_id"} and _positive_id(body["message_id"]):
        return store.acknowledge_telegram_reply(bot_id, update_id, chat_id, body["message_id"])

    task_id = prompt = None
    reply = HELP
    if action == "bots" and set(body) == fields:
        reply = "\n".join(
            f"{b['bot_id']} · {b['current_task_id'] or '—'} · "
            f"{b['attention_state'] if b['attention_state'] != 'none' else b['status']}"
            for b in store.list_bots()
        ) or "No bots registered."
    elif action in ("status", "tell"):
        expected = fields | {"task_id"} | ({"prompt"} if action == "tell" else set())
        if set(body) != expected or not isinstance(body["task_id"], str) or not re.fullmatch(
            r"T-[0-9]{3,16}", body["task_id"]
        ):
            raise ValueError("Invalid Telegram task")
        task_id = body["task_id"]
        if action == "status":
            task_id, reply = _task_status(store, task_id)
        else:
            prompt = body["prompt"]
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4096:
                raise ValueError("Invalid Telegram instruction")
    elif action != "help" or set(body) != fields:
        raise ValueError("Unsupported Telegram operation")

    cursor = store.accept_telegram_update(
        bot_id, update_id, chat_id=chat_id, reply=reply, task_id=task_id, prompt=prompt
    )
    pending = cursor["pending"]
    if pending and pending["update_id"] == update_id and pending["command_id"]:
        notify(store.get_command(pending["command_id"])["task_id"])
    return cursor
