"""Run with python3 -I skills/prepare-release/test_wait_staging_rollout.py."""

import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "scripts/wait_staging_rollout.py"
TAG = "2.0.0-rc.0"


def load_script():
    spec = importlib.util.spec_from_file_location("wait_staging_rollout", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WaitStagingRolloutTest(unittest.TestCase):
    def test_ready_pods_wait_until_the_tags_migration_succeeded(self):
        script = load_script()
        unfinished = ["none", "1.9.0 succeeded", f"{TAG} running", f"{TAG} failed"]
        argv = [str(SCRIPT), TAG, "--context", "c", "--namespace", "n", "--selector", "s", "--image", "i", "--argo-app", "a", "--migrate-job", "m"]
        output = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(script.time, "sleep") as sleep, \
                mock.patch.object(script, "pod_state", return_value=(3, [])), \
                mock.patch.object(script, "argo_state", return_value="OutOfSync/Healthy/Running"), \
                mock.patch.object(script, "migrate_state", side_effect=[*unfinished, f"{TAG} succeeded"]), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stop:
            script.main()
        self.assertEqual((stop.exception.code, sleep.call_count), (0, len(unfinished)))
        self.assertIn("job/m can't be read", output.getvalue())


if __name__ == "__main__":
    unittest.main()
