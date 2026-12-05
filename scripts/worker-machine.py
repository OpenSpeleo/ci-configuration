"""Identify a physical worker consistently across names and account installations."""

import hashlib
import plistlib
import subprocess
import sys
import uuid


def windows_identity(firmware, installation):
    installation = uuid.UUID(installation)
    if installation.int in (0, 2**128 - 1):
        raise ValueError("Windows MachineGuid is missing")
    firmware = uuid.UUID(firmware).bytes
    legacy = hashlib.sha256(b"OpenSpeleo scheduler machine\0" + firmware).hexdigest()
    current = hashlib.sha256(
        b"OpenSpeleo Windows installation\0" + installation.bytes + firmware
    ).hexdigest()
    return f"win:{current}:{legacy}"


def machine_id():
    if sys.platform == "darwin":
        data = subprocess.check_output(
            ["/usr/sbin/ioreg", "-a", "-d", "2", "-c", "IOPlatformExpertDevice", "-r"]
        )
        value = plistlib.loads(data)[0]["IOPlatformUUID"]
    elif sys.platform == "win32":
        value = subprocess.check_output(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_ComputerSystemProduct).UUID",
            ],
            text=True,
        ).strip()
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            guid, _ = winreg.QueryValueEx(key, "MachineGuid")
        return windows_identity(value, guid)
    else:
        raise RuntimeError("Unsupported worker platform")
    identifier = uuid.UUID(value)
    if identifier.int in (0, 2**128 - 1):
        raise ValueError("Missing hardware UUID")
    return hashlib.sha256(
        b"OpenSpeleo scheduler machine\0" + identifier.bytes
    ).hexdigest()
