"""Serve one provisioned native runner slot using the NAS scheduler."""

import argparse
import hashlib
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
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


def remove_job_tree(path):
    """Reclaim an owned job tree, including read-only checkout files on Windows."""
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Refusing redirected cleanup directory: {path}")
    if os.name == "nt":
        # Use the extended-length namespace even in processes started before the
        # long-path registry setting took effect. Keep UNC shares valid too.
        name = str(path)
        if not name.startswith("\\\\?\\"):
            name = ("UNC\\" + name[2:]) if name.startswith("\\\\") else name
            path = Path("\\\\?\\" + name)
    if not path.exists():
        return

    def retry_readonly(function, name, error):
        if isinstance(error[1], FileNotFoundError):
            return  # Another process already removed this entry.
        if os.name != "nt" or not isinstance(error[1], PermissionError):
            raise error[1]
        target = Path(name)
        if target.is_symlink() or not target.resolve().is_relative_to(path):
            raise error[1]
        target.chmod(stat.S_IWRITE | stat.S_IREAD)
        function(name)

    for attempt in range(5):
        try:
            shutil.rmtree(path, onerror=retry_readonly)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(1)


def job_directory(root):
    """Give each slot a stable, private workspace with room for native build paths."""
    if os.name == "nt":
        parent = Path.home().resolve() / ".ospl-jobs"
        parent.mkdir(mode=0o700, exist_ok=True)
        if parent.resolve() != parent:
            raise ValueError(f"Refusing redirected worker directory: {parent}")
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()
        return parent / key[:16]
    if sys.platform != "darwin":
        return root / "current-job"
    parent = Path("/private/tmp") / f"openspeleo-jobs-{os.getuid()}"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError(
            f"Expected a private worker directory owned by this user: {parent}"
        )
    # Distinct for every installed slot, stable across supervisor restarts.
    # Leave room under Darwin’s Unix socket limit for tool-generated suffixes.
    return parent / hashlib.sha256(os.fsencode(root)).hexdigest()[:24]


def launch_job(root, job, env, jit):
    """Start the listener from a clean, disposable copy of the runner package."""
    job.mkdir(mode=0o700)
    try:
        for directory in ("bin", "externals"):
            shutil.copytree(root / directory, job / directory, symlinks=True)
        cache = job / "cache"
        cache.mkdir()
        temp = job / "tmp"
        temp.mkdir()
        local_env = {
            "CI_RUNNER_ROOT": job,
            "CI_RUNNER_CACHE_ROOT": cache,
            "SCCACHE_DIR": cache / "sccache",
            "RUNNER_TOOL_CACHE": cache / "tools",
            "AGENT_TOOLSDIRECTORY": cache / "tools",
            "XDG_CACHE_HOME": cache,
            "CARGO_HOME": cache / "cargo",
            "RUSTUP_HOME": cache / "rustup",
            "UV_CACHE_DIR": cache / "uv",
            "UV_PYTHON_INSTALL_DIR": cache / "uv-python",
            "UV_PYTHON_BIN_DIR": cache / "uv-bin",
            "PIP_CACHE_DIR": cache / "pip",
            "BUN_INSTALL_CACHE_DIR": cache / "bun",
            "npm_config_cache": cache / "npm",
            "PREK_HOME": cache / "prek",
            "AZURE_CONFIG_DIR": job / "azure",
            "TMP": temp,
            "TEMP": temp,
            "TMPDIR": temp,
        }
        listener = (
            job
            / "bin"
            / ("Runner.Listener.exe" if os.name == "nt" else "Runner.Listener")
        )
        # Persistent runners clean their shared checkout with hooks. Scheduled jobs
        # own this entire tree and reclaim it only after the listener exits.
        # Windows treats names case-insensitively. Popen can receive mixed-case
        # names from a slot's .env in addition to Python's uppercase os.environ.
        child_env = (
            {key.upper(): value for key, value in env.items()}
            if os.name == "nt"
            else env.copy()
        )
        for phase in ("STARTED", "COMPLETED"):
            key = f"ACTIONS_RUNNER_HOOK_JOB_{phase}"
            if Path(child_env.get(key, "")).name in (
                "ci-runner-cleanup.sh",
                "ci-runner-cleanup.ps1",
            ):
                del child_env[key]
        return subprocess.Popen(
            [listener, "run"],
            cwd=job,
            env={
                **child_env,
                **{key: str(value) for key, value in local_env.items()},
                "ACTIONS_RUNNER_INPUT_JITCONFIG": jit,
            },
        )
    except Exception:
        remove_job_tree(job)
        raise


def run(args):
    revision_file = Path(__file__).with_name("worker-commit")
    commit = revision_file.read_text().strip() if revision_file.exists() else ""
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
            env[key.upper() if os.name == "nt" else key] = value
    if Path(env["CI_RUNNER_ROOT"]).resolve() != root:
        raise ValueError("Slot environment belongs to another root")
    marker = root / ".scheduler-lease"
    if marker.exists():
        raise RuntimeError(f"Check for a surviving runner before clearing {marker}")
    # Migrate idle scheduled slots and clear any abandoned pre-launch data.
    job = job_directory(root)
    cleanup = list(
        dict.fromkeys(
            [root / "current-job", root / "_work", root / "persistent-cache", job]
        )
    )
    cleanup_error = None
    child = None
    lease = ""
    finished = ""
    last_error = None
    while True:
        if child is not None and child.poll() is not None:
            print(f"{lease} exited with status {child.returncode}", flush=True)
            cleanup.append(job)
            marker.unlink()
            finished, child, lease = lease, None, ""
        while cleanup:
            try:
                remove_job_tree(cleanup[-1])
            except OSError as exc:
                if str(exc) != cleanup_error:
                    print(f"Workspace cleanup pending: {exc}", flush=True)
                    cleanup_error = str(exc)
                break
            cleanup.pop()
            cleanup_error = None
        report = {
            "slot": args.slot,
            "commit": commit,
            "active": lease,
            "finished": finished,
            "available": child is None
            and not cleanup
            and shutil.disk_usage(job.parent).free >= 50 * 1024**3,
        }
        request = Request(
            args.url.rstrip("/") + "/v1/slots/sync",
            data=json.dumps(report).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, context=tls, timeout=45) as response:
                assignment = json.load(response) if response.status == 200 else None
                (root / ".scheduler-heartbeat").touch()
                last_error = None
                finished = ""
        except (HTTPError, URLError, TimeoutError, ConnectionError) as exc:
            if str(exc) != last_error:
                print(f"Scheduler unavailable at {args.url}: {exc}", flush=True)
                last_error = str(exc)
            time.sleep(5)
            continue
        if assignment:
            if not report["available"]:
                raise RuntimeError("Scheduler assigned work to an unavailable slot")
            lease = assignment["lease"]
            with marker.open("x") as journal:
                journal.write(lease)
                journal.flush()
                os.fsync(journal.fileno())
            try:
                child = launch_job(root, job, env, assignment["jit"])
            except Exception:
                # No child was started. Release the local interlock so startup can retry.
                marker.unlink()
                raise
            print(f"Started {lease}", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--slot", required=True, type=int)
    for option in ("url", "ca", "cert", "key"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()
    if args.log:
        log = args.log.open("w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"Starting slot {args.slot} for {args.url}", flush=True)
    with own_slot(args.root):
        run(args)
