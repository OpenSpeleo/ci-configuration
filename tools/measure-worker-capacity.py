"""Sample the native job volume and host RAM while workers run and clean up."""

import argparse
import ctypes
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import nullcontext, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path


def memory_available():
    if os.name == "nt":

        class MemoryStatus(ctypes.Structure):
            # MEMORYSTATUSEX, including its page-file and virtual-memory fields.
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("load", ctypes.c_uint32),
                ("physical_total", ctypes.c_uint64),
                ("physical_available", ctypes.c_uint64),
                ("remaining", ctypes.c_uint64 * 5),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError()
        return status.physical_available
    if sys.platform == "darwin":
        stats = subprocess.check_output(
            ["/usr/bin/vm_stat"],
            text=True,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
        page_size = re.search(r"page size of (\d+) bytes", stats)
        pages = dict(
            re.findall(r"^(Pages free|Pages inactive):\s*(\d+)", stats, re.MULTILINE)
        )
        if not page_size or len(pages) != 2:
            raise ValueError("vm_stat did not report free and inactive physical pages")
        return int(page_size[1]) * sum(map(int, pages.values()))
    raise ValueError("Worker qualification supports Windows and macOS")


def assigned_runners(slots):
    active = {}
    for marker in slots.glob("*/.scheduler-lease"):
        try:
            name = marker.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            continue  # The listener exited between listing and reading its marker.
        if name:
            active[marker.parent.name] = name
    return active


def emit(event, **fields):
    timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
    print(json.dumps({"event": event, "utc": timestamp, **fields}), flush=True)


def measure(slots, volume, interval, duration):
    started = time.monotonic()
    baseline = shutil.disk_usage(volume).free
    min_disk = baseline
    initial_ram = memory_available()
    min_ram = initial_ram
    samples = 0
    try:
        while True:
            free = shutil.disk_usage(volume).free
            available = memory_available()
            min_disk = min(min_disk, free)
            min_ram = min(min_ram, available)
            samples += 1
            emit(
                "sample",
                disk_free_bytes=free,
                memory_available_bytes=available,
                runners_by_slot=assigned_runners(slots),
            )
            elapsed = time.monotonic() - started
            if duration is not None and elapsed >= duration:
                break
            time.sleep(
                interval if duration is None else min(interval, duration - elapsed)
            )
    except KeyboardInterrupt:
        pass
    emit(
        "summary",
        samples=samples,
        elapsed_seconds=round(time.monotonic() - started, 3),
        initial_disk_free_bytes=baseline,
        minimum_disk_free_bytes=min_disk,
        peak_additional_disk_bytes=baseline - min_disk,
        initial_memory_available_bytes=initial_ram,
        minimum_memory_available_bytes=min_ram,
        peak_additional_memory_bytes=initial_ram - min_ram,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--slots", type=Path, required=True, help="Installed host's slots directory"
    )
    parser.add_argument(
        "--volume",
        type=Path,
        default=Path.home() / ".ospl-jobs" if os.name == "nt" else Path("/private/tmp"),
        help="Existing path on the job filesystem",
    )
    parser.add_argument("--interval-seconds", type=int, default=2)
    parser.add_argument(
        "--duration-seconds",
        type=int,
        help="Stop after this many seconds; otherwise use Ctrl+C",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Save JSON lines to a new file (default: standard output)",
    )
    args = parser.parse_args()
    if not args.slots.is_dir() or not args.volume.is_dir():
        parser.error("Both --slots and --volume must be existing directories")
    if args.interval_seconds < 1 or (
        args.duration_seconds is not None and args.duration_seconds < 1
    ):
        parser.error("Interval and duration must be positive")
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, signal.default_int_handler)
    output = (
        args.output.open("x", encoding="utf-8")
        if args.output
        else nullcontext(sys.stdout)
    )
    with output as stream, redirect_stdout(stream):
        measure(args.slots, args.volume, args.interval_seconds, args.duration_seconds)
