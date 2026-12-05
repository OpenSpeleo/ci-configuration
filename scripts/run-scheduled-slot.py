"""Serve one provisioned native runner slot using the NAS scheduler."""

import argparse
import json
import os
import shutil
import ssl
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


@contextmanager
def own_slot(root):
    """Hold an OS lock until exit; preserve an uncertain child's lease on disk."""
    with (root / ".scheduler.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def run(args):
    root = args.root.resolve(strict=True)
    if urlsplit(args.url).scheme != "https":
        raise ValueError("The scheduler URL requires HTTPS")
    tls = ssl.create_default_context(cafile=args.ca)
    tls.load_cert_chain(args.cert, args.key)
    listener = (
        root / "bin" / ("Runner.Listener.exe" if os.name == "nt" else "Runner.Listener")
    )
    if not listener.is_file():
        raise ValueError(f"Provision the runner in {root} first")
    env = dict(os.environ)
    for line in (root / ".env").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            key, value = line.split("=", 1)
            env[key] = value
    if Path(env["CI_RUNNER_ROOT"]).resolve() != root:
        raise ValueError("Slot environment belongs to another root")
    marker = root / ".scheduler-lease"
    if marker.exists():
        raise RuntimeError(f"Check for a surviving runner before clearing {marker}")
    child = None
    lease = ""
    finished = ""
    while True:
        if child is not None and child.poll() is not None:
            print(f"{lease} exited with status {child.returncode}", flush=True)
            marker.unlink()
            finished, child, lease = lease, None, ""
        report = {
            "slot": args.slot,
            "active": lease,
            "finished": finished,
            "available": child is None and shutil.disk_usage(root).free >= 50 * 1024**3,
        }
        request = Request(
            args.url.rstrip("/") + "/v1/slots/sync",
            data=json.dumps(report).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, context=tls, timeout=45) as response:
                assignment = json.load(response) if response.status == 200 else None
                finished = ""
        except (HTTPError, URLError, TimeoutError, ConnectionError) as exc:
            print(f"Scheduler unavailable: {exc}", flush=True)
            time.sleep(5)
            continue
        if assignment:
            if child is not None:
                raise RuntimeError("Scheduler assigned work to a busy slot")
            lease = assignment["lease"]
            with marker.open("x") as journal:
                journal.write(lease)
                journal.flush()
                os.fsync(journal.fileno())
            child = subprocess.Popen(
                [listener, "run"],
                cwd=root,
                env={**env, "ACTIONS_RUNNER_INPUT_JITCONFIG": assignment["jit"]},
            )
            print(f"Started {lease}", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--slot", required=True, type=int)
    for option in ("url", "ca", "cert", "key"):
        parser.add_argument("--" + option, required=True)
    args = parser.parse_args()
    with own_slot(args.root):
        run(args)
