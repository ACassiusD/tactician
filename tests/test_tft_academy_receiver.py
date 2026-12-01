import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RECEIVER = ROOT / "deploy" / "tactician-ingest-tft-academy"


@unittest.skipUnless(os.name == "posix", "receiver runtime requires POSIX shell")
class TFTAcademyReceiverTests(unittest.TestCase):
    def run_receiver(self, containers="api-123", fail_ingest=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        docker_log = root / "docker.log"
        docker = root / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >>\"$DOCKER_LOG\"\n"
            "if [ \"$1\" = ps ]; then printf '%s\\n' \"$CONTAINERS\"; exit 0; fi\n"
            "if [ \"$1 $2\" = 'exec -i' ]; then cat >\"$STAGED_COPY\"; exit 0; fi\n"
            "if [ \"$1 $3\" = 'exec python' ]; then\n"
            "    [ -f \"$STAGED_COPY\" ] || exit 1\n"
            "    cp \"$STAGED_COPY\" \"$INGESTED_COPY\"\n"
            "    [ \"$FAIL_INGEST\" = 1 ] && exit 1\n"
            "fi\n"
            "if [ \"$1 $3\" = 'exec rm' ]; then rm -f \"$STAGED_COPY\"; fi\n"
            "exit 0\n"
        )
        docker.chmod(0o755)
        payload = b"sqlite snapshot"
        digest = hashlib.sha256(payload).hexdigest()
        env = {
            **os.environ,
            "PATH": f"{root}:{os.environ['PATH']}",
            "DOCKER_LOG": str(docker_log),
            "STAGED_COPY": str(root / "staged.db"),
            "INGESTED_COPY": str(root / "ingested.db"),
            "CONTAINERS": containers,
            "FAIL_INGEST": "1" if fail_ingest else "0",
            "TACTICIAN_INGEST_DIR": str(root / "incoming"),
        }
        result = subprocess.run(
            [str(RECEIVER), "tactician-ingest-tft-academy", digest],
            input=payload, capture_output=True, env=env,
        )
        log = docker_log.read_text() if docker_log.exists() else ""
        return result, log, root, digest

    def test_selects_exact_running_compose_container_and_imports_in_tmp(self):
        result, log, root, digest = self.run_receiver()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ps --quiet --filter status=running", log)
        self.assertIn("label=com.docker.compose.project=tft-meta-research", log)
        self.assertIn("label=com.docker.compose.service=tactician-api", log)
        self.assertIn(
            f'exec -i api-123 sh -c cat > "$1" sh /tmp/tft-academy-{digest}.db',
            log,
        )
        self.assertIn(
            f"exec api-123 python /app/scripts/ingest_tft_academy.py /tmp/tft-academy-{digest}.db",
            log,
        )
        self.assertNotIn("cp ", log)
        self.assertEqual((root / "ingested.db").read_bytes(), b"sqlite snapshot")
        self.assertFalse((root / "staged.db").exists())
        self.assertNotIn("compose run", log)
        receiver = RECEIVER.read_text()
        self.assertNotIn(".env.production", receiver)
        self.assertNotIn("/etc/tactician", receiver)

    def test_refuses_zero_or_multiple_matching_containers(self):
        for containers in ("", "api-one\napi-two"):
            with self.subTest(containers=containers):
                result, log, root, digest = self.run_receiver(containers=containers)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"expected exactly one", result.stderr)
                self.assertNotIn("exec -i", log)
                self.assertTrue((root / "incoming" / f"{digest}.db").exists())

    def test_failed_ingest_cleans_container_copy_and_preserves_retry(self):
        result, log, root, digest = self.run_receiver(fail_ingest=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"retry is safe", result.stderr)
        self.assertTrue((root / "incoming" / f"{digest}.db").exists())
        self.assertIn(f"exec api-123 rm -f /tmp/tft-academy-{digest}.db", log)
        self.assertEqual((root / "ingested.db").read_bytes(), b"sqlite snapshot")
        self.assertFalse((root / "staged.db").exists())


if __name__ == "__main__":
    unittest.main()
