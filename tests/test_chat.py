import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ai
import core


class FakeSession:
    def __init__(self):
        self.created = 0

    def create(self):
        self.created += 1
        return SimpleNamespace(id="session-1")


class FakeClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, path, *, json=None, params=None):
        self.calls.append((method, path, json, params))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return FakeResponse(response, status_code=204 if response is None else 200)


class FakeResponse:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.data


class ChatTests(unittest.TestCase):
    def test_chat_reuses_read_only_session(self):
        responses = [
            {"data": {"id": "session-1"}},
            {"data": {"id": "user-1"}},
            None,
            {"data": [{"id": "assistant-1", "type": "assistant"}], "cursor": {}},
            {"data": {"content": [{"type": "text", "text": "Answer"}]}},
            {"data": {"id": "user-2"}},
            None,
            {"data": [{"id": "assistant-2", "type": "assistant"}], "cursor": {}},
            {"data": {"content": [{"type": "text", "text": "Follow-up answer"}]}},
        ]
        client = FakeClient(responses)
        with patch("ai.client", return_value=client):
            session_id, answer = ai.chat(r"C:\project", "Question?")
            followup_id, followup = ai.chat(r"C:\project", "Follow up?", session_id)

        self.assertEqual((session_id, answer), ("session-1", "Answer"))
        self.assertEqual(followup_id, session_id)
        self.assertEqual(followup, "Follow-up answer")
        self.assertEqual([call[1] for call in client.calls], [
            "session", "session/session-1/prompt", "experimental/session/session-1/wait",
            "session/session-1/message", "session/session-1/message/assistant-1",
            "session/session-1/prompt", "experimental/session/session-1/wait",
            "session/session-1/message", "session/session-1/message/assistant-2",
        ])
        self.assertEqual(client.calls[0][2]["agent"], "plan")
        self.assertEqual(client.calls[0][2]["location"], {"directory": str(Path(r"C:\project").resolve())})
        self.assertEqual(client.calls[1][2], {"text": unittest.mock.ANY})
        self.assertIn("Question?", client.calls[1][2]["text"])

    def test_chat_surfaces_errors_and_empty_responses(self):
        client = FakeClient([
            {"data": {"id": "session-1"}},
            RuntimeError("server failed"),
            {"data": {"id": "user-1"}},
            None,
            {"data": [{"id": "assistant-1", "type": "assistant"}], "cursor": {}},
            {"data": {"content": []}},
        ])
        with patch("ai.client", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "server failed"):
                ai.chat(r"C:\project", "Question?")
            with self.assertRaisesRegex(RuntimeError, "no text in its assistant response"):
                ai.chat(r"C:\project", "Question?", "session-1")

    def test_design_task_uses_v2_prompt_and_parses_reply(self):
        responses = [
            {"data": {"id": "session-1"}},
            {"data": {"id": "user-1"}},
            None,
            {"data": [{"id": "assistant-1", "type": "assistant"}], "cursor": {}},
            {"data": {"content": [{"type": "text", "text": "status: ok\nsummary: done"}]}},
        ]
        client = FakeClient(responses)
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            (project / ".design_agent").mkdir()
            with patch("ai.client", return_value=client):
                reply = ai.ask(project, {"action": "plan"}, "plan")

            self.assertEqual(reply["status"], "ok")
            self.assertEqual(reply["session_id"], "session-1")
            self.assertTrue((project / ".design_agent" / "task.yaml").is_file())
            self.assertTrue((project / ".design_agent" / "reply.yaml").is_file())
            self.assertEqual(client.calls[0][2]["agent"], "plan")

    def test_read_only_chat_restores_changed_board_files(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            board = project / "board.kicad_pcb"
            board.write_text("original", encoding="utf-8")

            def edit_board(root, prompt, session_id=None):
                board.write_text("changed", encoding="utf-8")
                return "session-1", "Answer"

            with patch("core.ai.chat", side_effect=edit_board):
                with self.assertRaisesRegex(RuntimeError, "restored"):
                    core.chat(project, "Question?")

            self.assertEqual(board.read_text(encoding="utf-8"), "original")

    def test_read_only_chat_returns_unchanged_reply(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("core.ai.chat", return_value=("session-1", "Answer")):
                self.assertEqual(core.chat(temp, "Question?"), ("session-1", "Answer"))


if __name__ == "__main__":
    unittest.main()
