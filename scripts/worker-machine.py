"""Identify a physical worker consistently across names and account installations."""

import hashlib
import plistlib
import subprocess
import sys
import uuid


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
    else:
        raise RuntimeError("Unsupported worker platform")
    identifier = uuid.UUID(value)
    if identifier.int in (0, 2**128 - 1):
        raise ValueError("Missing hardware UUID")
    return hashlib.sha256(
        b"OpenSpeleo scheduler machine\0" + identifier.bytes
    ).hexdigest()
