import os
import subprocess
import tempfile
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.live = self.root / "live"
        self.release = self.root / "release"
        for folder in (self.live, self.release):
            (folder / "src").mkdir(parents=True)
            (folder / "telegram-api").mkdir()
            (folder / "src" / folder.name).touch()
            for name in (
                "Dockerfile",
                ".dockerignore",
                "requirements.txt",
                "compose.yaml",
                "telegram-api/Dockerfile",
            ):
                (folder / name).write_text(folder.name)
        (self.live / ".env").write_text("unchanged")
        (self.live / "data").mkdir()
        (self.live / "data" / "settings").touch()
        docker = self.root / "docker"
        docker.write_text("""#!/bin/bash
echo "$*" >> calls
case "$*" in
  'compose ps '*) echo "container" ;;
  'inspect '*) echo "previous-image" ;;
  'compose up '*)
    if [[ -f fail-once ]]; then
      rm fail-once
      exit 1
    fi ;;
esac
""")
        docker.chmod(0o700)

    def deploy(self, scope):
        script = (DEPLOY / "install-release.sh").read_text()
        script = script.replace("cd /opt/soul-search", 'cd "$LIVE"')
        env = dict(os.environ, LIVE=str(self.live), PATH=f"{self.root}:/usr/bin:/bin")
        result = subprocess.run(
            ["bash", "-c", script, "install", str(self.release), "a" * 40, scope],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual((self.live / ".env").read_text(), "unchanged")
        self.assertTrue((self.live / "data/settings").exists())
        self.assertFalse(list(self.live.glob(".rollback.*")))
        return result, (self.live / "calls").read_text()

    def test_bot_replaces_source_without_restarting_dependencies(self):
        result, calls = self.deploy("bot")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.live / "src/live").exists())
        self.assertTrue((self.live / "src/release").exists())
        self.assertEqual((self.live / "compose.yaml").read_text(), "live")
        self.assertIn("--no-deps bot", calls)
        self.assertNotIn("telegram-api", calls)

    def test_all_updates_infrastructure(self):
        result, calls = self.deploy("all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.live / "compose.yaml").read_text(), "release")
        self.assertEqual((self.live / "telegram-api/Dockerfile").read_text(), "release")
        self.assertIn("pull slskd", calls)
        self.assertIn("slskd telegram-api bot", calls)

    def test_failed_start_restores_source_compose_and_image_tags(self):
        (self.live / "fail-once").touch()
        result, calls = self.deploy("all")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Previous release restored", result.stderr)
        self.assertEqual(calls.count("compose up "), 2)
        for service in ("bot", "telegram-api"):
            self.assertIn(f"tag previous-image soul-search-{service}:latest", calls)
        self.assertEqual((self.live / "compose.yaml").read_text(), "live")
        self.assertEqual((self.live / "telegram-api/Dockerfile").read_text(), "live")
        self.assertTrue((self.live / "src/live").exists())
        self.assertFalse((self.live / "src/release").exists())

    def test_ssh_rejects_invalid_release_commands(self):
        for command in ("", "a" * 40, "a" * 40 + " other 1", "a" * 40 + " bot 1 extra"):
            result = subprocess.run(
                ["bash", DEPLOY / "github-install.sh"], env=dict(os.environ, SSH_ORIGINAL_COMMAND=command)
            )
            self.assertEqual(result.returncode, 64)
