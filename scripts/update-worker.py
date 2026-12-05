"""Upgrade installed OpenSpeleo worker services using their scheduler credentials."""

import argparse
import ctypes
import hashlib
import io
import json
import os
import platform
import plistlib
import re
import shlex
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

PREFIX = "org.openspeleo.scheduler."
WINDOWS = os.name == "nt"


def installations():
    """Discover credentials and scheduler addresses from registered slot actions."""
    if WINDOWS:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise SystemExit(
                "Open PowerShell as administrator under the runner account."
            )
        command = (
            "$ErrorActionPreference='Stop'; "
            "$tasks=@(Get-ScheduledTask | Where-Object { $_.TaskName -like 'org.openspeleo.scheduler.*' } | "
            "ForEach-Object { @{ name=$_.TaskName; args=$_.Actions[0].Arguments } }); "
            "ConvertTo-Json -InputObject $tasks -Compress"
        )
        raw = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", command], text=True
        )
        tasks = [
            (r["name"], [v.strip('"') for v in shlex.split(r["args"], posix=False)])
            for r in json.loads(raw)
        ]
        folder = Path(os.environ["LOCALAPPDATA"])
    else:
        if platform.system() != "Darwin":
            raise SystemExit("Run this on the Windows or macOS worker.")
        tasks = []
        for path in (Path.home() / "Library/LaunchAgents").glob(PREFIX + "*.plist"):
            record = plistlib.loads(path.read_bytes())
            tasks.append((record["Label"], record["ProgramArguments"]))
        folder = Path.home() / "Library/Application Support"
    hosts = {}
    for label, args in sorted(tasks):
        match = re.fullmatch(re.escape(PREFIX) + r"([a-z0-9-]+)\.[0-9]+", label)
        if not match:
            continue
        host = match[1]
        base = folder / "OpenSpeleo/scheduler" / host
        cert = Path(args[args.index("--cert") + 1])
        if not cert.resolve().is_relative_to((base / "bundles").resolve()):
            continue
        if host not in hosts:
            url = args[args.index("--url") + 1]
            if not url.startswith("https://"):
                raise ValueError("Worker requires an HTTPS scheduler address")
            hosts[host] = (base, url.rstrip("/"), cert.parent, [])
        hosts[host][3].append(label)
    if not hosts:
        raise SystemExit("No installed workers found for this account.")
    return hosts


def publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
    try:
        temp.chmod(path.stat().st_mode if path.exists() else 0o600)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def stop_slots(labels):
    for label in labels:
        if WINDOWS:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"$ErrorActionPreference='Stop'; Stop-ScheduledTask -TaskName '{label}'",
                ],
                check=True,
            )
        else:
            target = f"gui/{os.getuid()}/{label}"
            if (
                subprocess.run(
                    ["launchctl", "print", target],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode
                == 0
            ):
                subprocess.run(["launchctl", "bootout", target], check=True)


@contextmanager
def service_update(labels):
    """Retain the installed service definitions until the new workers connect."""
    folder = Path.home() / "Library/LaunchAgents"
    definitions = {}
    for label in labels:
        if WINDOWS:
            definitions[label] = subprocess.check_output(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; Export-ScheduledTask -TaskName '{label}'",
                ]
            ).decode("utf-8-sig")
        else:
            definitions[label] = (folder / (label + ".plist")).read_bytes()
    try:
        stop_slots(labels)
        yield
    except BaseException:
        for label, definition in definitions.items():
            if WINDOWS:
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"$ErrorActionPreference='Stop'; Register-ScheduledTask -TaskName '{label}' -Xml $env:OSPL_RESTORE_TASK -Force | Out-Null; Start-ScheduledTask -TaskName '{label}'",
                    ],
                    env={**os.environ, "OSPL_RESTORE_TASK": definition},
                    check=True,
                )
            else:
                stop_slots([label])
                path = folder / (label + ".plist")
                publish(path, definition)
                subprocess.run(
                    ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
                    check=True,
                )
        raise


def update(host, base, url, credentials, labels):
    tls = ssl.create_default_context(cafile=str(credentials / "server-ca.pem"))
    tls.load_cert_chain(credentials / "host.pem", credentials / "host-key.pem")
    owner = uuid.uuid4().hex

    def contact(method):
        req = urllib.request.Request(
            url + "/v1/hosts/update", method=method, headers={"X-Update-ID": owner}
        )
        with urllib.request.urlopen(req, context=tls, timeout=30) as response:
            return response.read()

    payload = contact("POST")
    try:
        with (
            zipfile.ZipFile(io.BytesIO(payload)) as archive,
            tempfile.TemporaryDirectory() as temp,
        ):
            config = json.loads(archive.read("worker.json"))
            if config["host"] != host or config["url"].rstrip("/") != url:
                raise ValueError("Update bundle does not match the installed worker")
            names = sorted(archive.namelist())
            if any(Path(n).name != n or n in (".", "..") for n in names):
                raise ValueError("Unexpected path in worker bundle")
            digest = hashlib.sha256()
            for name in names:
                if name not in ("host-key.pem", "host.pem"):
                    digest.update(
                        name.encode()
                        + b"\0"
                        + hashlib.sha256(archive.read(name)).digest()
                    )
            revision = digest.hexdigest()
            script = Path(__file__).resolve()
            newest = archive.read("update-worker.py")
            if script.read_bytes() != newest:
                publish(script, newest)
            if launcher := os.environ.get("OSPL_UPDATE_LAUNCHER"):
                path = Path(launcher).resolve()
                expected = "start.cmd" if WINDOWS else "start.sh"
                if path != script.with_name(expected):
                    raise ValueError("Unexpected update launcher path")
                latest_launcher = archive.read(expected)
                if path.read_bytes() != latest_launcher:
                    publish(path, latest_launcher)
            marker = base / "installed-update"
            if marker.exists() and marker.read_text() == revision:
                print(f"{host} is up to date.")
                return
            archive.extractall(temp)
            if any((base / "slots").glob("*/.scheduler-lease")):
                raise RuntimeError(
                    "An unfinished local lease exists. Workers were left running."
                )
            with service_update(labels):
                started = time.time()
                # Let the old supervisor release its slot before the new one starts.
                for label in labels:
                    lock = base / "slots" / label.rsplit(".", 1)[1] / ".scheduler.lock"
                    if not lock.exists():
                        continue
                    for attempt in range(50):
                        try:
                            with lock.open("r+b") as stream:
                                if WINDOWS:
                                    import msvcrt

                                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                                else:
                                    import fcntl

                                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except OSError:
                            if attempt == 49:
                                raise
                            time.sleep(0.2)
                subprocess.run(
                    [sys.executable, str(Path(temp) / "install-scheduled-host.py")],
                    check=True,
                    timeout=300,
                )
                if not WINDOWS:
                    beats = [
                        base / "slots" / str(n) / ".scheduler-heartbeat"
                        for n in range(1, config["slots"] + 1)
                    ]
                    for attempt in range(60):
                        if all(
                            p.exists() and p.stat().st_mtime >= started for p in beats
                        ):
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError(
                            "Updated workers did not connect to the scheduler."
                        )
            publish(marker, revision.encode())
            print(f"Updated {host} ({config['slots']} slots).")
    finally:
        contact("DELETE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    for host, values in installations().items():
        try:
            update(host, *values)
        except urllib.error.HTTPError as exc:
            raise SystemExit(
                f"{host}: scheduler returned {exc.code}: {exc.read().decode()}"
            ) from None


if __name__ == "__main__":
    main()
