"""Upgrade installed OpenSpeleo worker services using their scheduler credentials."""

import argparse
import ctypes
import io
import json
import os
import platform
import plistlib
import re
import runpy
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

PREFIX = "org.openspeleo.scheduler."
WINDOWS = os.name == "nt"


@contextmanager
def maintenance():
    """Exclude another install, update or uninstall while services are being replaced."""
    if WINDOWS:
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        create.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        ctypes.set_last_error(0)
        handle = create(None, False, r"Global\OpenSpeleoWorkerMaintenance")
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        try:
            if error == 183:  # ERROR_ALREADY_EXISTS
                raise SystemExit("Another worker maintenance command is running.")
            yield
        finally:
            kernel.CloseHandle(handle)
    else:
        if platform.system() != "Darwin":
            raise SystemExit("Run this on the Windows or macOS worker.")
        import fcntl

        folder = Path.home() / "Library/Application Support/OpenSpeleo"
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder, os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(
                    "Another worker maintenance command is running."
                ) from None
            yield
        finally:
            os.close(fd)


def installations(*, uninstall=False):
    """Discover credentials and scheduler addresses from registered slot actions."""
    if WINDOWS:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise SystemExit(
                "Open PowerShell as administrator under the runner account."
            )
        command = (
            "$ErrorActionPreference='Stop'; "
            "$who=[Security.Principal.WindowsIdentity]::GetCurrent(); "
            "$tasks=@(Get-ScheduledTask | Where-Object { $_.TaskName -like 'org.openspeleo.scheduler.*' } | "
            "ForEach-Object { @{ name=$_.TaskName; args=$_.Actions[0].Arguments; root=$_.Actions[0].WorkingDirectory; own=($_.Principal.UserId -in @($who.Name,$who.User.Value)) } }); "
            "ConvertTo-Json -InputObject $tasks -Compress"
        )
        raw = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", command], text=True
        )
        tasks = [
            (
                r["name"],
                [v.strip('"') for v in shlex.split(r["args"] or "", posix=False)],
                r["root"],
                r["own"],
            )
            for r in json.loads(raw)
        ]
        folder = Path(os.environ["LOCALAPPDATA"])
    else:
        if platform.system() != "Darwin":
            raise SystemExit("Run this on the Windows or macOS worker.")
        tasks = []
        for path in (Path.home() / "Library/LaunchAgents").glob(PREFIX + "*.plist"):
            if uninstall:
                tasks.append((path.stem, [], "", True))
                try:
                    record = plistlib.loads(path.read_bytes())
                except (plistlib.InvalidFileException, ValueError):
                    continue
                if record.get("Label") == path.stem:
                    tasks[-1] = (
                        path.stem,
                        record.get("ProgramArguments", []),
                        "",
                        True,
                    )
            else:
                record = plistlib.loads(path.read_bytes())
                tasks.append((record["Label"], record["ProgramArguments"], "", True))
        if uninstall:
            known = {label for label, _, _, _ in tasks}
            for row in subprocess.check_output(
                ["launchctl", "list"], text=True
            ).splitlines():
                label = row.split()[-1]
                if label.startswith(PREFIX) and label not in known:
                    tasks.append((label, [], "", True))
        folder = Path.home() / "Library/Application Support"
    hosts = {}
    other_profile = []
    for label, args, working_dir, same_user in sorted(tasks):
        match = re.fullmatch(re.escape(PREFIX) + r"([a-z0-9-]+)\.[0-9]+", label)
        if not match:
            continue
        host = match[1]
        base = folder / "OpenSpeleo/scheduler" / host
        try:
            credentials = tuple(
                Path(args[args.index(flag) + 1]) for flag in ("--cert", "--key", "--ca")
            )
            url = args[args.index("--url") + 1]
        except (ValueError, IndexError):
            if not uninstall:
                raise
            credentials, url = (), ""
        if not (
            (
                credentials
                and credentials[0]
                .resolve()
                .is_relative_to((base / "bundles").resolve())
            )
            or (
                uninstall
                and (
                    same_user
                    or (
                        working_dir
                        and Path(working_dir).resolve().is_relative_to(base.resolve())
                    )
                )
            )
        ):
            other_profile.append(label)
            continue
        if url and not url.startswith("https://"):
            raise ValueError("Worker requires an HTTPS scheduler address")
        if host not in hosts:
            hosts[host] = (base, url.rstrip("/"), [], [])
        if credentials:
            hosts[host][2].append(credentials)
        hosts[host][3].append(label)
    if uninstall:
        if other_profile:
            raise SystemExit(
                "Run uninstall under the Windows account owning tasks: "
                + ", ".join(other_profile)
            )
        return hosts
    if not hosts:
        if WINDOWS:
            if other_profile:
                raise SystemExit(
                    "Registered tasks use credentials outside this Windows profile: "
                    + ", ".join(other_profile)
                    + ". Open elevated PowerShell as their Task Scheduler Run As user."
                )
            raise SystemExit(
                "No OpenSpeleo slot tasks are registered on this PC. Run start.cmd uninstall "
                "from the extracted Windows Runner bundle as the CI user in elevated PowerShell."
            )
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


