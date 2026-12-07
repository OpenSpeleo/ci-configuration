"""Check targeted process termination and cleanup of interrupted installations."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "updater", Path(__file__).resolve().parents[2] / "update-worker.py"
)
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


class UninstallTests(unittest.TestCase):
    def test_orphan_and_children_are_selected_without_sibling_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state, jobs = root / "worker state", root / ".ospl-jobs"
            processes = {
                1: (
                    0,
                    "a",
                    f'python "{state}/host/bundles/a/run-scheduled-slot.py" --root "{state}/host/slots/1"',
                ),
                2: (1, "b", "compiler"),
                3: (0, "c", f'"{jobs}/orphan/bin/Runner.Listener" run'),
                4: (3, "d", "Runner.Worker"),
                5: (0, "e", f'"{jobs}-unrelated/listener" run'),
                6: (0, "f", f'editor "{state}/host/slots/1/agent.log"'),
                7: (0, "g", f'editor "{state}/host/run-scheduled-slot.py" --root test'),
            }
            self.assertEqual(
                worker.uninstall_processes(state, jobs, processes),
                {1: "a", 2: "b", 3: "c", 4: "d"},
            )

    def test_failed_remote_removal_still_purges_local_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state = root / "OpenSpeleo/scheduler"
            backup = state / (".replacing-" + "a" * 32 + "-m1")
            backup.mkdir(parents=True)
            (backup / "enrollment-claim").write_text("b" * 64)
            jobs = root / ".ospl-jobs"
            jobs.mkdir()
            with (
                patch.object(worker, "WINDOWS", True),
                patch.dict("os.environ", LOCALAPPDATA=str(root)),
                patch.object(Path, "home", return_value=root),
                patch.object(worker, "installations", return_value={}),
                patch.object(worker, "process_snapshot", return_value={}),
                patch.object(worker, "machine_id", return_value="c" * 64),
                patch.object(
                    worker, "retire_registration", side_effect=OSError("offline")
                ) as retire,
                self.assertRaisesRegex(SystemExit, "m1: offline"),
            ):
                worker.uninstall()
            self.assertEqual(retire.call_args.args[0], "m1")
            self.assertEqual(retire.call_args.args[3], ["b" * 64])
            self.assertFalse(state.exists())
            self.assertFalse(jobs.exists())
