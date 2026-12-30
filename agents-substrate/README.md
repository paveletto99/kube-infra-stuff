# OpenCode team lab

Run coding assignments in separate Agent Substrate actors, steer them from a
dashboard, and review their pull requests in Gitea. The lab has ten named
coders, a reviewer, and a chat-only advisor. Humans approve and merge PRs.

Run the commands below from `agents-substrate/`.

## Test locally

Use Python 3.13 with PyYAML. These tests use temporary SQLite databases and
simulated actors and Gitea. They require no cluster or model credentials.

```sh
python3 -B -m unittest discover -s orchestrator/tests
python3 -B -m unittest lab_control.test_assignments scripts.test_recover_opencode_actors
```

For [Phase 5A](docs/telegram-adapter.md), install Rust and Cargo as well.
The integration test builds the adapter and runs it against a fake Telegram API
on loopback. It starts no cluster workloads.

```sh
cargo test --locked --manifest-path telegram-adapter/Cargo.toml
python3 -B -m unittest -v scripts.test_telegram_adapter
```

## Open an existing lab

With the `opencode-lab` Kind cluster running and `kubectl` installed, keep this
command running in one terminal:

```sh
./scripts/port-forward.sh
```

Open the [dashboard](http://127.0.0.1:18080) and
[Gitea](http://127.0.0.1:13000). Keep both ports on loopback: the operator
API trusts local access. In another terminal, check connectivity:

```sh
curl -fsS http://127.0.0.1:18080/healthz
```

To try a coding task, choose **New task**, select an available coder and an
unused [orders-api exercise](repos/orders-api/TASKS.md), and enter its
instructions. This uses the configured model provider. For independent checks
on published PRs, run `python3 -B scripts/verify-phase4-checkpoint.py --watch`
on a trusted host with Git and Docker. See the [PR workflow](docs/gitea-pr-review.md)
for check isolation, human corrections, and integration testing.

For a new lab, review the [environment and provider limits](docs/environment.md)
and [pinned versions](versions.env) first. The provisioning scripts change the
cluster. Start with [Kind and Cilium](scripts/bootstrap-cluster.sh) and
[Substrate](scripts/install-substrate.sh). Apply the [namespace](manifests/00-namespace.yaml)
and [Gitea](manifests/10-gitea.yaml) manifests, wait for Gitea, then
[configure accounts](scripts/setup-gitea.sh) and [seed the repositories](scripts/seed-gitea-repos.sh).
Configure the local, ignored `opencode.jsonc` before
[building the actor pool](scripts/setup-opencode-actor.sh) and
[deploying the orchestrator](scripts/deploy-orchestrator.sh).

## How work moves through the lab

- The [orchestrator](orchestrator/app.py) runs as one replica. It stores task,
  session, command, and review state in SQLite on the `orchestrator-data` volume.
  Each task has a FIFO queue. A follow-up reuses the original actor and session.
- [Actors](opencode-actor/) run OpenCode with a pinned [bot profile](repos/bot-profiles/).
  A coding assignment has its own checkout and branch. The task ID and exercise
  ID are independent.
- The [PR inbox](orchestrator/pr_review.py) reconciles Gitea events and reviews
  one revision at a time. A new head needs fresh checks. Read-only PR reviews and
  [operator-authorized corrections](docs/reviewer-corrections.md) are separate.
- The optional [Telegram adapter](docs/telegram-adapter.md) supports `/bots`,
  `/status` and `/tell` for one private chat. Its Deployment defaults to zero
  replicas. The orchestrator owns the polling cursor and reply mappings.

## Monitor and recover

The dashboard and `/healthz` show `review_queue_depth` (revisions waiting for a
reviewer), `oldest_pending_review_seconds` (age since discovery, including checks
and active reviews, or `null` when empty), and `unresolved_commands`.

- **Resume polling** checks for a late reply to a delivered command. Restarting
  the orchestrator also resumes these polls. No prompt is resent. After 30 seconds
  the inbox gives a timed-out PR reviewer one extra polling window. If that also
  expires, use **Resume polling** on the reviewer task. The reviewer holds its
  slot until the turn settles or an operator stops it.
- **Reconcile delivery** checks session history after an uncertain send. Later
  prompts wait behind unresolved work. Inspect the session before issuing a new
  command if the history remains ambiguous.
- **Stop active turn** queues a request for the displayed command. API clients
  should send its `interrupt_target_id` and reuse the same `idempotency_key` on
  retries. Check the command table for the outcome before retrying a failed stop.
- Reconnect a closed dashboard by reopening the port forwards. For crashed
  actors, follow the [recovery procedure](docs/environment.md#recover-crashed-opencode-actors).
  Deleting the Kind cluster removes its local volumes.

See the [lab plan](OpenCode-Lab-TODO.md) for verified checkpoints and remaining
work, including the live Telegram and ten-coder rehearsals.
