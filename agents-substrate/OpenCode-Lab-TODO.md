# OpenCode team lab — implementation TODO

**Demo goal.** From Debian on WSL2, supervise ten named OpenCode coders working against one Gitea repository. Send a follow-up to an individual bot from a dashboard or Telegram. One independent reviewer posts a first pass on each PR. The operator works through the reviewed changes in Gitea and makes the merge decisions.

**Status.** Phases 1–3 complete and verified on `opencode-lab` (see [docs/environment.md](./docs/environment.md)); Phases 4–6 describe upcoming work. The first milestone uses two concurrent coders. The full demo gives ten coders one task each and produces ten PRs. Record peak concurrency separately from total tasks completed.

## 1. Establish the local environment

- [x] Record WSL version, Docker daemon context and kernel, CPU architecture, available RAM and disk. Pin kind, Kubernetes, Agent Substrate, Gitea and OpenCode to versions exercised together. *(Recorded in [docs/environment.md](./docs/environment.md) and [versions.env](./versions.env).)*
- [x] Use Substrate’s kind quickstart and counter example. Route a request, suspend the actor, and resume it on the next request. Record the persisted counter value as the first checkpoint. *(Verified `my-counter-1`: `1|1|1` -> sync suspend -> resumed on second worker pod with `2|2|2`.)*
- [x] Deploy Gitea, the orchestrator and the optional Telegram adapter as distinct workloads in the same kind cluster. Use ClusterIP services internally and local port-forwards for the browser. Give Gitea and the single-replica orchestrator persistent storage. *(Deployed in `opencode-lab` with `gitea-data` 5Gi PVC, `orchestrator-data` 1Gi PVC, ClusterIP services, and `scripts/port-forward.sh` for `localhost:13000` & `localhost:18080`.)*
- [x] Set up one model provider for OpenCode. Verify a prompt from inside a Substrate actor, including allowed egress. Record the provider's concurrency limit and a demo spending limit. *(Verified `opencode-smoke` with `model-router/model-router` via `atenet-egress` MITM + `k8s.io` Secret injection returning `OPENCODE_SUBSTRATE_OK`; limits recorded in [docs/environment.md](./docs/environment.md).)*
- [x] Define the resume boundary. Pod restart, actor suspension and closing the browser should preserve the demo. Rebuilding the kind cluster requires a separate restore test if that capability is wanted. *(Documented and pod-restart/actor-suspend persistence verified in [docs/environment.md](./docs/environment.md).)*

**Checkpoint:** a browser on Windows reaches Gitea and the dashboard endpoint; Debian can resume a stateful actor. *(Verified; run `./agents-substrate/scripts/port-forward.sh` to open Gitea at `http://localhost:13000` and the dashboard at `http://localhost:18080`.)*

## 2. Prepare the repos, actors and task identities

- [x] Create a local Gitea application repo with ten independently testable changes. Examples include retry limits, timeout conversion, pagination boundaries and HTTP status handling. Give each task a happy-path and a boundary example. *(Created `opencode-lab/orders-api` at `main=564be7e9` from [repos/orders-api/](./repos/orders-api) with `T-001`..`T-010` specs in [TASKS.md](./repos/orders-api/TASKS.md).)*
- [x] Reserve one change with an intentionally faulty boundary condition for a controlled review exercise. Verify that the independent acceptance check exposes it. *(Reserved `T-003` `orders_api/pagination.py`; verified via [verify-faulty-boundary.sh](./scripts/verify-faulty-boundary.sh) that happy-path passes while [test_acceptance.py](./repos/orders-api/acceptance/test_acceptance.py) catches the exact-multiple `has_next` off-by-one.)*
- [x] Create a versioned bot-profiles repo with coder, reviewer and optional chat-advisor profiles. Give each profile its own AGENTS.md, skills and tool permissions. Record the profile commit on each assignment. *(Created `opencode-lab/bot-profiles` at `main=3a00d056` from [repos/bot-profiles/](./repos/bot-profiles) with `coder`, `reviewer`, `advisor` profiles and `profile_commit` recorded on every assignment.)*
- [x] Give coder-01 through coder-10 stable identities. Give each assignment a separate task ID, actor, checkout, OpenCode session and branch. Record the target repo and base commit. A follow-up reuses the task; a new assignment gets a new task. *(Defined in [bots.yaml](./repos/bot-profiles/registry/bots.yaml) and enforced by [assignments.py](./lab_control/assignments.py) + [test_assignments.py](./lab_control/test_assignments.py).)*
- [x] Make the target repo optional. Test a chat-only advisor in an empty workspace with its profile loaded; keep chat history and allow the operator to turn an agreed design into a separate coding assignment. *(Verified `task-t-003-advisor` retained history across sync suspend/resume with 0 branches/PRs and promoted to `T-004`.)*

