"""Regression tests for legacy subscription migration boundaries."""

import unittest
from unittest.mock import patch

from dashboard.app import _backfill_subscribers


class TestSubscriptionBackfill(unittest.TestCase):
    def test_production_skips_legacy_json_backfill(self):
        # Production must use the database as its source of truth. Reading a
        # local subscriptions.json here could resurrect expired entitlements.
        with patch("dashboard.app.IS_PRODUCTION", True), \
             patch("dashboard.app.db.load_users") as load_users:
            _backfill_subscribers()

        load_users.assert_not_called()


if __name__ == "__main__":
    unittest.main()
