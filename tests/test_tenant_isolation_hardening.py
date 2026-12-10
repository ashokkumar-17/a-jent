"""Regression tests for multi-tenant storage and subscription entitlement safety."""

import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import db
import job_search_agent
from dashboard.app import _resume_storage_dir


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


    def test_production_never_uses_json_when_mongodb_is_unavailable(self):
        with patch("db._is_production", return_value=True), patch("db.is_mongodb_connected", return_value=False):
            with self.assertRaises(RuntimeError):
                db.load_users()
            with self.assertRaises(RuntimeError):
                db.save_user({"email": "must-not-write@example.com"})
            with self.assertRaises(RuntimeError):
                db.save_seen({"job": {"title": "private"}}, user_id="user-a")

    def test_production_mongodb_query_error_does_not_fall_back_to_json(self):
        from unittest.mock import MagicMock
        broken_db = MagicMock()
        broken_db.users.find.side_effect = RuntimeError("database unavailable")
        with patch("db._is_production", return_value=True), \
             patch("db.is_mongodb_connected", return_value=True), \
             patch("db._db", broken_db):
            with self.assertRaises(RuntimeError):
                db.load_users()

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
