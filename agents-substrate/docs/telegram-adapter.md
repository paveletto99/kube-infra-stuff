# Phase 5 · Telegram command delivery and rehearsal

The [Rust adapter](../telegram-adapter/src/poller.rs) accepts new messages from
one allowlisted user in one private chat. Its [Deployment](../manifests/30-telegram-adapter.yaml)
defaults to zero replicas. The dashboard and PR inbox have no Telegram dependency.

| Message | Reply |
|---|---|
| `/bots` | Bot names, latest task IDs and states, with requests for input first |
| `/status T-004` | Task owner, state, PR number and review evidence when available |
| `/tell T-004 Also cover zero timeout` | Original task ID, command ID and queue state |
| `/new coder-04 orders-api T-002: Add timeout handling` | New task and command IDs. The optional exercise prefix enables mapped PR checks. |
| `/ask advisor Explain the retry trade-off` | Queues a question in the operator's repo-less advisor session. Read the answer in the dashboard. |
| `/stop T-004` | Shows the active command and a `/confirm` code valid for two minutes |

`/tell` queues a normal follow-up in the task's existing FIFO. Unknown or closed
tasks receive an explanation. Reply to a task receipt or notification to send
plain text back to that original task, even after a coder is reassigned. Plain
text without a mapped reply shows current targets. Other senders, chats,
forwarded messages and edits queue no work. A confirmation can stop only the
command shown in the original `/stop` reply, even if replayed after restart.

## Repeat the local checkpoint

From `agents-substrate/`, use Python 3.13 with PyYAML and Rust with Cargo
(tested with Rust 1.100.1). Cargo fetches dependencies on the first build.

```sh
cargo test --manifest-path telegram-adapter/Cargo.toml --locked
python3 -B -m unittest -v orchestrator.tests.test_telegram scripts.test_telegram_adapter
```

The [integration test](../scripts/test_telegram_adapter.py) starts the Rust
binary, a loopback Bot API and the orchestrator HTTP handler. It uses temporary
SQLite storage and fake actors and Gitea. The debug build accepts a loopback
`TELEGRAM_TEST_API_URL`; the release binary refuses that setting.

**Local result, 2026-12-30:** the test killed the adapter after accepting
update 16 for `T-001`, before confirming the reply. SQLite retained offset 16
and pending `CMD-0002`. Restart delivered the receipt, stored its message ID
against `T-001` and requested offset 17. Replaying update 16 left one follow-up
in the original actor session. The test also verified that an existing webhook
stops startup. The [store tests](../orchestrator/tests/test_telegram.py) cover
concurrent retries, a transaction rollback, stale acknowledgments and bot
reassignment. The Phase 5B tests also verify that a rate-limited notification
survives a process restart, an old reply follows the original task after
reassignment, and replaying a confirmed stop leaves the next turn running.
The local correction checkpoint uses simulated actor, Gitea and acceptance
results: a correction appears in the dashboard, and exactly one ready notice
names the corrected PR head. No live bot, cluster deployment or human merge is
part of this test.

## Delivery and recovery

Telegram [confirms earlier updates](https://core.telegram.org/bots/api#getupdates)
when `getUpdates` receives a higher offset. Teloxide's default polling helper
manages that offset and can remove an existing webhook. The adapter calls
`teloxide-core` directly, checks `getWebhookInfo` and `getMe`, then long polls
one update at a time with a 25-second timeout.

1. The [adapter endpoint](../orchestrator/telegram.py) accepts a restricted set
   of operations at `POST /api/telegram`. The orchestrator writes the command,
   `telegram:<bot_id>:<update_id>` key and pending receipt in one transaction.
   An intentional silent rejection advances the cursor immediately.
2. The adapter sends any pending reply before polling again. Confirmation saves
   `(bot_id, chat_id, message_id) → task_id` for task-specific replies and advances
   the offset in the same transaction. A lost response can cause a repeated
   Telegram receipt. Replaying the update cannot enqueue a second command.
3. Needs-input, task-failure and PR-ready events are saved for the registered
   chat. A PR-ready notice identifies the reviewed SHA; check the current PR
   before approving. The adapter retries outgoing notices after failures
   without blocking intake. A persistent failure to send a command receipt can
   pause that bot's polling. Use the dashboard to check accepted commands. Telegram
   retains incoming updates for at most 24 hours; a long outage can lose messages
   that never reached the orchestrator.

## Configuration for the later live rehearsal

Use the [lab host runbook](telegram-host-runbook.md) to provision credentials,
roll out one poller, and verify a live correction. The dashboard and other
operator routes are restricted to loopback once the adapter credential is
configured. Health probes and signed Gitea hooks remain available.
