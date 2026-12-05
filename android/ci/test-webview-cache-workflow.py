"""Default-branch cache seeding contracts; no APK fetch or emulator in these tests."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/android-webview-cache.yml"


class CacheSeedWorkflowTest(unittest.TestCase):
    def workflow(self):
        self.assertTrue(WORKFLOW.is_file(), "No default-branch WebView cache seeder; PR-scoped caches cannot serve other PRs")
        return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)

    def test_seed_is_default_branch_only(self):
        config = self.workflow()
        self.assertEqual({"push", "schedule", "workflow_dispatch"}, set(config["on"]))
        self.assertEqual(config["on"]["push"], {"branches": ["main"], "paths": [
            "android/ci/ci_webview.py", ".github/workflows/android-webview-cache.yml",
        ]})
        self.assertEqual({"seed"}, set(config["jobs"]))
        self.assertEqual(config["jobs"]["seed"]["if"],
                         "github.repository == 'HobbyCoders/ai-shuffle' && github.ref == 'refs/heads/main'")


    def test_only_one_small_standard_runner_without_emulator_or_publishing(self):
        config = self.workflow()
        self.assertEqual({"contents": "read"}, config["permissions"])
        self.assertEqual({"group": "android-webview-cache-main", "cancel-in-progress": "false"}, config["concurrency"])
        job = config["jobs"]["seed"]
        self.assertEqual("ubuntu-24.04", job["runs-on"])
        self.assertEqual("15", job["timeout-minutes"])
        self.assertNotIn("strategy", job)
        self.assertNotIn("continue-on-error", job)
        self.assertEqual({"actions/checkout@v4", "actions/setup-python@v5", "actions/cache@v4"},
                         {step["uses"] for step in job["steps"] if "uses" in step})
        for step in job["steps"]:
            self.assertNotIn("continue-on-error", step)
            for forbidden in ("secrets.", "sdkmanager", "emulator", "adb ", "gh release", "upload-artifact"):
                self.assertNotIn(forbidden, step.get("run", "") + step.get("uses", ""))


if __name__ == "__main__":
    unittest.main()
