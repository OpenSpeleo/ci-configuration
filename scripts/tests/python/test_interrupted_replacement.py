"""Exercise filesystem recovery after a worker update loses its scheduled tasks."""

import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALLER = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "install-scheduled-host.py")
)


class InterruptedReplacementTests(unittest.TestCase):
    def test_recover_only_target_backups_and_preserve_claim_on_enrollment_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve()
            base = parent / "win-runner-m1"
            previous = parent / (".replacing-" + "1" * 32 + "-" + base.name)
            previous.mkdir()
            claim = "a" * 64
            (previous / "enrollment-claim").write_text(claim)
            other = parent / (".replacing-" + "1" * 32 + "-win-runner-m2")
            other.mkdir()
            base.mkdir()
            selected = INSTALLER["stage_recovery"](base, {}, False)
            self.assertEqual(len(selected), 2)
            self.assertIn(previous, selected)
            self.assertNotIn(other, selected)
            with (
                patch("ssl.create_default_context", side_effect=OSError("offline")),
                self.assertRaisesRegex(OSError, "offline"),
            ):
                INSTALLER["enroll"]({}, base, selected)
            self.assertEqual((base / "enrollment-claim").read_text(), claim)
            self.assertTrue(all(p.exists() for p in selected))
            retried = INSTALLER["stage_recovery"](base, {}, False)
            self.assertTrue(set(selected).issubset(retried))
            self.assertNotIn(other, retried)

    def test_refuse_surviving_worker_even_with_force_and_stale_lease_without_force(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve() / "win-runner-m1"
            slot = base / "slots/1"
            slot.mkdir(parents=True)
            marker = slot / ".scheduler-lease"
            marker.touch()
            process = {99: (1, "born", str(slot / "bin/Runner.Listener.exe"))}
            with self.assertRaisesRegex(SystemExit, "process 99"):
                INSTALLER["stage_recovery"](base, process, True)
            with self.assertRaisesRegex(SystemExit, "local job lease"):
                INSTALLER["stage_recovery"](base, {}, False)
            self.assertTrue(marker.exists())
            [backup] = INSTALLER["stage_recovery"](base, {}, True)
            self.assertTrue((backup / "slots/1/.scheduler-lease").exists())
