import unittest
from unittest.mock import patch

import ai


class StructuredAiTests(unittest.TestCase):
    def test_yaml_mapping_accepts_a_fenced_yaml_reply(self):
        answer = "```yaml\naction: search_parts\nquery: 3.3V regulator\n```"
        self.assertEqual(ai.parse_yaml_mapping(answer), {
            "action": "search_parts",
            "query": "3.3V regulator",
        })

    def test_yaml_mapping_rejects_non_mapping_or_invalid_yaml(self):
        with self.assertRaisesRegex(RuntimeError, "YAML mapping"):
            ai.parse_yaml_mapping("- one\n- two")
        with self.assertRaisesRegex(RuntimeError, "valid YAML"):
            ai.parse_yaml_mapping("action: [")

    def test_classification_requires_a_supported_action(self):
        with patch("ai.structured", return_value=("session-1", {"action": "search_parts", "query": "LDO"})):
            self.assertEqual(ai.classify_message("project", "Find an LDO"),
                             ("session-1", {"action": "search_parts", "query": "LDO"}))

        with patch("ai.structured", return_value=("session-1", {"action": "apply"})):
            with self.assertRaisesRegex(RuntimeError, "unsupported request action"):
                ai.classify_message("project", "Apply this")


if __name__ == "__main__":
    unittest.main()
