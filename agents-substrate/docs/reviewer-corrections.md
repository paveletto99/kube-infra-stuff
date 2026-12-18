# Reviewer corrections and independent tasks

In the orchestrator dashboard, select a coder task marked **Ready for review**.
Choose **Review & fix**, check the revision, then choose **Start review**.
This authorizes up to two automatic correction requests over the lifetime of
that coder task. The coder can push changes to its existing branch. Approval
and merge stay with the human operator. To let the reviewer assign one
separate task, select **Allow one independent task** before starting.

The equivalent operator request is `POST /api/tasks/{coder_task_id}/review`
with `head_sha` (the full 40-character commit ID) and an optional boolean
`allow_delegation` (default `false`). Repeating the same request returns the
existing review. Changing permission on a recorded revision is rejected.

## Corrections

1. The orchestrator checks the coder session, queue and current Gitea branch.
   It starts a fresh read-only reviewer assignment at the specified commit.
   The reviewer gets the original assignment, the base-to-head diff from the
   public lab repo (up to 64 KiB), and the coder's reported test summary.
   Independent CI results and PR webhooks are outside this workflow.
2. The reviewer returns a JSON object with `decision` and `summary`.
   `no_findings` ends the review. `needs_input` flags the reviewer task for
   the operator. `request_correction` sends the findings through the gateway
   to the original coder's FIFO queue. Ordinary chat and PR comments cannot
   trigger this action.
3. The coder keeps its task, branch, checkout and OpenCode session. A new
   commit triggers a fresh review, including after the second correction.
   If the reviewer still requests changes, the operator takes over. A changed
   or unavailable branch, pending coder work, invalid reviewer output,
   interrupted turn or missing new commit also stops automation.

Review history links both tasks and shows the reviewed SHA, findings or
reason for stopping, and any correction command ID. Use **Queue follow-up**
on the coder task for manual changes. Each reviewer assignment uses an actor
and may occupy a worker slot. The orchestrator preserves actor history.

## Independent tasks

For example, to allow one separate assignment during a review of `T-004`,
send this body to `POST /api/tasks/T-004/review` using the task's current SHA:

```json
{"head_sha": "0123456789abcdef0123456789abcdef01234567", "allow_delegation": true}
```

If the change needs no correction, the reviewer can choose `delegate_task`
and describe an independent `TASKS.md` module and its acceptance criteria
in `summary`. For `orders-api`, start the summary with the new exercise ID
and omit review notes. Missing or multiple exercise IDs require human input.
The orchestrator task number identifies the branch and can differ from the
exercise number. Each review has one decision. Permission applies only to that
revision and expires when the review ends. Automatic re-reviews and new
assignments have no delegation permission of their own.

The orchestrator checks the source branch and queue again, then selects
another registered coder, preferring unused identities. A previously used
coder qualifies only when **all** its tasks are idle, require no attention,
and have no pending, running or unresolved commands. `/api/bots` reports
`available_for_delegation`. The count in the dialog is a snapshot. If the
last coder becomes busy, the review stops at `needs_input`. Open the reviewer
conversation to see the proposal and assign it manually if appropriate.

The orchestrator records the new task, its first command and the review link
in one SQLite transaction. The new task uses the same repository's `main`
commit at assignment time, a fresh branch, actor, checkout and OpenCode
session. The original coder's queue stays unchanged. An available coder
identity does not guarantee a free Substrate worker slot.

Review history links all three tasks. `delegated` means the assignment was
created. `delegation_state` tracks the first command, including failure or
interruption. Open the delegated task to inspect its branch and test report
or start a separate review.

## A2A interface

The orchestrator implements an asynchronous subset of
[A2A 1.0 HTTP+JSON](https://github.com/a2aproject/A2A/blob/v1.0.0/specification/a2a.proto).
The reviewer adapter calls the gateway in-process. The reviewer keeps its
read-only tools and existing network policy. The gateway derives the sender,
recipient, revision and findings from the linked assignment and completed
review command in SQLite.

- `GET /.well-known/agent-card.json` advertises the `request_correction`
  and `delegate_task` skills. `A2A_URL` defaults to `http://localhost:18080/a2a` for the local
  port-forward.
- `POST /a2a/message:send` accepts the same recorded request. Send
  `A2A-Version: 1.0` and `Content-Type: application/a2a+json`. The example
  below illustrates the required values. The message ID is the reviewer
  command ID, and the text must match the persisted summary exactly.
- `GET /a2a/tasks/{id}` returns the A2A status of the coder command.
  `id` is the command ID returned by SendMessage. `contextId` is the
  original coder task ID for corrections or the new task ID for delegation.
  Completion describes the coder turn. Consult `GET /api/tasks/{coder_task_id}?sync=0`
  for review history.

Correction:

```json
{
  "configuration": {"returnImmediately": true},
  "message": {
    "messageId": "CMD-0012",
    "contextId": "T-004",
    "role": "ROLE_USER",
    "metadata": {"headSha": "0123456789abcdef0123456789abcdef01234567"},
    "parts": [{"text": "retry.py:5: include the last attempt."}]
  }
}
```

Independent assignment (omit `contextId` and identify the source in metadata):

```json
{
  "configuration": {"returnImmediately": true},
  "message": {
    "messageId": "CMD-0015",
    "role": "ROLE_USER",
    "metadata": {"sourceTaskId": "T-004", "headSha": "0123456789abcdef0123456789abcdef01234567"},
    "parts": [{"text": "T-002: Implement timeout conversion and boundary tests in the timeout module."}]
  }
}
```

Replays return the same command ID. The gateway rejects altered findings
and destinations. The HTTP interface shares the trusted local operator API;
keep it private. It does not authenticate external agents, accept arbitrary
new assignments, or support streaming or push notifications.
