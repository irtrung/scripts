"""OS credential vault for EyeMed portal login (§0 & §1.2 — zero plaintext secrets).

Supports macOS Keychain (`security` CLI) on macOS and Windows Credential Manager
(`advapi32.dll`) on Windows.
"""

from __future__ import annotations

import ctypes
import getpass
import re
import shutil
import subprocess
import sys

KEYCHAIN_SERVICE = "eyemed-verifier-portal"
_ACCT_RE = re.compile(r'"acct"<blob>="([^"]+)"')
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


def _security_bin() -> str | None:
    if sys.platform != "darwin":
        return None
    return shutil.which("security") or "/usr/bin/security"


def _win_advapi32():
    """Return configured advapi32 WinDLL bindings for Windows Credential Manager."""
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi32.CredDeleteW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    return advapi32, CREDENTIALW


def _win_save_credentials(username: str, password: str, service: str) -> None:
    advapi32, CREDENTIALW = _win_advapi32()
    blob_bytes = password.encode("utf-16-le")
    blob_buf = (ctypes.c_ubyte * len(blob_bytes)).from_buffer_copy(blob_bytes)
    cred = CREDENTIALW(
        Flags=0,
        Type=_CRED_TYPE_GENERIC,
        TargetName=service,
        Comment=None,
        CredentialBlobSize=len(blob_bytes),
        CredentialBlob=blob_buf,
        Persist=_CRED_PERSIST_LOCAL_MACHINE,
        AttributeCount=0,
        Attributes=None,
        TargetAlias=None,
        UserName=username,
    )
    if not advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise RuntimeError(f"Failed to save credentials to Windows Credential Manager (winerr={err}).")


def _win_load_credentials(service: str) -> tuple[str, str] | None:
    advapi32, CREDENTIALW = _win_advapi32()
    cred_ptr = ctypes.POINTER(CREDENTIALW)()
    if not advapi32.CredReadW(service, _CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)):
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return None
        raise RuntimeError(f"Failed to read Windows Credential Manager entry (winerr={err}).")
    try:
        cred = cred_ptr.contents
        username = (cred.UserName or "").strip()
        if not username or not cred.CredentialBlob or cred.CredentialBlobSize <= 0:
            return None
        raw_bytes = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        password = raw_bytes.decode("utf-16-le")
        if not password:
            return None
        return username, password
    finally:
        advapi32.CredFree(cred_ptr)


def _win_clear_credentials(service: str) -> bool:
    advapi32, _ = _win_advapi32()
    if advapi32.CredDeleteW(service, _CRED_TYPE_GENERIC, 0):
        return True
    err = ctypes.get_last_error()
    if err == _ERROR_NOT_FOUND:
        return False
    raise RuntimeError(f"Failed to delete Windows Credential Manager entry (winerr={err}).")


def save_keychain_credentials(
    username: str,
    password: str,
    service: str = KEYCHAIN_SERVICE,
) -> None:
    """Store operator EyeMed username and password in the OS credential vault."""
    user = username.strip()
    if not user or not password:
        raise ValueError("Both username and password are required.")
    if sys.platform == "win32":
        _win_save_credentials(user, password, service)
        return
    sec = _security_bin()
    if not sec:
        raise RuntimeError(
            "OS credential vault is unavailable on this platform "
            "(supports macOS Keychain and Windows Credential Manager)."
        )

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
    """Load `(username, password)` from the OS credential vault, or return None if not saved."""
    if sys.platform == "win32":
        return _win_load_credentials(service)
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
    """Delete saved EyeMed credentials from the OS credential vault. Returns True if removed."""
    if sys.platform == "win32":
        return _win_clear_credentials(service)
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
    """Interactively prompt for username + hidden password and save to the OS credential vault."""
    vault_name = "Windows Credential Manager" if sys.platform == "win32" else "macOS Keychain"
    print(f"\n=== Save EyeMed Portal Login to {vault_name} ===")
    print(f"Vault service: {service}")
    username = input("EyeMed username: ").strip()
    password = getpass.getpass("EyeMed password (input hidden): ")
    save_keychain_credentials(username, password, service=service)
    print(f"Saved EyeMed login for account '{username}' in {vault_name}.")
