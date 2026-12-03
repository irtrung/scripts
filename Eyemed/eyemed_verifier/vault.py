"""macOS Keychain credential vault for EyeMed portal login (§0 & §1.2 — zero plaintext secrets)."""

from __future__ import annotations

import getpass
import re
import shutil
import subprocess
import sys

KEYCHAIN_SERVICE = "eyemed-verifier-portal"
_ACCT_RE = re.compile(r'"acct"<blob>="([^"]+)"')


def _security_bin() -> str | None:
    if sys.platform != "darwin":
        return None
    return shutil.which("security") or "/usr/bin/security"


def save_keychain_credentials(
    username: str,
    password: str,
    service: str = KEYCHAIN_SERVICE,
) -> None:
    """Store operator EyeMed username and password in macOS Keychain."""
    user = username.strip()
    if not user or not password:
        raise ValueError("Both username and password are required.")
    sec = _security_bin()
    if not sec:
        raise RuntimeError("macOS Keychain (`security` CLI) is unavailable on this platform.")

    # Remove any prior account entry for this service so changing username never leaves stale duplicates
    clear_keychain_credentials(service=service)

    proc = subprocess.run(
        [sec, "add-generic-password", "-U", "-s", service, "-a", user, "-w", password],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "unknown security error").strip()
        raise RuntimeError(f"Failed to save credentials to macOS Keychain: {err}")


def load_keychain_credentials(
    service: str = KEYCHAIN_SERVICE,
) -> tuple[str, str] | None:
    """Load `(username, password)` from macOS Keychain, or return None if not saved."""
    sec = _security_bin()
    if not sec:
        return None

    meta_proc = subprocess.run(
        [sec, "find-generic-password", "-s", service],
        capture_output=True,
        text=True,
        check=False,
    )
    if meta_proc.returncode != 0:
        return None

    m = _ACCT_RE.search(meta_proc.stdout or "")
    if not m:
        return None
    username = m.group(1)

    pw_proc = subprocess.run(
        [sec, "find-generic-password", "-s", service, "-a", username, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if pw_proc.returncode != 0:
        return None

    password = pw_proc.stdout.rstrip("\r\n")
    if not password:
        return None
    return username, password


def clear_keychain_credentials(service: str = KEYCHAIN_SERVICE) -> bool:
    """Delete saved EyeMed credentials from macOS Keychain. Returns True if an item was removed."""
    sec = _security_bin()
    if not sec:
        return False
    removed = False
    while True:
        proc = subprocess.run(
            [sec, "delete-generic-password", "-s", service],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            break
        removed = True
    return removed


def prompt_and_save_credentials(service: str = KEYCHAIN_SERVICE) -> None:
    """Interactively prompt for username + hidden password and save to macOS Keychain."""
    print("\n=== Save EyeMed Portal Login to macOS Keychain ===")
    print(f"Keychain service: {service}")
    username = input("EyeMed username: ").strip()
    password = getpass.getpass("EyeMed password (input hidden): ")
    save_keychain_credentials(username, password, service=service)
    print(f"Saved EyeMed login for account '{username}' in macOS Keychain.")
