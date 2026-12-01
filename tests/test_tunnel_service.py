"""Static safety contract for the one-time NUC tunnel service bootstrap."""

import configparser
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
UNIT = ROOT / "deploy" / "tactician-tunnel-client.service.example"
RUN = ROOT / "deploy" / "tactician-tunnel-run"
INSTALL = ROOT / "deploy" / "install-tactician-tunnel-service"
DOC = ROOT / "docs" / "chatgpt-plugin-mcp.md"


class TunnelServiceTests(unittest.TestCase):
    def test_dedicated_boot_service_restarts_and_uses_systemd_credential(self):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read(UNIT, encoding="utf-8")
        service = parser["Service"]
        self.assertEqual(service["User"], "tactician-tunnel")
        self.assertEqual(service["Group"], "tactician-tunnel")
        self.assertEqual(service["Restart"], "always")
        self.assertEqual(service["StateDirectory"], "tactician-tunnel")
        self.assertEqual(service["StateDirectoryMode"], "0700")
        self.assertEqual(service["LoadCredential"],
                         "control_plane_api_key:/etc/tactician/tunnel-client.key")
        self.assertEqual(service["ExecStart"], "/usr/local/libexec/tactician-tunnel-run")
        self.assertEqual(service["ProtectHome"], "true")
        self.assertEqual(service["ProtectSystem"], "strict")
        self.assertEqual(parser["Install"]["WantedBy"], "multi-user.target")
        self.assertNotIn("EnvironmentFile", service)
        self.assertNotIn("CONTROL_PLANE_API_KEY=", UNIT.read_text(encoding="utf-8"))

    def test_runner_uses_existing_profile_and_only_passes_credential_path(self):
        runner = RUN.read_text(encoding="utf-8")
        self.assertIn('"$CREDENTIALS_DIRECTORY/control_plane_api_key"', runner)
        self.assertIn('--control-plane.api-key="file:$key_file"', runner)
        self.assertIn("run --profile tactician", runner)
        self.assertNotIn("export CONTROL_PLANE_API_KEY", runner)
        self.assertNotIn("init --", runner)

    def test_installer_reuses_loopback_profile_and_refuses_unsafe_binding(self):
        script = INSTALL.read_text(encoding="utf-8")
        self.assertIn("env:CONTROL_PLANE_API_KEY", script)
        self.assertIn("http://127.0.0.1:8001/mcp", script)
        self.assertIn("http://127.0.0.1:8001/health", script)
        self.assertIn("127.0.0.1:8001", script)
        self.assertIn("refusing non-loopback MCP listener", script)
        self.assertIn("install -o root -g root -m 0600 /dev/null", script)
        self.assertIn('[[ -f "$KEY_TARGET" && ! -L "$KEY_TARGET" ]]', script)
        self.assertIn("service user must not belong to other groups", script)
        self.assertIn("installed tunnel-client does not advertise the required API-key flag", script)
        self.assertIn("existing $target_file differs", script)
        for forbidden in ("tunnel-client init", "docker compose up", "docker stop",
                          "docker compose down", "0.0.0.0:8001", "tailscale funnel"):
            self.assertNotIn(forbidden, script)

    def test_docs_require_only_one_time_host_setup_and_fresh_chatgpt_smoke(self):
        guide = DOC.read_text(encoding="utf-8")
        self.assertIn("sudo bash deploy/install-tactician-tunnel-service", guide)
        self.assertIn("sudoedit /etc/tactician/tunnel-client.key", guide)
        self.assertIn("sudo systemctl enable --now tactician-tunnel-client.service", guide)
        self.assertIn("fresh", guide)
        self.assertIn("get_evidence_bundle", guide)
        self.assertIn("only the existing OpenAI tunnel runtime key's raw value", guide)

    @unittest.skipUnless(shutil.which("bash"), "bash is needed for shell syntax checks")
    def test_shell_scripts_parse(self):
        available = subprocess.run(["bash", "-c", "true"], capture_output=True,
                                   text=True, check=False)
        if available.returncode:
            self.skipTest("bash is not runnable on this host")
        result = subprocess.run(["bash", "-n", str(RUN), str(INSTALL)],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"),
                         "launcher runtime check requires Linux bash")
    def test_launcher_rejects_empty_key_without_logging_it(self):
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "control_plane_api_key"
            credential.write_text("", encoding="utf-8")
            env = dict(os.environ, CREDENTIALS_DIRECTORY=directory)
            result = subprocess.run(["bash", str(RUN)], env=env, capture_output=True,
                                    text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("empty or unexpectedly large", result.stderr)


if __name__ == "__main__":
    unittest.main()
