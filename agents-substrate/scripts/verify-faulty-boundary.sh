#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
SRC_REPO="${LAB_DIR}/repos/orders-api"

tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT
cp -a "${SRC_REPO}/." "${tmp_dir}/"

printf '=== 1. Baseline unit tests on untouched orders-api ===\n'
(cd "${tmp_dir}" && python3 -m unittest discover -s tests -v)

printf '\n=== 2. Apply intentionally faulty T-003 boundary (<= instead of <) ===\n'
cat <<'PY' > "${tmp_dir}/orders_api/pagination.py"
"""T-003: Intentionally faulty boundary condition for controlled review exercise."""


def paginate(items: list, page: int, per_page: int) -> dict:
    if page < 1 or per_page < 1 or per_page > 100:
        raise ValueError("invalid pagination parameters")
    start = (page - 1) * per_page
    end = page * per_page
    return {
        "items": items[start:end],
        "page": page,
        "per_page": per_page,
        "total": len(items),
        # Intentional off-by-one defect: <= returns has_next=True on exact multiples.
        "has_next": end <= len(items),
    }
PY

printf -- '--- Naive happy-path check (passes despite boundary bug) ---\n'
(cd "${tmp_dir}" && python3 -c '
from orders_api.pagination import paginate
res = paginate(list(range(25)), page=2, per_page=10)
assert res["items"] == list(range(10, 20)) and res["has_next"] is True
print("Happy-path check PASSED:", res)
')

printf -- '--- Independent acceptance check (must FAIL and expose exact-multiple defect) ---\n'
if (cd "${tmp_dir}" && python3 -m unittest acceptance.test_acceptance.AcceptanceTests.test_t003_pagination_boundaries -v); then
  printf 'ERROR: acceptance check unexpectedly passed on faulty T-003!\n' >&2
  exit 1
else
  printf 'Confirmed: independent acceptance check EXPOSED the planted T-003 boundary defect.\n'
fi

printf '\n=== 3. Fix boundary (<) and confirm independent acceptance check passes ===\n'
sed -i 's/end <= len(items)/end < len(items)/' "${tmp_dir}/orders_api/pagination.py"
(cd "${tmp_dir}" && python3 -m unittest acceptance.test_acceptance.AcceptanceTests.test_t003_pagination_boundaries -v)
printf 'Faulty boundary review exercise verified.\n'
