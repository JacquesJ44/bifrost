import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import MagicMock, patch

from redis.exceptions import ConnectionError as RedisConnectionError

# Ensure app.py can be imported in a test environment.
os.environ.setdefault("REDIS_URI", "redis://localhost:6379/0")
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("MAIL_SERVER", "localhost")
os.environ.setdefault("MAIL_PORT", "25")
os.environ.setdefault("MAIL_USE_TLS", "False")
os.environ.setdefault("MAIL_USERNAME", "test-user")
os.environ.setdefault("MAIL_PASSWORD", "test-pass")
os.environ.setdefault("HEIMDALL_RO_DB_URI", "sqlite:///:memory:")

from app import app as flask_app, evaluate_bot_risk, limiter
import check_limiter


def iso_seconds_ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class RedisDiagnosticTests(unittest.TestCase):
    @patch("check_limiter.load_dotenv")
    @patch("check_limiter.redis.Redis.from_url")
    def test_pings_configured_redis(self, from_url, load_dotenv):
        client = MagicMock()
        from_url.return_value.__enter__.return_value = client
        with patch.dict(os.environ, {"REDIS_URI": "redis://localhost:6379/0"}):
            with redirect_stdout(StringIO()):
                result = check_limiter.main()
        self.assertEqual(result, 0)
        from_url.assert_called_once_with(
            "redis://localhost:6379/0", socket_connect_timeout=5, socket_timeout=5
        )
        client.ping.assert_called_once_with()

    @patch("check_limiter.load_dotenv")
    @patch("check_limiter.redis.Redis.from_url")
    def test_connection_error_does_not_expose_credentials(self, from_url, load_dotenv):
        from_url.side_effect = RedisConnectionError("secret-password")
        output = StringIO()
        with patch.dict(os.environ, {"REDIS_URI": "redis://localhost:6379/0"}):
            with redirect_stderr(output):
                result = check_limiter.main()
        self.assertEqual(result, 1)
        self.assertIn("ConnectionError", output.getvalue())
        self.assertNotIn("secret-password", output.getvalue())


class LimiterOutageTests(unittest.TestCase):
    def test_suspicious_attempts_are_logged_and_rate_limited_when_redis_fails(self):
        client = flask_app.test_client()
        payload = {"website": "filled", "form_loaded_at": iso_seconds_ago(20)}

        with patch.object(limiter.storage, "incr", side_effect=RedisConnectionError("connection reset")):
            with self.assertLogs(level="INFO") as captured:
                responses = [
                    client.post("/api/signup", json=payload, headers={"User-Agent": "python-requests/2.32"})
                    for _ in range(6)
                ]

        self.assertEqual([response.status_code for response in responses], [400] * 5 + [429])
        self.assertEqual(sum("Blocked bot attempt" in line for line in captured.output), 5)


class EvaluateBotRiskTests(unittest.TestCase):
    def run_risk(self, data, user_agent="Mozilla/5.0"):
        with flask_app.test_request_context("/api/signup"):
            return evaluate_bot_risk(data, user_agent)

    def test_legit_browser_submission_is_allowed(self):
        is_bot, reason = self.run_risk(
            {
                "website": "",
                "form_loaded_at": iso_seconds_ago(20),
            },
            "Mozilla/5.0",
        )
        self.assertFalse(is_bot)
        self.assertEqual(reason, "")

    def test_honeypot_only_is_soft_allowed(self):
        is_bot, reason = self.run_risk(
            {
                "website": "autofilled-value",
                "form_loaded_at": iso_seconds_ago(20),
            },
            "Mozilla/5.0",
        )
        self.assertFalse(is_bot)
        self.assertEqual(reason, "")

    def test_extremely_fast_submit_is_blocked(self):
        is_bot, reason = self.run_risk(
            {
                "website": "",
                "form_loaded_at": iso_seconds_ago(1),
            },
            "Mozilla/5.0",
        )
        self.assertTrue(is_bot)
        self.assertIn("extremely fast submit", reason)

    def test_honeypot_plus_fast_submit_is_blocked(self):
        is_bot, reason = self.run_risk(
            {
                "website": "filled",
                "form_loaded_at": iso_seconds_ago(5),
            },
            "Mozilla/5.0",
        )
        self.assertTrue(is_bot)
        self.assertIn("honeypot field filled", reason)
        self.assertIn("fast submit", reason)

    def test_honeypot_plus_non_browser_user_agent_is_blocked(self):
        is_bot, reason = self.run_risk(
            {
                "website": "filled",
                "form_loaded_at": iso_seconds_ago(20),
            },
            "python-requests/2.32",
        )
        self.assertTrue(is_bot)
        self.assertIn("honeypot field filled", reason)
        self.assertIn("non-browser user-agent", reason)

    def test_non_browser_only_is_not_blocked(self):
        is_bot, reason = self.run_risk(
            {
                "website": "",
                "form_loaded_at": iso_seconds_ago(20),
            },
            "python-requests/2.32",
        )
        self.assertFalse(is_bot)
        self.assertEqual(reason, "")

    def test_invalid_form_time_does_not_crash_or_auto_block(self):
        is_bot, reason = self.run_risk(
            {
                "website": "",
                "form_loaded_at": "not-a-timestamp",
            },
            "Mozilla/5.0",
        )
        self.assertFalse(is_bot)
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()
