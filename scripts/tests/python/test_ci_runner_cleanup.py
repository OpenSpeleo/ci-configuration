"""Qualify checkout containment and sibling-instance isolation."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "cleanup", Path(__file__).parents[2] / "ci-runner-cleanup.py"
)
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)


class CleanupTests(unittest.TestCase):
    def test_owned_checkout_reclaimed_and_sibling_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "_work/repo/repo"
            sibling = root / "_work/other/other"
            workspace.mkdir(parents=True)
            sibling.mkdir(parents=True)
            cleanup.clean_workspace(root, workspace)
            self.assertFalse(workspace.exists())
            self.assertTrue(sibling.is_dir())

    def test_rejects_work_root_and_external_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path in (root / "_work", root / "outside/a"):
                with self.assertRaises(ValueError):
                    cleanup.clean_workspace(root, path)

    def test_rejects_checkout_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owned = root / "_work/repo/repo"
            owned.mkdir(parents=True)
            alias = root / "_work/alias"
            alias.symlink_to(owned.parent, target_is_directory=True)
            with self.assertRaises(ValueError):
                cleanup.clean_workspace(root, alias / "repo")
            self.assertTrue(owned.is_dir())
