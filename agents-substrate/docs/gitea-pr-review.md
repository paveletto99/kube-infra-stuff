# Phase 4 · Gitea review inbox

The lab publishes independent `orders-api` branches to `main`. `coder-bot` opens
the PR. The orchestrator uses the existing lab administration account for webhook
registration, labels and `COMMENT` submissions. Review actors remain read-only.
Only the human operator approves and merges. There is no merge endpoint in the
orchestrator.

## Operate the inbox

1. Use the [dashboard](http://localhost:18080) to create an `orders-api` coding
   task. Pick the exercise from `TASKS.md` independently of the task number.
   With `PR_AUTO_PUBLISH=1`, a successful turn on a mapped task schedules
   publication. With `0`, use **Publish PR**. An older, unmapped task always
   requires manual selection. Confirm the branch and commit before submitting.
2. Keep both loopback forwards open and run the independent checks from
   `agents-substrate` on a trusted operator host with Python 3.13, Git supporting
   `merge-tree --write-tree`, and Docker. The lab repository is publicly
   readable on the local Gitea instance. No write credentials are needed.

   ```sh
   python3 -B scripts/verify-phase4-checkpoint.py --watch
   ```

   Omit `--watch` for one sweep. Append task IDs to restrict the runner to
   specific PRs. Stop with Ctrl+C. Missing evidence leaves a revision in
   `awaiting_checks`. The runner fetches the named branch, verifies the full
   SHA and changed paths, exports Python source and tests from Git blobs and
   supplies the local trusted acceptance test. Unit tests and the selected
   acceptance case run in separate, disposable, network-disabled containers
   with read-only filesystems. Only the status and test names go back to the
   orchestrator. The report endpoint trusts loopback access via `kubectl
   port-forward`; keep the lab and its operator API private.
3. In [Gitea](http://localhost:13000/opencode-lab/orders-api/pulls), filter open
   PRs by `ready-for-human` and sort oldest first. Compare the reviewed commit
   with the current PR head, read the independent result and inspect any inline
   findings. The label is advisory. New pushes invalidate it. A failed check,
   actionable finding or unresolved change request keeps the PR out of the queue.
4. For a correction, post a new **conversation comment** starting with the
   owning bot ID, e.g. `@coder-07 Fix has_next on exact page multiples and add
   the regression test. Run tests and push the same branch.` Only allowlisted
   human accounts can do this. Edits, review events and bot comments do not
   authorize commands. A comment ID queues at most one follow-up for the
   original task, actor and session. Keep the runner active for the next push.
   A2A corrections and independent delegation still use their own
   [explicit consent flow](./reviewer-corrections.md).
5. Capture the evidence before and after each operator decision. After a human
   merge, run the integration check for the next PR. The integration command
   creates a temporary local tree and reports the base and candidate SHAs. It
   never updates refs on Gitea or replaces the independent PR evidence.

   ```sh
   python3 -B scripts/verify-phase4-checkpoint.py --show T-005 T-010
   python3 -B scripts/verify-phase4-checkpoint.py --integration T-005
   ```

## Deployment and recovery

- Use the existing single-replica `Recreate` Deployment and SQLite PVC. The
  [deploy script](../scripts/deploy-orchestrator.sh) creates `gitea-review-hook`
  once, then reuses it. Keep the hook secret stable. On a deliberate rotation,
  update the matching Gitea hook and restart the orchestrator together. The
  registration check verifies the URL, subscription and active flag; a signed
  delivery verifies the shared secret.
- Set ConfigMap `gitea-review-operators`, key `user-ids`, to comma-separated
  numeric IDs of verified human operators in `opencode-lab`. Reload the
  Deployment after a change. Missing configuration disables comment steering.
  The pilot allows only the verified `lab-admin` account (ID 1).
- Check `/healthz` for `gitea_hook_registered`. PR creation and push events
  wake the inbox. Startup and a 30-second sweep reconcile tracked PRs from
  Gitea, including missed pushes. A failed comment delivery needs redelivery
  from Gitea. Do not paste the webhook secret into a command or a report.
- A retry looks up the exact head branch and `main` before creating a PR.
  An ambiguous match or closed PR requires operator action. Review submissions
  carry a repository, PR and SHA marker so a lost response can be reconciled
  before retrying. Inspect `pr_error` and `pr_reviews` at
  `GET /api/tasks/{task_id}?sync=0`. Invalid reviewer output leaves the
  revision in `needs_input`. A new commit starts a fresh review.
- After branch deletion, Gitea can show `refs/pull/<number>/head` in place of
  the source branch. For a closed PR, the inbox matches this exact ref and
  `head.label` against the recorded assignment. Only Gitea's `merged` flag
  marks a task merged. `--show` includes historical checks and labels for
  closed PRs; `ready_for_human` reports whether the PR is currently eligible.
  Routine sweeps skip closed tasks. No branch restoration or reopening is automatic.
- One PR review runs at a time. A completed actor can still occupy a worker.
  Verify the turn is idle and its messages are mirrored, then use the
  [synchronous suspension procedure](./environment.md) to free capacity.
  A live actor request can resume it.

## Live checkpoint · 2026-12-18

`opencode-lab/orders-api`, base `564be7e98aba07c2fe47c3185c221463955e57e8`.
Both pilots retained their original PR numbers and a single review through
repeated publication and the orchestrator rollout from boot 12 to 13.

| Task / exercise | PR | Head | Independent checks | Review command / ID |
|---|---|---|---|---|
| T-010 / T-006 | [#1](http://localhost:13000/opencode-lab/orders-api/pulls/1) | `41af7189bc337fb0fb1301b6ac956af29e387266` | Unit and currency passed | CMD-0026 / 2 |
| T-005 / T-007 | [#2](http://localhost:13000/opencode-lab/orders-api/pulls/2) | `cb142e044967795a0d7bd3b8fd595e2dede8bab5` | Unit and rate limit passed | CMD-0025 / 1 |
| T-013 / T-003 | [#3](http://localhost:13000/opencode-lab/orders-api/pulls/3) | `b9a39c95c8c12d0718f2a5156dba397d820aae4e` | Unit passed, pagination failed | CMD-0028 / 3 |
| T-013 / T-003 | [#3](http://localhost:13000/opencode-lab/orders-api/pulls/3) | `b661717dc2e0695f90bf615bfbd383a9f0944ba2` | Unit and pagination passed | CMD-0030 / 4 |

The initial receiver accepted both signed PR creation events but rejected
additional Gitea review and label events. The revised receiver handles these as
reconciliation signals. The live run then accepted signed push, PR creation,
comment, synchronization, review and label deliveries.

The mapped pagination task published automatically. Reviewer T-014 flagged
`orders_api/pagination.py:17` and explained why page 2 of 20 items at 10 per
page must return `has_next=False`. PR #3 had no ready label. The operator
authorized [comment 10](http://localhost:13000/opencode-lab/orders-api/pulls/3#issuecomment-10).
The single follow-up `CMD-0029` used the same actor, session and
`task/t-013/coder-07` branch. The coder changed `<=` to `<` and added a
regression test. Reviewer T-015 reviewed the corrected revision and PR #3
received `ready-for-human`. Duplicate comment delivery and lost write responses
were exercised in [automated tests](../orchestrator/tests/test_pr_review.py).

Gitea returned #1, #2 and #3 in oldest-first order for the open ready filter.
Each passed a local integration check against the original base. Post-merge
verification still requires a human merge.

### Subsequent closure

PRs #1, #2 and #3 were closed without merging, and all three source branches
were deleted. Their archived heads still match the reviewed SHAs above.
`orders-api/main` remained at `564be7e98aba07c2fe47c3185c221463955e57e8`.
The operator chose to keep them closed. The closed-PR fix was verified using
read-only Gitea data and a temporary SQLite store. No post-merge integration
result exists for this run.
