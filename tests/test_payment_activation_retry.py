"""Regression coverage for retrying payment activation after persistence failures."""

import unittest
from unittest.mock import patch

from dashboard.app import _activate_subscription


class TestPaymentActivationRetry(unittest.TestCase):
    def test_failed_entitlement_write_releases_order_claim(self):
        with patch("dashboard.app.IS_PRODUCTION", True), \
             patch("dashboard.app.db.claim_payment_order", return_value=True) as claim, \
             patch("dashboard.app.db.load_users", return_value={}), \
             patch("dashboard.app.db.generate_user_id", return_value="usr_test"), \
             patch("dashboard.app.db.save_user", side_effect=RuntimeError("temporary MongoDB outage")), \
             patch("dashboard.app.db.release_payment_order", return_value=True) as release:
            with self.assertRaisesRegex(RuntimeError, "temporary MongoDB outage"):
                _activate_subscription(
                    email="retry@example.com",
                    name="Retry User",
                    order_id="a_jent_usr_test_0123456789abcdef",
                    payment_id="cashfree-payment-1",
                    amount=75,
                    user_id="usr_test",
                    plan="monthly",
                )

        claim.assert_called_once()
        release.assert_called_once_with("a_jent_usr_test_0123456789abcdef")


if __name__ == "__main__":
    unittest.main()
