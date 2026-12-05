"""Reclaim only the current runner's checkout at job boundaries."""

import os
import shutil
import socket
import subprocess
from pathlib import Path


def clean_workspace(root, workspace):
    """Remove one nested checkout; reject paths outside the instance work tree."""
    if workspace.is_symlink() or workspace.parent.is_symlink():
        raise ValueError("Checkout symlinks are not owned cleanup roots")
    work = root.resolve() / "_work"
    candidate = workspace.resolve()
    relative = candidate.relative_to(work)
    if len(relative.parts) != 2 or candidate.is_symlink():
        raise ValueError("Expected an instance-owned repository checkout")
    if candidate.exists():
        shutil.rmtree(candidate)


def main():
    """Clean after post actions, and recover abandoned files before checkout."""
    if not os.environ.get("SCCACHE_SERVER_PORT"):
        raise ValueError("Instance-specific sccache port is required")
    root = Path(os.environ["CI_RUNNER_ROOT"])
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    # The instance-specific endpoint is inherited from the runner service.
    sccache = shutil.which("sccache")
    if os.name == "nt":
        instance_binary = (
            Path(os.environ["CI_RUNNER_CACHE_ROOT"]) / "cargo/bin/sccache.exe"
        )
        if instance_binary.is_file():
            sccache = str(instance_binary)
    if sccache:
        stop = subprocess.run(
            [sccache, "--stop-server"], capture_output=True, text=True, check=False
        )
        if stop.returncode:
            # Fresh services and completed jobs often have no daemon to stop.
            try:
                with socket.create_connection(
                    ("127.0.0.1", int(os.environ["SCCACHE_SERVER_PORT"])), timeout=2
                ):
                    pass
            except ConnectionRefusedError:
                pass
            else:
                raise RuntimeError(
                    f"Could not stop the runner sccache server: {stop.stderr.strip()}"
                )
    clean_workspace(root, workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(root).free
    print(f"Runner free space: {free / 1024**3:.1f} GiB", flush=True)
    if free < 50 * 1024**3:
        raise OSError("Runner requires 50 GiB free after checkout cleanup")


if __name__ == "__main__":
    main()