def process_snapshot():
    """Read parentage and process birth times so a reused PID is never targeted."""
    if WINDOWS:
        command = (
            "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,"
            "@{n='born';e={$_.CreationDate.ToFileTimeUtc().ToString()}},CommandLine | ConvertTo-Json -Compress"
        )
        rows = json.loads(
            subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-Command", command], text=True
            )
        )
        return {
            r["ProcessId"]: (r["ParentProcessId"], r["born"], r["CommandLine"] or "")
            for r in rows
        }
    rows = subprocess.check_output(
        ["ps", "-axww", "-o", "pid=,ppid=,lstart=,command="],
        env={**os.environ, "LC_ALL": "C"},
        text=True,
    ).splitlines()
    result = {}
    for row in rows:
        fields = row.split(None, 7)
        if len(fields) >= 7:
            result[int(fields[0])] = (
                int(fields[1]),
                " ".join(fields[2:7]),
                fields[7] if len(fields) == 8 else "",
            )
    return result


def worker_processes(hosts, processes):
    """Identify installed supervisors and their descendants before stopping services."""
    selected = set()
    for base, _, credentials, labels in hosts.values():
        for (cert, _, _), label in zip(credentials, labels, strict=True):
            supervisor = os.path.normcase(str(cert.with_name("run-scheduled-slot.py")))
            root = os.path.normcase(str(base / "slots" / label.rsplit(".", 1)[1]))
            for pid, (_, _, command) in processes.items():
                cmd = os.path.normcase(command)
                if supervisor in cmd and "--root" in cmd and root in cmd:
                    selected.add(pid)
    return process_tree(selected, processes)


def process_tree(selected, processes):
    while (
        descendants := {
            pid for pid, (parent, _, _) in processes.items() if parent in selected
        }
        - selected
    ):
        selected.update(descendants)
    return {pid: processes[pid][1] for pid in selected}


def shutdown(hosts):
    """Stop this account's installed slots and any job children that survive service stop."""
    tracked = worker_processes(hosts, process_snapshot())
    stop_slots([label for _, _, _, labels in hosts.values() for label in labels])
    terminate_processes(tracked)
    for base, _, _, _ in hosts.values():
        for marker in (base / "slots").glob("*/.scheduler-lease"):
            marker.unlink(missing_ok=True)
    print(
        "Stopped worker services and active jobs on " + ", ".join(sorted(hosts)) + "."
    )


def terminate_processes(tracked):
    deadline = time.monotonic() + 30
    while tracked:
        current = process_snapshot()
        tracked = {
            pid: born
            for pid, born in tracked.items()
            if pid in current and current[pid][1] == born
        }
        if not tracked:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Worker processes still running: {sorted(tracked)}")
        for pid in tracked:
            if WINDOWS:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                    check=False,
                    capture_output=True,
                )
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(0.2)


