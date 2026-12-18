"""Trusted orders-api exercise mappings shared by the orchestrator and independent runner."""

import re

EXERCISES = {
    "T-001": ("retry", "test_t001_retry_limits"),
    "T-002": ("timeout", "test_t002_timeout_conversion"),
    "T-003": ("pagination", "test_t003_pagination_boundaries"),
    "T-004": ("http_status", "test_t004_http_status_classification"),
    "T-005": ("idempotency", "test_t005_idempotency_key"),
    "T-006": ("currency", "test_t006_currency_formatting"),
    "T-007": ("rate_limit", "test_t007_rate_limit"),
    "T-008": ("order_state", "test_t008_order_state"),
    "T-009": ("webhook_sig", "test_t009_webhook_signature"),
    "T-010": ("search_filter", "test_t010_search_filter"),
}


def exercise_paths(exercise: str) -> tuple[str, str]:
    """Resolve an explicit exercise ID independently of the orchestrator's task sequence."""
    if not isinstance(exercise, str) or exercise not in EXERCISES:
        raise ValueError("Select an orders-api exercise from T-001 through T-010")
    module = EXERCISES[exercise][0]
    return f"orders_api/{module}.py", f"tests/test_{module}.py"


def exercise_diff_lines(exercise: str, diff: str) -> set[tuple[str, int]]:
    """Reject unexpected paths and return right-side lines eligible for inline review."""
    allowed = exercise_paths(exercise)
    lines = set()
    path = ""
    position = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            match = re.fullmatch(r"diff --git a/(\S+) b/\1", line)
            if not match or match[1] not in allowed:
                raise ValueError("PR changes files outside the selected exercise")
            path = match[1]
            position = None
        elif line.startswith("@@ "):
            hunk = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if not hunk or not path:
                raise ValueError("Invalid exercise diff hunk")
            position = int(hunk[1])
        elif position is not None and line.startswith((" ", "+")):
            lines.add((path, position))
            position += 1
        elif line.startswith(
            ("rename ", "copy ", "deleted file", "old mode", "Binary ", "GIT binary")
        ) or (line.startswith("new file mode") and line != "new file mode 100644"):
            raise ValueError("Unsupported file change in exercise diff")
    if not any(filename == allowed[0] for filename, _ in lines):
        raise ValueError("No reviewable changes in the assigned module")
    return lines
