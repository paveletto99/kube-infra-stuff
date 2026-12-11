"""Independent acceptance checks for all ten orders-api tasks (T-001 .. T-010)."""

import hashlib
import hmac
import unittest

from orders_api import (
    currency,
    http_status,
    idempotency,
    order_state,
    pagination,
    rate_limit,
    retry,
    search_filter,
    timeout,
    webhook_sig,
)


class AcceptanceTests(unittest.TestCase):
    def test_t001_retry_limits(self):
        self.assertEqual(retry.compute_retry_delay_ms(1, 5, 100, 5000), 100)
        self.assertEqual(retry.compute_retry_delay_ms(3, 5, 100, 5000), 400)
        self.assertEqual(retry.compute_retry_delay_ms(5, 5, 1000, 5000), 5000)
        self.assertIsNone(retry.compute_retry_delay_ms(6, 5, 100, 5000))
        self.assertIsNone(retry.compute_retry_delay_ms(1, 0, 100, 5000))
        with self.assertRaises(ValueError):
            retry.compute_retry_delay_ms(0, 5)
        with self.assertRaises(ValueError):
            retry.compute_retry_delay_ms(1, 5, base_delay_ms=100, max_delay_ms=50)

    def test_t002_timeout_conversion(self):
        self.assertEqual(timeout.timeout_ms_to_seconds(2500), 2.5)
        self.assertEqual(timeout.timeout_ms_to_seconds(50), 0.1)
        self.assertEqual(timeout.timeout_ms_to_seconds(60000), 30.0)
        with self.assertRaises(ValueError):
            timeout.timeout_ms_to_seconds(0)
        with self.assertRaises(ValueError):
            timeout.timeout_ms_to_seconds(-10)

    def test_t003_pagination_boundaries(self):
        # Happy path
        res = pagination.paginate(list(range(25)), page=2, per_page=10)
        self.assertEqual(res["items"], list(range(10, 20)))
        self.assertEqual(res["total"], 25)
        self.assertTrue(res["has_next"])

        # Exact-multiple boundary (exposes off-by-one `page * per_page <= total`)
        exact = pagination.paginate(list(range(20)), page=2, per_page=10)
        self.assertEqual(exact["items"], list(range(10, 20)))
        self.assertEqual(exact["total"], 20)
        self.assertFalse(exact["has_next"], "Exact page multiple must set has_next=False")

        # Empty list boundary
        empty = pagination.paginate([], page=1, per_page=10)
        self.assertEqual(empty["items"], [])
        self.assertFalse(empty["has_next"])

        with self.assertRaises(ValueError):
            pagination.paginate([1, 2], page=0, per_page=10)
        with self.assertRaises(ValueError):
            pagination.paginate([1, 2], page=1, per_page=101)

    def test_t004_http_status_classification(self):
        self.assertEqual(http_status.classify_status(100), "informational")
        self.assertEqual(http_status.classify_status(200), "success")
        self.assertEqual(http_status.classify_status(302), "redirect")
        self.assertEqual(http_status.classify_status(408), "retryable")
        self.assertEqual(http_status.classify_status(429), "retryable")
        self.assertEqual(http_status.classify_status(499), "client_error")
        self.assertEqual(http_status.classify_status(503), "retryable")
        with self.assertRaises(ValueError):
            http_status.classify_status(600)

    def test_t005_idempotency_key(self):
        self.assertEqual(
            idempotency.normalize_idempotency_key("  ord-123:retry_1  "),
            "ord-123:retry_1",
        )
        self.assertEqual(idempotency.normalize_idempotency_key("a" * 64), "a" * 64)
        with self.assertRaises(ValueError):
            idempotency.normalize_idempotency_key("   ")
        with self.assertRaises(ValueError):
            idempotency.normalize_idempotency_key("a" * 65)
        with self.assertRaises(ValueError):
            idempotency.normalize_idempotency_key("bad key!")

    def test_t006_currency_formatting(self):
        self.assertEqual(currency.format_cents(12345, "USD"), "123.45 USD")
        self.assertEqual(currency.format_cents(0, "EUR"), "0.00 EUR")
        self.assertEqual(currency.format_cents(-5, "USD"), "-0.05 USD")
        with self.assertRaises(TypeError):
            currency.format_cents(True, "USD")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            currency.format_cents(100, "usd")

    def test_t007_rate_limit(self):
        self.assertEqual(
            rate_limit.remaining_quota(100, 40, 30),
            {"remaining": 60, "allowed": True, "retry_after": 0},
        )
        self.assertEqual(
            rate_limit.remaining_quota(100, 100, -5),
            {"remaining": 0, "allowed": False, "retry_after": 0},
        )
        self.assertEqual(
            rate_limit.remaining_quota(100, 105, 12),
            {"remaining": 0, "allowed": False, "retry_after": 12},
        )
        with self.assertRaises(ValueError):
            rate_limit.remaining_quota(-1, 0, 10)

    def test_t008_order_state(self):
        self.assertTrue(order_state.can_transition("pending", "confirmed"))
        self.assertTrue(order_state.can_transition("confirmed", "cancelled"))
        self.assertFalse(order_state.can_transition("delivered", "cancelled"))
        self.assertFalse(order_state.can_transition("pending", "pending"))
        with self.assertRaises(ValueError):
            order_state.can_transition("unknown", "confirmed")

    def test_t009_webhook_signature(self):
        secret = b"whsec_test"
        payload = b'{"pr":1}'
        sig = hmac.new(secret, payload, hashlib.sha256).hexdigest()
        self.assertTrue(webhook_sig.verify_signature(secret, payload, f"sha256={sig}"))
        self.assertTrue(webhook_sig.verify_signature(secret, payload, f"sha256={sig.upper()}"))
        self.assertFalse(webhook_sig.verify_signature(secret, payload, sig))
        self.assertFalse(webhook_sig.verify_signature(b"", payload, f"sha256={sig}"))
        self.assertFalse(webhook_sig.verify_signature(secret, payload, "sha256=deadbeef"))

    def test_t010_search_filter(self):
        orders = [
            {"id": "1", "status": "confirmed", "date": "2026-01-01"},
            {"id": "2", "status": "pending", "date": "2026-01-15"},
            {"id": "3", "status": "confirmed", "date": "2026-01-31"},
            {"id": "4", "status": "confirmed", "date": "2026-02-01"},
        ]
        res = search_filter.filter_orders(
            orders, status="confirmed", start_date="2026-01-01", end_date="2026-01-31"
        )
        self.assertEqual([o["id"] for o in res], ["1", "3"])
        same_day = search_filter.filter_orders(
            orders, start_date="2026-01-15", end_date="2026-01-15"
        )
        self.assertEqual([o["id"] for o in same_day], ["2"])
        self.assertEqual(len(search_filter.filter_orders(orders)), 4)
        with self.assertRaises(ValueError):
            search_filter.filter_orders(orders, start_date="2026-02-01", end_date="2026-01-01")


if __name__ == "__main__":
    unittest.main()
