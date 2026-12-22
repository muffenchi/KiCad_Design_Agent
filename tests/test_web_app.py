import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as web_app


LOCAL_HEADER = {"X-KiCad-Agent": "local-ui"}


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name) / "board"
        self.project.mkdir()
        self.username = web_app.ai.SERVER_USERNAME
        self.password = web_app.ai.SERVER_PASSWORD
        web_app.state.project = None
        web_app.state.mode = "review"
        web_app.state.spec = dict(web_app.DEFAULT_SPEC)
        web_app.state.bom = []
        web_app.state.session_id = None
        web_app.ai.configure_auth(self.password, self.username)
        self.client = TestClient(web_app.app, base_url="http://127.0.0.1")

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()
        web_app.state.project = None
        web_app.state.mode = "review"
        web_app.state.spec = dict(web_app.DEFAULT_SPEC)
        web_app.state.bom = []
        web_app.state.session_id = None
        web_app.ai.configure_auth(self.password, self.username)

    def test_home_serves_browser_app(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("KiCad Design Agent", response.text)

    def test_health_endpoint_returns_readiness(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_state_changing_requests_require_local_ui_header(self):
        response = self.client.post("/api/project/open", json={"path": str(self.project)})
        self.assertEqual(response.status_code, 403)

    def test_open_project_returns_ai_status(self):
        with patch("app.ai.check", return_value={"available": True, "version": "test"}):
            response = self.client.post("/api/project/open", headers=LOCAL_HEADER,
                                        json={"path": str(self.project), "password": "secret"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["project"], str(self.project))
        self.assertEqual(response.json()["ai"]["version"], "test")

    def test_message_uses_structured_intent_and_returns_answer(self):
        web_app.state.project = self.project
        with patch("app.core.classify_message",
                   return_value=("session-1", {"action": "answer", "response": "Paris."})):
            response = self.client.post("/api/message", headers=LOCAL_HEADER,
                                        json={"message": "What is the capital of France?"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "answer")
        self.assertEqual(response.json()["message"], "Paris.")
        self.assertEqual(web_app.state.session_id, "session-1")

    def test_part_request_returns_catalog_facts_and_yaml_rationale(self):
        web_app.state.project = self.project
        parts = [{
            "lcsc": "C12345", "mpn": "REG-33", "package": "SOT-23",
            "stock": 1200, "price": "0.12", "basic": True,
        }]
        with patch("app.core.classify_message",
                   return_value=("session-1", {
                       "action": "search_parts", "query": "3.3V LDO", "package": "SOT-23",
                   })), patch("app.core.search_lcsc", return_value=parts), \
                patch("app.core.review_parts", return_value=("session-2", {
                    "recommendation": "Check dropout and current against the datasheet.",
                    "ranked_lcsc": ["C12345"],
                    "notes": {"C12345": "Package matches; ratings need verification."},
                })):
            response = self.client.post("/api/message", headers=LOCAL_HEADER,
                                        json={"message": "Find a 3.3V LDO"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["parts"][0]["lcsc"], "C12345")
        self.assertEqual(response.json()["parts"][0]["rank"], 1)
        self.assertEqual(response.json()["parts"][0]["ai_note"], "Package matches; ratings need verification.")
        self.assertEqual(web_app.state.session_id, "session-2")

    def test_compare_uses_exact_catalog_records_and_ai_notes(self):
        web_app.state.project = self.project
        parts = {
            "C12345": {"lcsc": "C12345", "mpn": "REG-A", "package": "SOT-23", "stock": 10, "price": "0.10", "basic": False},
            "C67890": {"lcsc": "C67890", "mpn": "REG-B", "package": "SOT-23", "stock": 20, "price": "0.20", "basic": True},
        }
        with patch("app.core.lookup_lcsc", side_effect=lambda item: parts[item]), \
                patch("app.core.review_parts", return_value=("session-1", {
                    "recommendation": "REG-A is cheaper; verify ratings.",
                    "ranked_lcsc": ["C12345", "C67890"],
                    "notes": {"C12345": "Lower catalog price."},
                })):
            response = self.client.post(
                "/api/parts/compare",
                headers=LOCAL_HEADER,
                json={"identifiers": ["C12345", "C67890"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "REG-A is cheaper; verify ratings.")
        self.assertEqual(response.json()["parts"][0]["lcsc"], "C12345")
        self.assertEqual(response.json()["parts"][0]["ai_note"], "Lower catalog price.")

    def test_spec_lock_validates_and_records_approval(self):
        web_app.state.project = self.project
        spec = {
            "name": "board",
            "board_mm": "50 x 40",
            "rails": "5V",
            "layers": "2",
            "max_current_a": "1",
            "features": ["USB-C input"],
        }
        response = self.client.put("/api/spec", headers=LOCAL_HEADER, json={"spec": spec})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["gates"]["spec_locked"])
        self.assertTrue((self.project / ".design_agent" / "design_spec.yaml").is_file())

    def test_apply_requires_explicit_confirmation(self):
        web_app.state.project = self.project
        with patch("app.core.execute") as execute:
            response = self.client.post(
                "/api/workflow/run",
                headers=LOCAL_HEADER,
                json={"action": "apply", "mode": "design", "confirm": False},
            )

        self.assertEqual(response.status_code, 400)
        execute.assert_not_called()

    def test_bom_approval_is_bound_to_the_locked_spec(self):
        web_app.state.project = self.project
        web_app.state.spec = {
            "name": "board", "board_mm": "50 x 40", "rails": "5V", "layers": "2",
            "max_current_a": "1", "features": [],
        }
        web_app.state.bom = [{
            "role": "regulator", "lcsc": "C12345", "mpn": "REG-33",
            "package": "SOT-23", "note": "",
        }]
        web_app.core.approve(self.project, "spec", web_app.state.spec)

        response = self.client.post("/api/bom/approve", headers=LOCAL_HEADER)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["gates"]["bom_approved"])


if __name__ == "__main__":
    unittest.main()
