# orders-api — Ten Independent Lab Tasks

Each task targets a single module under `orders_api/` and its matching test file under `tests/`. All ten tasks start from the same `main` commit and can be implemented and reviewed independently.

## T-001 — Retry policy limits (`orders_api/retry.py`)
Implement `compute_retry_delay_ms(attempt: int, max_attempts: int, base_delay_ms: int = 100, max_delay_ms: int = 5000) -> int | None`:
- `attempt` is 1-based (`1` = first retry).
- Return `None` if `max_attempts <= 0` or `attempt > max_attempts`.
- Raise `ValueError` if `attempt < 1`, `base_delay_ms <= 0`, or `max_delay_ms < base_delay_ms`.
- Otherwise return `min(base_delay_ms * (2 ** (attempt - 1)), max_delay_ms)`.
- **Happy-path example:** `compute_retry_delay_ms(attempt=3, max_attempts=5, base_delay_ms=100, max_delay_ms=5000) == 400`.
- **Boundary example:** `compute_retry_delay_ms(attempt=5, max_attempts=5, base_delay_ms=1000, max_delay_ms=5000) == 5000`, and `compute_retry_delay_ms(attempt=6, max_attempts=5) is None`.

## T-002 — Timeout conversion (`orders_api/timeout.py`)
Implement `timeout_ms_to_seconds(timeout_ms: int, min_seconds: float = 0.1, max_seconds: float = 30.0) -> float`:
- Raise `ValueError` if `timeout_ms <= 0` or `min_seconds <= 0` or `max_seconds < min_seconds`.
- Convert `timeout_ms / 1000.0`, then clamp to `[min_seconds, max_seconds]`.
- **Happy-path example:** `timeout_ms_to_seconds(2500) == 2.5`.
- **Boundary example:** `timeout_ms_to_seconds(50) == 0.1`, `timeout_ms_to_seconds(60000) == 30.0`, and `timeout_ms_to_seconds(0)` raises `ValueError`.

## T-003 — Pagination boundaries (`orders_api/pagination.py`) *(Controlled review exercise)*
Implement `paginate(items: list, page: int, per_page: int) -> dict`:
- Raise `ValueError` if `page < 1` or `per_page < 1` or `per_page > 100`.
- Slice `items[(page - 1) * per_page : page * per_page]`.
- Return `{"items": page_items, "page": page, "per_page": per_page, "total": len(items), "has_next": (page * per_page) < len(items)}`.
- **Happy-path example:** `paginate(list(range(25)), page=2, per_page=10)` returns `items=[10..19]`, `total=25`, `has_next=True`.
- **Boundary example (exact page multiple):** `paginate(list(range(20)), page=2, per_page=10)` MUST return `items=[10..19]`, `total=20`, `has_next=False` (an off-by-one `<=` bug returns `has_next=True` and is caught by the independent acceptance check).

## T-004 — HTTP status classification (`orders_api/http_status.py`)
Implement `classify_status(status_code: int) -> str`:
- Raise `ValueError` if `status_code < 100` or `status_code > 599`.
- Return `"success"` for `200..299`, `"retryable"` for `408`, `429`, and `500..599`, `"redirect"` for `300..399`, and `"client_error"` for all other `400..499` (and `"informational"` for `100..199`).
- **Happy-path example:** `classify_status(200) == "success"`, `classify_status(503) == "retryable"`.
- **Boundary example:** `classify_status(429) == "retryable"`, `classify_status(408) == "retryable"`, `classify_status(499) == "client_error"`, `classify_status(600)` raises `ValueError`.

## T-005 — Idempotency key normalization (`orders_api/idempotency.py`)
Implement `normalize_idempotency_key(raw: str) -> str`:
- Strip leading/trailing whitespace.
- Raise `ValueError` if empty, longer than 64 characters, or containing characters outside `[A-Za-z0-9._:-]`.
- **Happy-path example:** `normalize_idempotency_key("  ord-123:retry_1  ") == "ord-123:retry_1"`.
- **Boundary example:** 64-character key succeeds; 65-character key or `"   "` raises `ValueError`.

## T-006 — Money minor-unit formatting (`orders_api/currency.py`)
Implement `format_cents(cents: int, currency: str = "USD") -> str`:
- Reject non-`int` (including `bool`) with `TypeError`; reject empty or non-3-letter uppercase `currency` with `ValueError`.
- Format exact integer minor units without floating-point drift (e.g., `-5` -> `"-0.05 USD"`).
- **Happy-path example:** `format_cents(12345, "USD") == "123.45 USD"`.
- **Boundary example:** `format_cents(0, "EUR") == "0.00 EUR"` and `format_cents(-5, "USD") == "-0.05 USD"`.

## T-007 — Rate-limit retry window (`orders_api/rate_limit.py`)
Implement `remaining_quota(limit: int, used: int, reset_in_seconds: int) -> dict`:
- Raise `ValueError` if `limit < 0` or `used < 0`.
- Return `{"remaining": max(0, limit - used), "allowed": used < limit, "retry_after": 0 if used < limit else max(0, reset_in_seconds)}`.
- **Happy-path example:** `remaining_quota(100, 40, 30) == {"remaining": 60, "allowed": True, "retry_after": 0}`.
- **Boundary example:** `remaining_quota(100, 100, -5) == {"remaining": 0, "allowed": False, "retry_after": 0}` and `remaining_quota(100, 105, 12) == {"remaining": 0, "allowed": False, "retry_after": 12}`.

## T-008 — Order state machine transitions (`orders_api/order_state.py`)
Implement `can_transition(current: str, target: str) -> bool`:
- Valid states: `pending`, `confirmed`, `shipped`, `delivered`, `cancelled`. Raise `ValueError` on unknown state.
- Allowed transitions: `pending -> confirmed|cancelled`, `confirmed -> shipped|cancelled`, `shipped -> delivered`. Terminal states (`delivered`, `cancelled`) and self-transitions return `False`.
- **Happy-path example:** `can_transition("pending", "confirmed") is True`.
- **Boundary example:** `can_transition("delivered", "cancelled") is False`, `can_transition("pending", "pending") is False`, `can_transition("unknown", "confirmed")` raises `ValueError`.

## T-009 — Webhook HMAC-SHA256 verification (`orders_api/webhook_sig.py`)
Implement `verify_signature(secret: bytes, payload: bytes, header_value: str) -> bool`:
- Accept `"sha256=<64-hex-chars>"` (case-insensitive hex). Return `False` for empty secret, missing prefix, or malformed hex.
- Compare using `hmac.compare_digest`.
- **Happy-path example:** valid `sha256=<digest>` returns `True`.
- **Boundary example:** missing `sha256=` prefix, empty `secret=b""`, or truncated digest returns `False` without raising.

## T-010 — Order date-range & status filter (`orders_api/search_filter.py`)
Implement `filter_orders(orders: list[dict], status: str | None = None, start_date: str | None = None, end_date: str | None = None) -> list[dict]`:
- Dates are ISO `YYYY-MM-DD` strings; inclusive `[start_date, end_date]`.
- Raise `ValueError` if both `start_date` and `end_date` are provided and `start_date > end_date`.
- **Happy-path example:** filtering by `status="confirmed"` and `start_date="2026-01-01", end_date="2026-01-31"` returns matching orders in original order.
- **Boundary example:** `start_date == end_date` includes orders on that exact day; `start_date > end_date` raises `ValueError`; all `None` filters returns a shallow copy of all orders.