@contextmanager
def service_update(labels, force_hosts=None):
    """Retain the installed service definitions until the new workers connect."""
    folder = Path.home() / "Library/LaunchAgents"
    definitions = {}
    running = set()
    for label in labels:
        if WINDOWS:
            if (
                subprocess.check_output(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"(Get-ScheduledTask -TaskName '{label}').State",
                    ],
                    text=True,
                ).strip()
                == "Running"
            ):
                running.add(label)
            definitions[label] = subprocess.check_output(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; Export-ScheduledTask -TaskName '{label}'",
                ]
            ).decode("utf-8-sig")
        else:
            if (
                subprocess.run(
                    ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ).returncode
                == 0
            ):
                running.add(label)
            definitions[label] = (folder / (label + ".plist")).read_bytes()
    try:
        if force_hosts:
            shutdown(force_hosts)
        else:
            stop_slots(running)
        for label in labels:
            if WINDOWS:
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"$ErrorActionPreference='Stop'; Unregister-ScheduledTask -TaskName '{label}' -Confirm:$false",
                    ],
                    check=True,
                )
            else:
                (folder / (label + ".plist")).unlink()
        yield
    except BaseException:
        for label, definition in definitions.items():
            if WINDOWS:
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"$ErrorActionPreference='Stop'; Register-ScheduledTask -TaskName '{label}' -Xml $env:OSPL_RESTORE_TASK -Force | Out-Null"
                        + (
                            f"; Start-ScheduledTask -TaskName '{label}'"
                            if label in running
                            else ""
                        ),
                    ],
                    env={**os.environ, "OSPL_RESTORE_TASK": definition},
                    check=True,
                )
            else:
                stop_slots([label])
                path = folder / (label + ".plist")
                publish(path, definition)
                if label not in running:
                    continue
                subprocess.run(
                    ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
                    check=True,
                )
        raise


