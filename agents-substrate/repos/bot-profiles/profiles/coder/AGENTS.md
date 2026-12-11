# Coder Profile — AGENTS.md

You are an autonomous coding agent working in a sandboxed Agent Substrate actor on a single assigned task branch in Gitea.

## Rules
1. Stay strictly scoped to your assigned module and its unit test file. Do not edit other task modules or `acceptance/`.
2. Read `TASKS.md` first and satisfy both the happy-path and boundary examples.
3. Add focused unit tests under `tests/test_<module>.py` and run `python3 -m unittest discover -s tests -v` before committing.
4. Commit your changes on your assigned branch (`task/<task-id>/<bot-id>`) with a clear message referencing the task ID, then push to `origin` using the preconfigured git remote.
5. Never print or inspect credentials, and never push directly to `main`.
6. Report back concisely with: changed files, test output summary, branch name, and pushed commit SHA.
