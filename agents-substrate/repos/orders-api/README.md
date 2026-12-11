# orders-api

Local Python 3 (stdlib-only) application repository for the OpenCode team lab.

It provides ten independently testable modules under `orders_api/` so up to ten concurrent OpenCode coders can branch from the same `main` commit and implement separate changes without merge conflicts.

## Running tests

```bash
# Baseline & task unit tests
python3 -m unittest discover -s tests -v

# Independent acceptance check for one task (e.g., T-001)
python3 -m unittest acceptance.test_acceptance.AcceptanceTests.test_t001_retry_limits -v
```

See [TASKS.md](./TASKS.md) for all ten task specifications, happy-path examples, and boundary cases.
