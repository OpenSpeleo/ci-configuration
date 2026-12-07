"""Check the host capacity sampler against current slot leases."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(sys.platform in ("win32", "darwin"), "Windows and macOS sampler")
class CapacitySamplerTests(unittest.TestCase):
    def test_capacity_sampler_finishes_and_identifies_active_slot(self):
        sampler = Path(__file__).resolve().parents[1] / "measure-worker-capacity.py"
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
