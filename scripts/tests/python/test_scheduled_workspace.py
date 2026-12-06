"""Check the job filesystem across successive runner launches."""

import importlib.util
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "slot", Path(__file__).parents[2] / "run-scheduled-slot.py"
)
slot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(slot)


class ScheduledWorkspaceTests(unittest.TestCase):
    def test_each_runner_starts_clean_after_success_or_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "bin").mkdir()
            (root / "externals").mkdir()
            hook = (
                root
                / "Application Support"
                / (
                    "ci-runner-cleanup.ps1"
                    if os.name == "nt"
                    else "ci-runner-cleanup.sh"
                )
            )
            config = {
                "CUSTOM_ACTIONS_RESULTS_URL": "http://cache/",
                "ACTIONS_RUNNER_HOOK_JOB_STARTED": str(hook),
                "ACTIONS_RUNNER_HOOK_JOB_COMPLETED": str(hook),
            }
            for outcome in (0, 1):
                with patch.object(slot.subprocess, "Popen") as spawn:
                    child = slot.launch_job(
                        root, slot.job_directory(root), config, "test"
                    )
                    child.poll.return_value = outcome
                    call = spawn.call_args
                    job = call.kwargs["cwd"]
                    env = call.kwargs["env"]
                    self.assertEqual(env["CUSTOM_ACTIONS_RESULTS_URL"], "http://cache/")
                    self.assertNotIn("ACTIONS_RUNNER_HOOK_JOB_STARTED", env)
                    self.assertNotIn("ACTIONS_RUNNER_HOOK_JOB_COMPLETED", env)
                    self.assertEqual(Path(env["CI_RUNNER_ROOT"]), job)
                    for key in (
                        "CI_RUNNER_CACHE_ROOT",
                        "SCCACHE_DIR",
                        "CARGO_HOME",
                        "TMP",
                    ):
                        self.assertTrue(Path(env[key]).is_relative_to(job))
                    for folder in (job / "_work", Path(env["CI_RUNNER_CACHE_ROOT"])):
                        folder.mkdir(exist_ok=True)
                        marker = folder / "previous-job"
                        self.assertFalse(marker.exists())
                        marker.write_text("old build")
                    self.assertIsNotNone(child.poll())
                    slot.remove_job_tree(job)
                    self.assertFalse(job.exists())
            with (
                patch.object(
                    slot.subprocess, "Popen", side_effect=OSError("launch failed")
                ),
                self.assertRaises(OSError),
            ):
                slot.launch_job(root, slot.job_directory(root), {}, "test")
            self.assertFalse((root / "current-job").exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS runner shell paths")
    def test_bash_action_runs_from_application_support_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "Library/Application Support/slots/1"
            (root / "bin").mkdir(parents=True)
            (root / "externals").mkdir()
            exe = root / "bin/Runner.Listener"
            exe.write_text(
                "#!/bin/bash\nset -eu\n"
                "mkdir -p _work/_temp\n"
                "export GITHUB_OUTPUT=$PWD/_work/_temp/outputs\n"
                "echo 'echo toolchain=stable >> $GITHUB_OUTPUT' > _work/_temp/action.sh\n"
                "bash $PWD/_work/_temp/action.sh\n"
            )
            exe.chmod(0o700)
            job = slot.job_directory(root)
            self.assertNotEqual(job, slot.job_directory(root.parent / "2"))
            self.addCleanup(slot.remove_job_tree, job)
            proc = slot.launch_job(root, job, os.environ, "test")
            self.assertEqual(proc.wait(timeout=10), 0)
            startup = job / "tmp" / "sccache-startup-123456"
            startup.mkdir()
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(startup / "sock"))
            self.assertEqual(
                (job / "_work/_temp/outputs").read_text(), "toolchain=stable\n"
            )

    @unittest.skipIf(os.name == "nt", "Fixture listener is a POSIX executable")
    def test_supervisor_cleans_before_advertising_available(self):
        import json
        import subprocess
        from argparse import Namespace
        from unittest.mock import MagicMock

        class ReportReceived(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "bin").mkdir()
            (root / "externals").mkdir()
            exe = root / "bin/Runner.Listener"
            exe.write_text(
                "#!/bin/sh\nmkdir -p _work/repo && touch _work/repo/file && exit 1\n"
            )
            exe.chmod(0o700)
            (root / ".env").write_text(f"CI_RUNNER_ROOT={root}\n")
            for legacy in ("_work", "persistent-cache"):
                (root / legacy).mkdir()
                (root / legacy / "old").touch()
            args = Namespace(
                root=root, url="https://nas", ca="", cert="", key="", slot=1
            )

            remove = slot.remove_job_tree
            blocked = False
            pending_report = False

            def cleanup(path):
                nonlocal blocked
                if not blocked and (path / "_work/repo/file").exists():
                    blocked = True
                    raise PermissionError("file still open")
                remove(path)

            def reply(request, **kwargs):
                nonlocal pending_report
                report = json.loads(request.data)
                if report["finished"]:
                    self.assertEqual(report["finished"], "lease")
                    self.assertFalse(report["available"])
                    pending_report = True
                    response = MagicMock()
                    response.__enter__.return_value.status = 204
                    return response
                if pending_report:
                    self.assertEqual(report["finished"], "")
                    self.assertTrue(report["available"])
                    for folder in (
                        "current-job",
                        "_work",
                        "persistent-cache",
                        ".scheduler-lease",
                    ):
                        self.assertFalse((root / folder).exists())
                    raise ReportReceived()
                response = MagicMock()
                response.__enter__.return_value.status = 200
                response.__enter__.return_value.read.return_value = (
                    b'{"lease":"lease","jit":"test"}'
                )
                return response

            real_launch = subprocess.Popen

            def start(*args, **kwargs):
                child = real_launch(*args, **kwargs)
                self.assertEqual(child.wait(timeout=5), 1)
                return child

            with (
                patch.object(slot.ssl, "create_default_context"),
                patch.object(
                    slot.shutil,
                    "disk_usage",
                    return_value=Namespace(free=100 * 1024**3),
                ),
                patch.object(slot.time, "sleep"),
                patch.object(slot, "urlopen", side_effect=reply),
                patch.object(slot, "remove_job_tree", side_effect=cleanup),
                patch.object(slot.subprocess, "Popen", side_effect=start),
                self.assertRaises(ReportReceived),
            ):
                slot.run(args)

    @unittest.skipIf(
        os.name == "nt", "Creating a directory symlink can require privileges"
    )
    def test_cleanup_preserves_external_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            external = root / "another-slot"
            external.mkdir()
            job = root / "current-job"
            job.symlink_to(external, target_is_directory=True)
            with self.assertRaises(ValueError):
                slot.remove_job_tree(job)
            job.unlink()
            job.mkdir()
            (job / "link").symlink_to(external, target_is_directory=True)
            slot.remove_job_tree(job)
            self.assertTrue(external.is_dir())
