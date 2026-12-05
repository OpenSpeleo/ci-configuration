"""Install the packaged FalconDev native runner for LAN caching.

Run with the instance stopped. Registration and OS service installation are
operator steps documented in docs/WORKERS.md.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

CATALOG = Path(__file__).with_name("ci-runner-packages.json")


def main():
    """Install the pinned host package, preserving registration state."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    endpoint = os.environ.get("CUSTOM_ACTIONS_RESULTS_URL", "")
    url = urlsplit(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or not endpoint.endswith("/")
        or url.username is not None
        or url.query
        or url.fragment
        or any(c.isspace() for c in endpoint)
    ):
        parser.error(
            "Set CUSTOM_ACTIONS_RESULTS_URL to the runner-reachable HTTP(S) cache URL with a trailing slash"
        )
    root = args.root.resolve()
    if root == Path(root.anchor) or root == Path.home():
        raise ValueError("Choose a dedicated runner installation directory")
    if root.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Runner installation must be outside the checkout")
    system = platform.system()
    arch = platform.machine().lower()
    key = (
        "win-x64"
        if system == "Windows" and arch in ("amd64", "x86_64")
        else "osx-arm64"
        if system == "Darwin" and arch == "arm64"
        else None
    )
    if key is None:
        raise ValueError("Provisioning supports Windows x64 and Apple Silicon")
    # Inspect executable paths, not names: sibling runner instances may be busy.
    if system == "Windows":
        processes = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | Select-Object -ExpandProperty ExecutablePath",
            ],
            text=True,
        )
    else:
        processes = subprocess.check_output(["ps", "-axo", "command="], text=True)
    if any(
        str(root / "bin" / name).lower() in processes.lower()
        for name in ("Runner.Listener", "Runner.Worker", "RunnerService")
    ):
        raise ValueError("Stop this runner instance before installation")
    port = int(os.environ["CI_RUNNER_SCCACHE_PORT"])
    if not 1024 <= port <= 65535:
        raise ValueError("Select a unique unprivileged sccache port per instance")
    package = json.loads(CATALOG.read_text())[key]
    with tempfile.TemporaryDirectory(prefix="titanmesh-runner-") as temporary:
        archive = Path(temporary) / "package"
        urllib.request.urlretrieve(package["url"], archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != package["sha256"]:
            raise ValueError("Runner package checksum mismatch")
        root.mkdir(parents=True, exist_ok=True)
        if key.startswith("win"):
            with zipfile.ZipFile(archive) as source:
                source.extractall(root)
        else:
            with tarfile.open(archive) as source:
                source.extractall(root, filter="data")
    shutil.copy2(
        Path(__file__).with_name("ci-runner-cleanup.py"), root / "ci-runner-cleanup.py"
    )
    python = shutil.which("python3") or shutil.which("python")
    if python is None:
        raise ValueError("Python is required by runner cleanup hooks")
    if system == "Windows":
        hook = root / "ci-runner-cleanup.ps1"
        hook.write_text(
            f"& '{python.replace(chr(39), chr(39) * 2)}' \"$PSScriptRoot/ci-runner-cleanup.py\"\nexit $LASTEXITCODE\n"
        )
    else:
        hook = root / "ci-runner-cleanup.sh"
        import shlex

        hook.write_text(
            "#!/bin/bash\nexec "
            + shlex.quote(python)
            + " "
            + shlex.quote(str(root / "ci-runner-cleanup.py"))
            + "\n"
        )
        hook.chmod(0o755)
    cache = root / "persistent-cache"
    cache.mkdir(exist_ok=True)
    env_path = root / ".env"
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    values = {
        "CUSTOM_ACTIONS_RESULTS_URL": endpoint,
        "SCCACHE_SERVER_PORT": str(port),
        "CI_RUNNER_ROOT": str(root),
        "CI_RUNNER_CACHE_ROOT": str(cache),
        "SCCACHE_DIR": str(cache / "sccache"),
        "ACTIONS_RUNNER_HOOK_JOB_STARTED": str(hook),
        "ACTIONS_RUNNER_HOOK_JOB_COMPLETED": str(hook),
    }
    # Remove the override used by earlier installations when upgrading in place.
    replaced = set(values) | {"ACTIONS_RESULTS_URL"}
    lines = [line for line in lines if line.partition("=")[0] not in replaced]
    env_path.write_text(
        "\n".join(lines + [f"{k}={v}" for k, v in values.items()]) + "\n"
    )
    print(f"Installed FalconDev runner at {root} with cache endpoint {endpoint}.")


if __name__ == "__main__":
    main()