def worker_tls(base, credentials, launcher_dir):
    """Load a host keypair and the NAS trust anchor before replacing any services."""
    candidates = list(credentials)
    for cert in sorted(
        (base / "bundles").glob("*/host.pem"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        candidates.append(
            (cert, cert.with_name("host-key.pem"), cert.with_name("server-ca.pem"))
        )
    # A platform ZIP contains the deployment CA even when it has no named host key.
    authorities = list(dict.fromkeys(ca for _, _, ca in candidates))
    authorities.append(launcher_dir / "server-ca.pem")
    for cert, key, ca in candidates:
        if not cert.is_file() or not key.is_file():
            continue
        authority = next((p for p in (ca, *authorities) if p.is_file()), None)
        if authority:
            tls = ssl.create_default_context(cafile=str(authority))
            tls.load_cert_chain(cert, key)
            return tls
    searched = ", ".join(map(str, authorities))
    raise SystemExit(
        f"{base.name}: could not find a complete installed host.pem/host-key.pem pair and server-ca.pem. Checked {base / 'bundles'} and the CA paths: {searched}"
    )


def connection(values, owner, force):
    base, url, credentials, _ = values
    tls = worker_tls(base, credentials, Path(__file__).resolve().parent)

    def contact(method, payload=None):
        req = urllib.request.Request(
            url + "/v1/hosts/update",
            method=method,
            data=json.dumps(payload).encode() if payload else None,
            headers={
                "X-Update-ID": owner,
                "X-Worker-Force": "1" if force else "0",
                "X-Worker-Replace": "1",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, context=tls, timeout=30) as response:
            return response.read()

    return contact


def canonical_host(hosts):
    if len(hosts) == 1:
        return next(iter(hosts))
    claimed = [
        name
        for name, (base, _, _, _) in hosts.items()
        if (base / "enrollment-claim").is_file()
    ]
    if len(claimed) == 1:
        return claimed[0]
    custom = [
        name
        for name in claimed or hosts
        if name not in {"mac-1", "mac-2", "windows-1", "windows-2"}
    ]
    if len(custom) == 1:
        return custom[0]
    choices = ", ".join(sorted(hosts))
    if sys.stdin.isatty():
        choice = input(
            f"Multiple machine registrations exist. Which name should remain ({choices})? "
        ).strip()
        if choice in hosts:
            return choice
    raise SystemExit(
        f"Cannot identify the machine to keep among {choices}. Run update interactively."
    )


def machine_id(bundle):
    return runpy.run_path(str(bundle / "worker-machine.py"))["machine_id"]()


def update(hosts, *, force=False):
    host = canonical_host(hosts)
    base, url, _, labels = hosts[host]
    if any(v[1] != url or v[0].parent != base.parent for v in hosts.values()):
        raise SystemExit(
            "The installations belong to different schedulers or accounts."
        )
    owner = uuid.uuid4().hex
    with ExitStack() as drains:
        for name, values in hosts.items():
            # Preserve the TLS context across local directory replacement.
            contact = connection(values, owner, force)
            data = contact("POST")
            drains.callback(contact, "DELETE")
            if name == host:
                payload = data
                primary = contact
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
            archive.extractall(temp)
            machine = machine_id(Path(temp))
            if not force and any(
                any((v[0] / "slots").glob("*/.scheduler-lease")) for v in hosts.values()
            ):
                raise RuntimeError("A worker still owns a local job.")
            remove_tree = runpy.run_path(str(Path(temp) / "run-scheduled-slot.py"))[
                "remove_job_tree"
            ]
            all_labels = [label for values in hosts.values() for label in values[3]]
            with (
                service_update(all_labels, hosts if force else None),
                ExitStack() as restore,
            ):
                started = time.time()
                old_dirs = []
                for name, (directory, _, _, _) in hosts.items():
                    old = directory.with_name(".replacing-" + owner + "-" + name)
                    directory.rename(old)
                    old_dirs.append(old)
                    restore.callback(restore_directory, directory, old, remove_tree)
                    if name == host:
                        directory.mkdir(mode=0o700)
                        claim = old / "enrollment-claim"
                        if claim.exists():
                            shutil.copy2(claim, directory / claim.name)
                restore.callback(stop_replacements, labels)
                subprocess.run(
                    [sys.executable, str(Path(temp) / "install-scheduled-host.py")],
                    check=True,
                    timeout=300,
                    env={**os.environ, "OSPL_REPLACEMENT_CHILD": "1"},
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
                primary("PATCH", {"machine": machine, "hosts": list(hosts)})
                restore.pop_all()
            for old in old_dirs:
                remove_tree(old)
            print(f"Updated {host} ({config['slots']} slots).")


def stop_replacements(labels):
    if WINDOWS:
        for label in labels:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"$t=Get-ScheduledTask -TaskName '{label}' -ErrorAction SilentlyContinue; if ($t) {{ $t | Stop-ScheduledTask; $t | Unregister-ScheduledTask -Confirm:$false }}",
                ],
                check=True,
            )
    else:
        stop_slots(labels)


def restore_directory(directory, old, remove_tree):
    if directory.exists():
        remove_tree(directory)
    old.rename(directory)


def uninstall_processes(state, jobs, processes):
    """Include detached job listeners as well as the supervisor's process tree."""
    state_prefix, jobs_prefix = (
        os.path.normcase(str(path) + os.sep) for path in (state, jobs)
    )
    roots = set()
    for pid, (_, _, command) in processes.items():
        cmd = os.path.normcase(command)
        supervisor = re.match(
            r'^"?(?:.*[/\\])?python(?:w|[0-9.t]*)(?:\.exe)?"?\s+(?:-u\s+)?"?'
            + re.escape(state_prefix),
            cmd,
            re.IGNORECASE,
        )
        if cmd.lstrip('"').startswith((jobs_prefix, state_prefix)) or (
            supervisor and "run-scheduled-slot.py" in cmd and "--root" in cmd
        ):
            roots.add(pid)
    return process_tree(roots, processes)


def retire_registration(name, url, candidates, claims, launcher, machine):
    if not url.startswith("https://"):
        raise ValueError("Missing HTTPS scheduler address")
    attempts = [(cert, key, ca, "") for cert, key, ca in candidates]
    kit = launcher / "enroll.pem"
    attempts.extend(
        (kit, kit.with_name("enroll-key.pem"), launcher / "server-ca.pem", claim)
        for claim in (claims or [""])
    )
    last_error = "Missing host credentials or enrollment kit"
    for cert, key, ca, claim in attempts:
        if not cert.is_file() or not key.is_file():
            continue
        try:
            tls = ssl.create_default_context(
                cafile=str(ca if ca.is_file() else launcher / "server-ca.pem")
            )
            tls.load_cert_chain(cert, key)
        except OSError as exc:
            last_error = str(exc)
            continue
        request = urllib.request.Request(
            url.rstrip("/") + "/v1/hosts/" + name + "/registration",
            method="DELETE",
            headers={
                "X-Worker-Machine": machine,
                **({"X-Worker-Claim": claim} if claim else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, context=tls, timeout=15) as response:
                if response.status != 204:
                    raise ValueError(f"Unexpected scheduler response {response.status}")
                return
        except urllib.error.HTTPError as exc:
            if exc.code != 403:
                raise
            last_error = "Scheduler refused these credentials (403)"
        except urllib.error.URLError as exc:
            if not isinstance(exc.reason, ssl.SSLError):
                raise
            last_error = str(exc.reason)
    raise ValueError(last_error)


def uninstall():
    hosts = installations(uninstall=True)
    launcher = Path(__file__).resolve().parent
    config_file = launcher / "worker.json"
    try:
        config = json.loads(config_file.read_text()) if config_file.is_file() else {}
        if not isinstance(config, dict):
            config = {}
    except (OSError, ValueError):
        config = {}  # Service definitions can still identify the scheduler.
    state = (
        Path(os.environ["LOCALAPPDATA"])
        if WINDOWS
        else Path.home() / "Library/Application Support"
    ) / "OpenSpeleo/scheduler"
    jobs = (
        Path.home() / ".ospl-jobs"
        if WINDOWS
        else Path("/private/tmp") / f"openspeleo-jobs-{os.getuid()}"
    )
    for path in (state, jobs):
        if path.resolve() != path or path.is_symlink() or launcher.is_relative_to(path):
            raise ValueError(f"Unsafe uninstall directory: {path}")
    # Everything under these dedicated roots belongs to this account's slots.
    # Recover names and credentials even after the updater removed its services.
    names = {}
    for directory in state.glob("*"):
        match = re.fullmatch(
            r"(?:\.replacing-[a-f0-9]{32}-)?([a-z0-9][a-z0-9-]{0,62})", directory.name
        )
        if match and directory.is_dir() and directory.resolve() == directory:
            names.setdefault(match[1], []).append(directory)
    for name in hosts:
        names.setdefault(name, [])
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", str(config.get("host", ""))):
        names.setdefault(config["host"], [])

    labels = [label for _, _, _, labels in hosts.values() for label in labels]
    tracked = uninstall_processes(state, jobs, process_snapshot())
    stop_replacements(labels)
    if not WINDOWS:
        for label in labels:
            (Path.home() / "Library/LaunchAgents" / (label + ".plist")).unlink(
                missing_ok=True
            )
    tracked.update(uninstall_processes(state, jobs, process_snapshot()))
    terminate_processes(tracked)
    if uninstall_processes(state, jobs, process_snapshot()) or installations(
        uninstall=True
    ):
        raise RuntimeError(
            "A worker service or runner is still active. Run uninstall again."
        )
    failures = []
    machine = None
    for name, directories in names.items():
        _, url, credentials, _ = hosts.get(name, (None, "", [], []))
        candidates, claims = list(credentials), []
        if config.get("host") == name:
            candidates.append(
                tuple(
                    launcher / f for f in ("host.pem", "host-key.pem", "server-ca.pem")
                )
            )
        for directory in directories:
            for cert in (directory / "bundles").glob("*/host.pem"):
                candidates.append(
                    (
                        cert,
                        cert.with_name("host-key.pem"),
                        cert.with_name("server-ca.pem"),
                    )
                )
            claim = directory / "enrollment-claim"
            if claim.is_file() and claim.resolve() == claim:
                value = claim.read_bytes()[:65].strip()
                if re.fullmatch(rb"[a-f0-9]{64}", value):
                    claims.append(value.decode("ascii"))
        try:
            if machine is None:
                machine = machine_id(launcher)
            retire_registration(
                name,
                url or config.get("url", ""),
                candidates,
                claims,
                launcher,
                machine,
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            failures.append(f"{name}: {exc}")
    remove = runpy.run_path(str(launcher / "run-scheduled-slot.py"))["remove_job_tree"]
    remove(jobs)
    remove(state)
    if config.get("host") or (launcher / "host-key.pem").exists():
        for path in ("host.pem", "host-key.pem", "worker.json"):
            (launcher / path).unlink(missing_ok=True)
    print(
        "Uninstalled local worker services, jobs, credentials and workspaces.",
        flush=True,
    )
    if failures:
        raise SystemExit(
            "NAS registrations still require verification in dashboard Worker setup: "
            + "; ".join(failures)
        )
    if names:
        print("Retired NAS registrations: " + ", ".join(sorted(names)) + ".")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=["shutdown", "uninstall"])
    parser.add_argument(
        "--force",
        action="store_true",
        help="Stop active jobs before replacing this worker",
    )
    args = parser.parse_args()
    try:
        with maintenance():
            if args.command == "uninstall":
                uninstall()
            elif args.command == "shutdown":
                shutdown(installations())
            else:
                update(installations(), force=args.force)
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"Scheduler returned {exc.code}: {exc.read().decode()}"
        ) from None


if __name__ == "__main__":
    main()
