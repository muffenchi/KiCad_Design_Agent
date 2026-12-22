import unittest
from pathlib import Path
from unittest.mock import patch

import ai


class FakeResponse:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.data


class FakeCheckClient:
    def __init__(self, *, info=None, provider_error=None, mcp_error=None):
        self.info = info if info is not None else {"version": "test-version"}
        self.provider_error = provider_error
        self.mcp_error = mcp_error
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, path, *, json=None, params=None):
        self.calls.append((method, path, params))
        if path == "info":
            return FakeResponse(self.info)
        if path == "provider":
            if self.provider_error:
                raise self.provider_error
            return FakeResponse({"data": [{"id": "test-provider"}]})
        if path == "mcp":
            if self.mcp_error:
                raise self.mcp_error
            return FakeResponse({"data": [
                {"name": "copper", "status": {"status": "connected"}},
            ]})
        raise AssertionError(f"Unexpected API path: {path}")


class ConnectionDiagnosticsTests(unittest.TestCase):
    def test_log_url_redacts_credentials_and_query(self):
        self.assertEqual(ai._safe_url("http://user:secret@localhost:4096/api?token=hidden"),
                         "http://localhost:4096/api")

    def test_client_uses_authenticated_v2_api(self):
        original_username, original_password = ai.SERVER_USERNAME, ai.SERVER_PASSWORD
        try:
            ai.configure_auth("test-password", "test-user")
            with patch("ai.httpx.Client") as http_client:
                ai.client(timeout=12)

            http_client.assert_called_once_with(
                base_url="http://127.0.0.1:4096/api/",
                timeout=12,
                auth=("test-user", "test-password"),
            )
        finally:
            ai.configure_auth(original_password, original_username)

    def test_check_reports_server_health_failure(self):
        with patch("ai.client", side_effect=ConnectionError("connection refused")):
            result = ai.check()

        self.assertFalse(result["available"])
        self.assertEqual(result["stage"], "server health")
        self.assertIn("connection refused", result["error"])

    def test_check_separates_provider_and_mcp_failures(self):
        fake = FakeCheckClient(provider_error=RuntimeError("provider check failed"),
                               mcp_error=RuntimeError("MCP check failed"))
        with patch("ai.client", return_value=fake):
            result = ai.check(r"C:\project")

        self.assertTrue(result["available"])
        self.assertEqual(result["directory"], str(Path(r"C:\project").resolve()))
        self.assertIn("provider check failed", result["provider_error"])
        self.assertIn("MCP check failed", result["mcp_error"])

    def test_check_uses_v2_api_and_returns_provider_and_mcp_status(self):
        fake = FakeCheckClient()
        with patch("ai.client", return_value=fake):
            result = ai.check(r"C:\project")

        self.assertTrue(result["available"])
        self.assertEqual(result["providers"], ["test-provider"])
        self.assertEqual(result["mcp"], {"copper": "connected"})
        self.assertEqual([call[1] for call in fake.calls], ["info", "provider", "mcp"])
        self.assertEqual(fake.calls[1][2], {"location[directory]": str(Path(r"C:\project").resolve())})
        self.assertEqual(fake.calls[2][2], fake.calls[1][2])

    def test_check_does_not_treat_html_string_as_server_info(self):
        with patch("ai.client", return_value=FakeCheckClient(info="<html>UI</html>")):
            result = ai.check()

        self.assertFalse(result["available"])
        self.assertIn("/api/info", result["error"])


if __name__ == "__main__":
    unittest.main()