**Checkpoint:** two coders starting from the same commit can edit and push separate branches; the advisor can chat without creating a PR. *(Verified via [verify-phase2-checkpoint.py](./scripts/verify-phase2-checkpoint.py): `coder-01` pushed `task/t-001/coder-01` (`1842ba6b`) and `coder-02` pushed `task/t-002/coder-02` (`8ed1b921`), both from `564be7e9` and passing independent acceptance; `advisor` chatted across suspend/resume with 0 branches/PRs.)*

## 3. Build the orchestrator and the two-bot dashboard

- [x] Give one orchestrator ownership of assignments, queued commands and task state. For a single local replica, use SQLite on a persistent volume. Store bot/task/session mappings, profile and commit IDs, branch/PR references, command IDs and review revisions. *(Implemented in [orchestrator/store.py](./orchestrator/store.py) on `/data/orchestrator.db` PVC `orchestrator-data`.)*
- [x] Define a shared command interface for listing bots, creating a task, querying status, sending a follow-up and interrupting an active turn. Return a stable command ID as soon as the command is durably queued; track delivery and completion separately. *(Implemented in [orchestrator/app.py](./orchestrator/app.py): `/api/bots`, `/api/tasks`, `/api/tasks/{id}`, `/api/tasks/{id}/commands`, `/api/tasks/{id}/interrupt`, `/api/commands/{id}` returning `CMD-xxxx` immediately with separate `delivery_state` & `completion_state`.)*
- [x] Run OpenCode in server mode inside each actor. Route a command through Substrate to its recorded session. Keep FIFO order per task. A busy bot can queue a follow-up; interrupt-and-send is an explicit operator action. *(In-cluster mTLS `CONNECT` router client in [orchestrator/substrate_client.py](./orchestrator/substrate_client.py) + per-task FIFO worker & explicit `interrupt_and_send` in [orchestrator/worker.py](./orchestrator/worker.py).)*
- [x] Treat a transport timeout after sending a command as an uncertain result. Reconcile it against session history before retrying; surface unresolved delivery to the operator. *(Implemented in `TaskCoordinator._reconcile_uncertain_command` and verified in [test_orchestrator.py](./orchestrator/tests/test_orchestrator.py).)*
- [x] Build a small dashboard with a bot list, a selected chat, branch/PR link and last test result. Surface “Needs input” and “Ready for review.” Recover conversation history on reconnect. *(Implemented in [orchestrator/static/index.html](./orchestrator/static/index.html); served at `http://localhost:18080` via [port-forward.sh](./scripts/port-forward.sh).)*
- [x] Submit an instruction to bot A while bot B is editing. Verify that only A receives it. Restart the coordinator mid-run and recover the same task, branch and session. *(Verified live via [verify-phase3-checkpoint.py](./scripts/verify-phase3-checkpoint.py): `STEER_A_ONLY` delivered only to `coder-04` (`T-001`) while `coder-05` (`T-002`) edited; mid-run `rollout restart` (`boot_count` `3 -> 4`) recovered identical tasks, branches, and OpenCode sessions.)*

**Checkpoint:** the two-bot workflow survives an operator disconnect and supports steering a running task. *(Verified end-to-end.)*

## 4. Make Gitea the review inbox

- [ ] Publish one PR per coding task. Keep a stable branch-to-task mapping so retries or corrections update the same PR. Use independent branches targeting main; introduce a stacked PR only for a known dependency.
- [ ] Register a signed in-cluster webhook for PR creation and new commits. Verify the signature, persist the event and enqueue the PR revision. Give the reviewer a fresh session per PR and one active review slot initially.
- [ ] Give the reviewer the task criteria, exact diff, relevant context and observed CI results. Have it post a short summary and actionable line comments through the Gitea review API, tied to the reviewed commit. Use a comment review; the operator approves.
- [ ] Key reviews by repo, PR number and head SHA. Reconcile an existing submission on replay. On a new push, clear the ready label, review the new revision and confirm its head is still current before setting the label again. Reconcile missed events on startup.
- [ ] Filter open PRs by ready-for-human and sort oldest first. Test requesting a change from the PR: a human mention routes to the owning coding session, a bot-authored review alone does not start an endless fix loop.
- [ ] Have the human merge one PR and run the integration checks for the next candidate against the updated main. Treat a merge queue as a separate experiment. Verify the pinned Gitea release and required merge-group CI support before enabling it.

**Checkpoint:** a human can review every PR from Gitea, identify the planted defect, steer the author and see a fresh review on the corrected commit.

## 5. Add an optional Rust Telegram adapter

