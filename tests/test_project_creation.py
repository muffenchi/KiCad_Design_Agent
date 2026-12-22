import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import core


class ProjectCreationTests(unittest.TestCase):
    def test_create_project_requires_a_new_folder_and_copper_project_file(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "new-board"

            def create_kicad_project(root, task, agent):
                self.assertEqual(agent, "build")
                self.assertEqual(task["action"], "create_project")
                (Path(root) / "new-board.kicad_pro").write_text("{}", encoding="utf-8")
                return {"status": "ok", "summary": "Created an empty project."}

            with patch("core.ai.ask", side_effect=create_kicad_project):
                report = core.create_project(project, "new-board")

            self.assertTrue((project / "new-board.kicad_pro").is_file())
            self.assertTrue(Path(report["snapshot"]).is_dir())
            self.assertTrue((project / ".design_agent" / "last_report.json").is_file())

    def test_create_project_rejects_non_empty_folder_and_path_name(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "existing"
            project.mkdir()
            (project / "keep.txt").write_text("preserve", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "new or empty"):
                core.create_project(project, "board")

            with self.assertRaisesRegex(ValueError, "invalid"):
                core.create_project(Path(temp) / "new-board", "../outside")


if __name__ == "__main__":
    unittest.main()
