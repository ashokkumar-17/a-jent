"""Regression tests for multi-tenant storage and subscription entitlement safety."""

import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import db
import job_search_agent
from dashboard.app import _resume_storage_dir, _activate_subscription


class TestTenantIsolationHardening(unittest.TestCase):
    def test_json_seen_and_applied_storage_are_user_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen_path = Path(tmp) / "seen_jobs.json"
            applied_path = Path(tmp) / "applied_jobs.json"
            with patch("db.is_mongodb_connected", return_value=False), \
                 patch("db.SEEN_JOBS_FILE", seen_path), \
                 patch("db.APPLIED_JOBS_FILE", applied_path):
                db.save_seen({"job-a": {"title": "A"}}, user_id="user-a")
                db.save_seen({"job-b": {"title": "B"}}, user_id="user-b")
                db.save_applied({"job-a": {"title": "Applied A"}}, user_id="user-a")
                db.save_applied({"job-b": {"title": "Applied B"}}, user_id="user-b")

                self.assertEqual(set(db.load_seen("user-a")), {"job-a"})
                self.assertEqual(set(db.load_seen("user-b")), {"job-b"})
                self.assertEqual(set(db.load_applied("user-a")), {"job-a"})
                self.assertEqual(set(db.load_applied("user-b")), {"job-b"})



    def test_payment_order_claim_is_unique_in_mongodb(self):
        from pymongo.errors import DuplicateKeyError
        from unittest.mock import MagicMock
        mock_db = MagicMock()
        mock_db.payment_orders.insert_one.side_effect = [None, DuplicateKeyError("duplicate")]
        with patch("db.is_mongodb_connected", return_value=True), patch("db._db", mock_db):
            self.assertTrue(db.claim_payment_order("order-1", "a@example.com", "pay-1", 75, "monthly"))
            self.assertFalse(db.claim_payment_order("order-1", "a@example.com", "pay-1", 75, "monthly"))

    def test_duplicate_production_payment_does_not_reactivate_or_extend(self):
        current = {"email": "paid@example.com", "subscription_status": "active", "order_id": "order-1"}
        with patch("dashboard.app.IS_PRODUCTION", True), \
             patch("dashboard.app.db.claim_payment_order", return_value=False), \
             patch("dashboard.app.db.load_users", return_value={"paid@example.com": current}), \
             patch("dashboard.app.load_subscriptions") as load_subscriptions:
            result = _activate_subscription("paid@example.com", "Paid", "order-1", "pay-1", 75)
        self.assertEqual(result, current)
        load_subscriptions.assert_not_called()

    def test_production_never_uses_json_when_mongodb_is_unavailable(self):
        with patch("db._is_production", return_value=True), patch("db.is_mongodb_connected", return_value=False):
            with self.assertRaises(RuntimeError):
                db.load_users()
            with self.assertRaises(RuntimeError):
                db.save_user({"email": "must-not-write@example.com"})
            with self.assertRaises(RuntimeError):
                db.save_seen({"job": {"title": "private"}}, user_id="user-a")


    def test_production_startup_rejects_blank_mongodb_uri(self):
        with patch("db._is_production", return_value=True), \
             patch.dict(os.environ, {"MONGODB_URI": ""}), \
             patch("db.MONGODB_URI", ""):
            with self.assertRaises(RuntimeError):
                db.init_db()

    def test_production_mongodb_query_error_does_not_fall_back_to_json(self):
        from unittest.mock import MagicMock
        broken_db = MagicMock()
        broken_db.users.find.side_effect = RuntimeError("database unavailable")
        with patch("db._is_production", return_value=True), \
             patch("db.is_mongodb_connected", return_value=True), \
             patch("db._db", broken_db):
            with self.assertRaises(RuntimeError):
                db.load_users()

    def test_cycle_stats_json_fallback_is_user_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats_path = Path(tmp) / "cycle_stats.json"
            with patch("db.is_mongodb_connected", return_value=False), patch("db.CYCLE_STATS_FILE", stats_path):
                db.save_cycle_stats([{"timestamp": "2026-12-10T00:00:00+00:00", "new_matches": 3}], user_id="user-a")
                db.save_cycle_stats([{"timestamp": "2026-12-10T00:00:00+00:00", "new_matches": 9}], user_id="user-b")
                self.assertEqual(db.load_cycle_stats("user-a")[-1]["new_matches"], 3)
                self.assertEqual(db.load_cycle_stats("user-b")[-1]["new_matches"], 9)

    def test_scheduler_never_invents_default_subscriber(self):
        with patch("db.load_users", return_value={}):
            self.assertEqual(db.get_all_subscribers(), [])

    def test_scheduler_excludes_expired_and_malformed_entitlements(self):
        now = datetime.now(timezone.utc)
        users = {
            "valid@example.com": {
                "email": "valid@example.com", "subscription_status": "trial",
                "subscription_expires_at": (now + timedelta(days=1)).isoformat(),
            },
            "expired@example.com": {
                "email": "expired@example.com", "subscription_status": "active",
                "subscription_expires_at": (now - timedelta(days=1)).isoformat(),
            },
            "malformed@example.com": {
                "email": "malformed@example.com", "subscription_status": "active",
                "subscription_expires_at": "not-a-date",
            },
            "missing@example.com": {
                "email": "missing@example.com", "subscription_status": "active",
            },
        }
        with patch("db.load_users", return_value=users), patch("db.save_user"):
            subscribers = db.get_all_subscribers()
        self.assertEqual([u["email"] for u in subscribers], ["valid@example.com"])


    def test_global_logs_are_admin_only_in_production(self):
        from dashboard.app import app
        client = app.test_client()
        user = {"email": "regular@example.com"}
        with patch("dashboard.app.IS_PRODUCTION", True), \
             patch("dashboard.app.ADMIN_EMAILS", set()), \
             patch("dashboard.app.get_current_user", return_value=user):
            response = client.get("/api/log")
        self.assertEqual(response.status_code, 403)

        with patch("dashboard.app.IS_PRODUCTION", True), \
             patch("dashboard.app.ADMIN_EMAILS", {"admin@example.com"}), \
             patch("dashboard.app.get_current_user", return_value={"email": "admin@example.com"}):
            response = client.get("/api/log")
        self.assertEqual(response.status_code, 200)

    def test_resume_storage_directories_are_distinct_and_not_user_controlled(self):
        user_a = _resume_storage_dir("../../other-user")
        user_b = _resume_storage_dir("other-user")
        self.assertNotEqual(user_a, user_b)
        self.assertEqual(user_a.parent, user_b.parent)
        self.assertNotIn("..", str(user_a))
        self.assertNotIn("other-user", str(user_a))

    def test_subscription_helper_never_uses_another_account_entitlement(self):
        now = datetime.now(timezone.utc)
        entitled = {
            "user_id": "user-a", "email": "a@example.com",
            "subscription_status": "active",
            "subscription_expires_at": (now + timedelta(days=5)).isoformat(),
        }
        expired = {
            "user_id": "user-b", "email": "b@example.com",
            "subscription_status": "expired",
            "subscription_expires_at": (now - timedelta(days=1)).isoformat(),
        }
        with patch("job_search_agent.db.load_users", return_value={
            "a@example.com": entitled, "b@example.com": expired,
        }), patch("job_search_agent.SUBSCRIPTION_REQUIRED", True):
            self.assertTrue(job_search_agent.check_subscription("user-a"))
            self.assertFalse(job_search_agent.check_subscription("user-b"))
            self.assertFalse(job_search_agent.check_subscription())

    def test_free_notification_signup_is_not_treated_as_paid_expiring_plan(self):
        users = {
            "notify@example.com": {
                "email": "notify@example.com", "subscription_status": "active",
                "plan": "notify",
            }
        }
        with patch("db.load_users", return_value=users):
            subscribers = db.get_all_subscribers()
        self.assertEqual([u["email"] for u in subscribers], ["notify@example.com"])


if __name__ == "__main__":
    unittest.main()