- [ ] After the dashboard command path works, deploy telegram-adapter as a single-replica Rust Deployment alongside the orchestrator. Use Tokio, teloxide and an HTTP client. Enable or disable it with a deployment setting; the dashboard and PR workflow should operate independently.
- [ ] Register one Telegram bot with BotFather. Provide its token to the adapter through a Kubernetes Secret. Permit outbound HTTPS to Telegram and authenticated calls to the orchestrator's internal service. Give the adapter its own credential scoped to the operator commands. Model and Gitea credentials stay with the components that use them.
- [ ] Start with one operator in a private chat. Allowlist numeric Telegram user and chat IDs and map them to an orchestrator operator ID. The operator starts the conversation once. Do not put tokens in source control, logs or Telegram replies.
- [ ] Use getUpdates long polling. Run one active poller for the token and check for a previously registered webhook at setup. This works on a WSL laptop with outbound internet and needs no public ingress. A laptop offline for more than Telegram's update retention can miss commands; the dashboard remains the durable place to verify accepted work.
- [ ] Provide these commands and show concise replies identifying the target. The names below are the proposed lab interface.

| Operator message | Expected behavior |
|---|---|
| /bots | List bot names, task IDs and states; place requests for human input first. |
| /new coder-04 orders-api Add timeout handling | Ask the orchestrator for a new assignment using a configured repo alias. Reply with the new task ID. |
| /tell T-004 Also cover zero timeout | Send a follow-up to the existing task’s OpenCode session. Reply with the command ID and queued/delivered state. |
| /status T-004 | Show the owner, state, reviewed commit if available, and PR number. |
| /ask advisor Explain the retry trade-off | Route a private chat message to the operator’s advisor session without a checkout. |
| /stop T-004 | Confirm the specific task, then interrupt its active turn. Preserve its checkout and conversation. |

- [ ] Make addressing explicit: reject unknown or ambiguous task IDs. Associate replies to bot questions with (chat ID, Telegram message ID, task ID); a reply to an old thread must still target its original task. On an ambiguous free-text message, show the available targets.
- [ ] Generate an idempotency key from the Telegram bot identity and update_id. Have the orchestrator persist the command and key together. Advance the polling offset only after durable acceptance or intentional rejection. On restart, resume from the persisted cursor and return the prior command ID for a replay. Verify the polling library's acknowledgment behavior before choosing its high-level dispatcher.
- [ ] Send concise replies and notifications for needs-input, task failure and PR-ready events. Persist pending notifications; handle rate limits and failed delivery. Show PR numbers with the reviewed commit. Include a browser link only if the operator's device can reach that URL; a phone cannot use the laptop's localhost.
- [ ] Test both directions, an unauthorized sender, an adapter restart after acceptance, a duplicate update, Telegram being unavailable and an old reply after the coder has a new assignment. Keep approval and merge in Gitea for this demo.

**Checkpoint:** send a correction by Telegram, see the same message in the dashboard, get a PR-ready reply and inspect the resulting commit in Gitea. Replaying the incoming update produces one accepted instruction.

## 6. Rehearse ten coders and resume after interruption

- [ ] Create ten assignments and branches against the same base commit. Begin with two active coders and one reviewer; increase the active cap to four and then ten as WSL memory, test time and provider limits allow. Record the actual number running at once.
- [ ] Capture a small scoreboard: distinct tasks and PRs, latest heads reviewed, age of the oldest unreviewed PR, tasks waiting on a human, duplicate commands and provider throttling.
- [ ] Pause one actor while another continues. Restart the orchestrator and Telegram adapter, reconnect the dashboard, and reconcile tasks, PRs and reviews from durable state. Confirm there are no duplicate PRs or duplicate reviews for the same revision.
- [ ] Demonstrate one dashboard instruction and one Telegram instruction reaching different bots. Correct the deliberately faulty PR, replay a webhook, and process the ready-for-human list in Gitea.
- [ ] Record the demo outcome: ten distinct PRs, first-pass review on each current head, human disposition for each PR, delivery evidence for both channels, and any cap that limited simultaneous execution.

**Suggested build order:** complete the two-bot path and Gitea review first. Add Telegram as a second client of that proven command interface, then run the ten-task rehearsal. Keep HyperAgent as a future experiment for a specific sandboxed JavaScript workload.

## Implementation references

- [Agent Substrate development quickstart](https://github.com/agent-substrate/substrate#quickstart-development)
- [OpenCode server and session API](https://opencode.ai/docs/api/) and [actor profiles and skills](https://opencode.ai/docs/skills/)
- [Gitea webhooks](https://docs.gitea.com/usage/repository/webhooks/), [PR review API](https://docs.gitea.com/api/operations/repo-create-pull-review/) and [protected branches in the development documentation](https://docs.gitea.com/next/usage/access-control/protected-branches/)
- [Telegram Bot API and long polling](https://core.telegram.org/bots/api#getupdates), [BotFather](https://core.telegram.org/bots/features#botfather) and [teloxide for Rust](https://docs.rs/teloxide/latest/teloxide/)
