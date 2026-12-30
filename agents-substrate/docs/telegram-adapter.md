# Phase 5A · Telegram command delivery

The [Rust adapter](../telegram-adapter/src/poller.rs) accepts new messages from
one allowlisted user in one private chat. Its [Deployment](../manifests/30-telegram-adapter.yaml)
defaults to zero replicas. The dashboard and PR inbox have no Telegram dependency.

| Message | Reply |
|---|---|
| `/bots` | Bot names, latest task IDs and states, with requests for input first |
| `/status T-004` | Task owner, state, PR number and review evidence when available |
| `/tell T-004 Also cover zero timeout` | Original task ID, command ID and queue state |

`/tell` queues a normal follow-up in the task's existing FIFO. Unknown or closed
tasks receive an explanation. Unsupported commands and plain text get usage help.
Other senders, chats, forwarded messages and edits queue no work. Creating tasks,
stopping turns, following reply threads and proactive notifications remain in 5B.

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
reassignment. No live bot, cluster deployment or human merge is part of this test.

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
3. Telegram or orchestrator failures back off. A persistent send failure pauses
   that bot's polling. Use the dashboard to check accepted commands. Telegram
   retains incoming updates for at most 24 hours; a long outage can lose messages
   that never reached the orchestrator.

## Configuration for the later live rehearsal

Keep the adapter off during Phase 5A. Build the two images locally with:

```sh
docker build -t localhost:5000/telegram-adapter:v0.1.0 telegram-adapter
docker build -t localhost:5000/opencode-orchestrator:v0.5.0 -f orchestrator/Dockerfile .
```

The orchestrator build needs `bin/kubectl-ate` from the Substrate installation.
Both images must be available in the Kind registry before rollout. The adapter
needs DNS, HTTPS to `api.telegram.org` and access to the internal orchestrator
service on port 8080. It exposes no inbound port. Applying the new manifest
does not remove a previously deployed standby Service.

Provision the following Kubernetes Secrets in `opencode-lab` through the
operator's secret-management workflow. Never commit values or paste them in logs.

| Secret | Keys | Consumers |
|---|---|---|
| `telegram-bot` | `token`, `user-id`, `chat-id` | Adapter only; both IDs must be positive decimal integers |
| `telegram-adapter-auth` | `credential` | Adapter and orchestrator; use an independent random bearer credential |

Without the shared credential the adapter endpoint rejects requests. Once
configured, the orchestrator restricts the dashboard and other operator routes
to the loopback port forward. Health probes and signed Gitea hooks remain
available. The bearer credential travels over HTTP inside the trusted local lab.
Restart both workloads after rotating the shared credential. Use one replica
and one consumer per token for the live test, after the operator starts the
private conversation. Keep approval and merge in Gitea.
