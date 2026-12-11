# bot-profiles

Versioned OpenCode agent profiles and stable bot identity registry for the OpenCode team lab.

Every task assignment records the exact Git commit SHA of this repository (`profile_commit`) so runs are reproducible and auditable.

## Structure

- `registry/bots.yaml` — stable identities for `coder-01`..`coder-10`, `reviewer`, and `advisor`.
- `profiles/coder/` — implementation coder profile (`AGENTS.md`, `skills/orders-task-workflow/SKILL.md`, `opencode.profile.jsonc`).
- `profiles/reviewer/` — independent read-only PR reviewer profile (`AGENTS.md`, `skills/pr-boundary-review/SKILL.md`, `opencode.profile.jsonc`).
- `profiles/advisor/` — repo-less chat-only design advisor profile (`AGENTS.md`, `skills/design-brief/SKILL.md`, `opencode.profile.jsonc`).
