"""Guard against deploying a duplicate Compose project on the NUC."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]


class DeployAutomationTests(unittest.TestCase):
    def test_deploy_uses_the_original_directory_compose_project(self):
        script = (ROOT / "deploy/tactician-deploy").read_text(encoding="utf-8")
        repo_dir = re.search(r'^readonly REPO_DIR="([^"]+)"$', script, re.MULTILINE)
        project = re.search(r'^readonly COMPOSE_PROJECT="([^"]+)"$', script, re.MULTILINE)
        self.assertIsNotNone(repo_dir)
        self.assertIsNotNone(project)
        self.assertEqual(project.group(1), Path(repo_dir.group(1)).name)
        self.assertEqual(project.group(1), "tft-meta-research")
        self.assertIn('docker compose --project-name "$COMPOSE_PROJECT"', script)

    def test_existing_project_is_checked_before_recreation_without_broad_stops(self):
        script = (ROOT / "deploy/tactician-deploy").read_text(encoding="utf-8")
        self.assertIn('label=com.docker.compose.service=$service', script)
        self.assertIn('com.docker.compose.project', script)
        self.assertLess(script.index("check_existing_compose_project\n"),
                        script.index('compose up -d --build --force-recreate'))
        self.assertIn('readonly SERVICES=(tactician-api tactician-mcp)', script)
        self.assertIn('check_loopback_binding 8000', script)
        self.assertIn('check_loopback_binding 8001', script)
        for forbidden in ("docker rm", "docker stop", "compose down", "docker compose down"):
            self.assertNotIn(forbidden, script)


if __name__ == "__main__":
    unittest.main()
