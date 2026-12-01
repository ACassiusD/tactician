import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).parents[1] / "examples" / "workflows" / "fetch-wasian-vods.yml"
INGEST_SCRIPT = Path(__file__).parents[1] / "scripts" / "ingest_research.py"
PUBLISH_SCRIPT = Path(__file__).parents[1] / "scripts" / "publish_research_cache.py"


def run_git(directory: Path, *arguments: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *arguments],
        cwd=directory,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Local fixture Git command failed: {result.stderr}")
    return result


class VodWorkflowTests(unittest.TestCase):
    def test_workflow_requires_postgres_and_ingests_youtube_cache(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("TACTICIAN_DATABASE_URL: ${{ secrets.TACTICIAN_DATABASE_URL }}", workflow)
        self.assertIn(
            "python scripts/ingest_research.py --require-postgres --youtube-only", workflow
        )
        self.assertIn("branches:\n      - main", workflow)
        self.assertIn("group: wasian-vod-transcript-cache", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        align = workflow.index("git checkout -B main origin/main")
        acquire = workflow.index("python scripts/fetch_wasian_vods.py")
        publish = workflow.index("python scripts/publish_research_cache.py")
        ingest = workflow.index("python scripts/ingest_research.py --require-postgres --youtube-only")
        self.assertLess(align, acquire)
        self.assertLess(acquire, publish)
        self.assertLess(publish, ingest)
        self.assertNotIn("TACTICIAN_DB_PATH", workflow)

    def test_scheduled_ingestion_refuses_sqlite_fallback(self):
        environment = os.environ.copy()
        environment.pop("TACTICIAN_DATABASE_URL", None)
        environment["TACTICIAN_DB_PATH"] = "data/should-not-be-created.db"

        result = subprocess.run(
            [sys.executable, str(INGEST_SCRIPT), "--require-postgres", "--youtube-only"],
            cwd=INGEST_SCRIPT.parents[1],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing SQLite fallback", result.stderr)
        self.assertFalse((INGEST_SCRIPT.parents[1] / "data" / "should-not-be-created.db").exists())

    def test_cache_publish_rebases_onto_advanced_main(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origin = root / "origin.git"
            seed = root / "seed"
            runner = root / "runner"
            peer = root / "peer"
            verify = root / "verify"

            run_git(root, "init", "--bare", "--initial-branch=main", str(origin))
            run_git(root, "init", "--initial-branch=main", str(seed))
            run_git(seed, "config", "user.name", "Test Bot")
            run_git(seed, "config", "user.email", "test@example.com")
            (seed / "data").mkdir()
            (seed / "data" / "manifest.json").write_text("old cache\n", encoding="utf-8")
            (seed / "application.txt").write_text("initial code\n", encoding="utf-8")
            run_git(seed, "add", ".")
            run_git(seed, "commit", "-m", "initial")
            run_git(seed, "remote", "add", "origin", str(origin))
            run_git(seed, "push", "-u", "origin", "main")
            run_git(root, "clone", str(origin), str(runner))
            run_git(root, "clone", str(origin), str(peer))

            run_git(peer, "config", "user.name", "Peer")
            run_git(peer, "config", "user.email", "peer@example.com")
            (peer / "application.txt").write_text("advanced main\n", encoding="utf-8")
            (peer / "data" / "manifest.json").write_text("prior run cache\n", encoding="utf-8")
            run_git(peer, "add", "application.txt", "data/manifest.json")
            run_git(peer, "commit", "-m", "advance main")
            run_git(peer, "push", "origin", "main")

            run_git(runner, "config", "user.name", "Cache Bot")
            run_git(runner, "config", "user.email", "cache@example.com")
            (runner / "data" / "manifest.json").write_text("new cache\n", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(PUBLISH_SCRIPT)],
                cwd=runner,
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            run_git(root, "clone", str(origin), str(verify))
            self.assertEqual(
                (verify / "application.txt").read_text(encoding="utf-8"), "advanced main\n"
            )
            self.assertEqual(
                (verify / "data" / "manifest.json").read_text(encoding="utf-8"), "new cache\n"
            )


if __name__ == "__main__":
    unittest.main()
