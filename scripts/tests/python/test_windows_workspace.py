"""Exercise native Windows build and cache paths from a scheduled checkout."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "Requires MSVC and Ninja")
class WindowsWorkspaceTests(unittest.TestCase):
    def test_capacity_sampler_finishes_and_identifies_active_slot(self):
        sampler = Path(__file__).resolve().parents[2] / "measure-worker-capacity.py"
        with tempfile.TemporaryDirectory() as tmp:
            slots = Path(tmp) / "slots"
            (slots / "2").mkdir(parents=True)
            (slots / "2/.scheduler-lease").write_text("runner-sample")
            output = subprocess.check_output(
                [
                    sys.executable,
                    str(sampler),
                    "--slots",
                    str(slots),
                    "--volume",
                    tmp,
                    "--duration-seconds",
                    "1",
                ],
                timeout=10,
                text=True,
            )
            records = [json.loads(line) for line in output.splitlines()]
            samples, summary = records[:-1], records[-1]
            self.assertGreaterEqual(len(samples), 2)
            self.assertTrue(
                all(s["runners_by_slot"] == {"2": "runner-sample"} for s in samples)
            )
            self.assertEqual(summary["samples"], len(samples))
            self.assertGreater(summary["minimum_memory_available_bytes"], 0)
            self.assertGreaterEqual(summary["peak_additional_disk_bytes"], 0)

    def test_slot_tools_and_azure_state_are_private_across_two_jobs(self):
        worker = runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "run-scheduled-slot.py")
        )
        inherited = {"Rustup_Home": "inherited", "AZURE_CONFIG_DIR": "inherited"}
        with tempfile.TemporaryDirectory() as tmp:
            launches = []
            for number in (1, 2):
                root = Path(tmp).resolve() / f"slots/{number}"
                (root / "bin").mkdir(parents=True)
                (root / "externals").mkdir()
                job = worker["job_directory"](root)
                self.addCleanup(worker["remove_job_tree"], job)
                with patch.object(subprocess, "Popen") as spawn:
                    worker["launch_job"](
                        root,
                        job,
                        {**inherited, "SCCACHE_SERVER_PORT": str(4400 + number)},
                        "test",
                    )
                env = spawn.call_args.kwargs["env"]
                self.assertEqual(env["SCCACHE_SERVER_PORT"], str(4400 + number))
                self.assertNotIn("Rustup_Home", env)
                for key in (
                    "AZURE_CONFIG_DIR",
                    "RUSTUP_HOME",
                    "UV_PYTHON_INSTALL_DIR",
                    "UV_PYTHON_BIN_DIR",
                ):
                    self.assertTrue(Path(env[key]).is_relative_to(job))
                azure = Path(env["AZURE_CONFIG_DIR"])
                azure.mkdir()
                (azure / "account").write_text(str(number))
                launches.append((job, azure))
            worker["remove_job_tree"](launches[0][0])
            self.assertFalse(launches[0][1].exists())
            self.assertEqual((launches[1][1] / "account").read_text(), "2")

    def test_cleanup_removes_readonly_files_in_legacy_long_workspace(self):
        worker = runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "run-scheduled-slot.py")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "slots/1/current-job"
            extended = Path("\\\\?\\" + str(root))
            file = (
                extended
                / "cache/cargo/registry/src"
                / ("long-crate-" * 10)
                / ("nested-" * 15)
                / "source.asm"
            )
            self.assertGreater(len(str(file)), 260)
            file.parent.mkdir(parents=True)
            file.write_bytes(b"test")
            file.chmod(0o444)
            worker["remove_job_tree"](root)
            self.assertFalse(extended.exists())

    def test_build_and_measure_cache_in_scheduled_checkout(self):
        worker = runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "run-scheduled-slot.py")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "OpenSpeleo/scheduler/win-runner-m2/slots/1"
            job = worker["job_directory"](root)
            self.assertNotEqual(job, worker["job_directory"](root.with_name("2")))
            job.mkdir()
            self.addCleanup(worker["remove_job_tree"], job)
            checkout = job / "_work/TitanMesh-StrataCore/TitanMesh-StrataCore"
            checkout.mkdir(parents=True)
            (checkout / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(probe C)\nadd_executable(probe main.c)\n"
            )
            (checkout / "main.c").write_text("int main(void) { return 0; }\n")
            installer = (
                Path(os.environ["ProgramFiles(x86)"])
                / "Microsoft Visual Studio/Installer/vswhere.exe"
            )
            vs = subprocess.check_output(
                [
                    installer,
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                text=True,
            ).strip()
            script = Path(tmp) / "probe.cmd"
            script.write_text(
                f'@echo off\ncall "{vs}\\Common7\\Tools\\VsDevCmd.bat" -arch=x64 || exit /b 1\n'
                'cmake -S . -B "%BUILD_DIR%" -G Ninja -DCMAKE_C_COMPILER=cl -DCMAKE_C_COMPILER_LAUNCHER=sccache -DCMAKE_BUILD_TYPE=%PROFILE% || exit /b 1\n'
                'cmake --build "%BUILD_DIR%" || exit /b 1\n'
            )
            for profile in ("debug", "release"):
                target = checkout / "target" / profile
                build = target / "build/msquic-src-08aa3284c5e195d6/out/build"
                subprocess.run(
                    [str(script)],
                    cwd=checkout,
                    env={
                        **os.environ,
                        "BUILD_DIR": str(build),
                        "PROFILE": profile.title(),
                    },
                    check=True,
                )
                fingerprint = (
                    target
                    / ".fingerprint/wgpu-core-deps-windows-linux-android-643054424402a332/dep-lib-wgpu_core_deps_windows_linux_android"
                )
                fingerprint.parent.mkdir(parents=True)
                fingerprint.write_bytes(b"cache")
                self.assertEqual(fingerprint.lstat().st_size, 5)
