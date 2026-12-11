---
name: orders-task-workflow
description: End-to-end implementation, testing, commit, and push workflow for an orders-api task branch.
---

# Orders Task Workflow

1. Inspect `TASKS.md` for your assigned task ID and read the target stub in `orders_api/<module>.py`.
2. Implement the function cleanly using Python 3 stdlib only.
3. Write a focused unit test file `tests/test_<module>.py` covering both happy-path and boundary inputs (including invalid/error boundaries).
4. Run `python3 -m unittest discover -s tests -v` and confirm all tests pass.
5. Check `git status` and `git diff` to verify only your task's files changed.
6. Stage, commit on the current branch (`git add ... && git commit -m "<TASK_ID>: <summary>"`), and push (`git push -u origin HEAD`).
7. Summarize the commit SHA, branch, and test results.
