"""Shared OS credential store for all Scripts projects (zero plaintext secrets on disk or in git).

Backends:
- Windows (office PC): Windows Credential Manager via stdlib ctypes/advapi32 (DPAPI-encrypted, per-user).
- macOS (dev Mac): login Keychain via `/usr/bin/security` (secrets sent over stdin as hex, never argv).

Each site is stored as one JSON blob under a stable service name (see SITES). Values are never
printed, logged, or included in exception messages.

Usage from a project (project dirs are siblings of this package):

    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[N]))  # Scripts/
    from shared_creds import load_site, SITE_TAB
    creds = load_site(SITE_TAB)  # dict or None; never raises for "not saved"
"""

from __future__ import annotations

import getpass
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

__all__ = [
    "CredentialError",
    "SiteSpec",
    "SITES",
    "SITE_TAB",
    "SITE_REVOLUTION",
    "SITE_LUNA",
    "SITE_EYEMED",
    "SITE_VCP",
    "SITE_EYEFINITY",
    "CredentialStore",
    "MacKeychainStore",
    "WindowsCredentialStore",
    "default_store",
    "load_site",
    "save_site",
    "clear_site",
    "prompt_and_save_site",
]


class CredentialError(RuntimeError):
    """Credential store failure. Messages never contain secret values."""


@dataclass(frozen=True)
class SiteSpec:
    service: str
    label: str
    # (key, prompt, is_secret, required)
    fields: tuple[tuple[str, str, bool, bool], ...] = field(default_factory=tuple)


SITE_TAB = "scripts.tab"
SITE_REVOLUTION = "scripts.revolution"
SITE_LUNA = "scripts.luna"
# EyeMed / VCP / Eyefinity keep the service names their projects already use, so existing saves still work.
SITE_EYEMED = "eyemed-verifier-portal"
SITE_VCP = "assignment_verifier.vcp"
SITE_EYEFINITY = "assignment_verifier.eyefinity"

SITES: dict[str, SiteSpec] = {
    SITE_TAB: SiteSpec(
        SITE_TAB,
        "Total Recall (TAB)",
        (("username", "TAB username", False, True), ("password", "TAB password", True, True)),
    ),
    SITE_REVOLUTION: SiteSpec(
        SITE_REVOLUTION,
        "RevolutionEHR",
        (
            ("username", "RevolutionEHR username", False, True),
            ("password", "RevolutionEHR password", True, True),
        ),
    ),
    SITE_LUNA: SiteSpec(
        SITE_LUNA,
        "Luna Partner Order Portal (CL trials)",
        (("username", "Luna username / email", False, True), ("password", "Luna password", True, True)),
    ),
    SITE_VCP: SiteSpec(
        SITE_VCP,
        "Luxottica VCP",
        (
            ("lux_id", "VCP 6-digit Lux ID", False, True),
            ("password", "VCP password", True, True),
            ("store_id", "VCP 4-digit Store ID (e.g. 9669)", False, False),
        ),
    ),
    SITE_EYEFINITY: SiteSpec(
        SITE_EYEFINITY,
        "Eyefinity",
        (("username", "Eyefinity username", False, True), ("password", "Eyefinity password", True, True)),
    ),
}

_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._@+:-]+$")
_DEFAULT_ACCOUNT = "default"


def _validate_label(value: str) -> str:
    v = value.strip()
    if not v or not _SAFE_LABEL_RE.match(v):
        raise ValueError("Invalid credential service/account label.")
    return v


def _decode(raw: str) -> dict[str, Any] | None:
    raw = raw.strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    if raw and len(raw) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", raw):
        try:
            obj = json.loads(bytes.fromhex(raw).decode("utf-8"))
            return obj if isinstance(obj, dict) else None
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
    return None


class CredentialStore(Protocol):
    def read(self, service: str) -> str | None: ...

    def write(self, service: str, secret: str) -> None: ...

    def delete(self, service: str) -> bool: ...


class MacKeychainStore:
    SECURITY_BIN = "/usr/bin/security"

    def __init__(self, account: str = _DEFAULT_ACCOUNT, run: Callable[..., Any] = subprocess.run) -> None:
        self.account = _validate_label(account)
        self._run = run

    def write(self, service: str, secret: str) -> None:
        service = _validate_label(service)
        cmd = f"add-generic-password -U -a {self.account} -s {service} -X {secret.encode('utf-8').hex()}\n"
        try:
            proc = self._run([self.SECURITY_BIN, "-i"], input=cmd, text=True, capture_output=True, check=False)
        except OSError as exc:
            raise CredentialError(f"Could not run {self.SECURITY_BIN}: {exc}") from exc
        out = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        if proc.returncode != 0 or "security:" in out or "error" in out:
            raise CredentialError(f"Failed to store Keychain item '{service}' (exit={proc.returncode}).")

    def read(self, service: str) -> str | None:
        service = _validate_label(service)
        try:
            proc = self._run(
                [self.SECURITY_BIN, "find-generic-password", "-a", self.account, "-s", service, "-w"],
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise CredentialError(f"Could not run {self.SECURITY_BIN}: {exc}") from exc
        if proc.returncode != 0:
            if proc.returncode == 44 or "could not be found" in (proc.stderr or "").lower():
                return None
            raise CredentialError(f"Failed to read Keychain item '{service}' (exit={proc.returncode}).")
        return (proc.stdout or "").strip() or None

    def delete(self, service: str) -> bool:
        service = _validate_label(service)
        try:
            proc = self._run(
                [self.SECURITY_BIN, "delete-generic-password", "-a", self.account, "-s", service],
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise CredentialError(f"Could not run {self.SECURITY_BIN}: {exc}") from exc
        if proc.returncode == 0:
            return True
        if proc.returncode == 44 or "could not be found" in (proc.stderr or "").lower():
            return False
        raise CredentialError(f"Failed to delete Keychain item '{service}' (exit={proc.returncode}).")


_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


def _win_api():  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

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

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    adv.CredWriteW.restype = wintypes.BOOL
    adv.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
    ]
    adv.CredReadW.restype = wintypes.BOOL
    adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    adv.CredDeleteW.restype = wintypes.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]
    adv.CredFree.restype = None
    return ctypes, adv, CREDENTIALW


class WindowsCredentialStore:  # pragma: no cover - Windows only
    def __init__(self, account: str = _DEFAULT_ACCOUNT) -> None:
        self.account = _validate_label(account)

    def _target(self, service: str) -> str:
        service = _validate_label(service)
        return service if self.account == _DEFAULT_ACCOUNT else f"{service}:{self.account}"

    def write(self, service: str, secret: str) -> None:
        ctypes, adv, CREDENTIALW = _win_api()
        blob = secret.encode("utf-8")
        buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        cred = CREDENTIALW(
            Flags=0,
            Type=_CRED_TYPE_GENERIC,
            TargetName=self._target(service),
            Comment=None,
            CredentialBlobSize=len(blob),
            CredentialBlob=buf,
            Persist=_CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=self.account,
        )
        if not adv.CredWriteW(ctypes.byref(cred), 0):
            raise CredentialError(f"Failed to store credential '{service}' (winerr={ctypes.get_last_error()}).")

    def read(self, service: str) -> str | None:
        ctypes, adv, CREDENTIALW = _win_api()
        ptr = ctypes.POINTER(CREDENTIALW)()
        if not adv.CredReadW(self._target(service), _CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
            err = ctypes.get_last_error()
            if err == _ERROR_NOT_FOUND:
                return None
            raise CredentialError(f"Failed to read credential '{service}' (winerr={err}).")
        try:
            c = ptr.contents
            if not c.CredentialBlob or c.CredentialBlobSize <= 0:
                return None
            raw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        finally:
            adv.CredFree(ptr)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            # Legacy entries written as UTF-16-LE (e.g. older EyeMed vault password blobs)
            return raw.decode("utf-16-le", errors="strict")

    def delete(self, service: str) -> bool:
        ctypes, adv, _ = _win_api()
        if adv.CredDeleteW(self._target(service), _CRED_TYPE_GENERIC, 0):
            return True
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return False
        raise CredentialError(f"Failed to delete credential '{service}' (winerr={err}).")


def default_store(platform: str | None = None) -> CredentialStore:
    plat = platform or sys.platform
    if plat == "win32":
        return WindowsCredentialStore()
    if plat == "darwin":
        return MacKeychainStore()
    raise CredentialError(f"No supported OS credential store on platform '{plat}'.")


def load_site(service: str, store: CredentialStore | None = None) -> dict[str, str] | None:
    """Return saved fields for a site, or None if not saved / store unavailable / unreadable.

    Never raises: callers fall back to manual sign-in when this returns None.
    """
    try:
        st = store or default_store()
        raw = st.read(service)
    except (CredentialError, ValueError, OSError):
        return None
    if not raw:
        return None
    data = _decode(raw)
    if not data:
        return None
    spec = SITES.get(service)
    out = {str(k): str(v) for k, v in data.items() if v is not None}
    if spec:
        for key, _prompt, _secret, required in spec.fields:
            if required and not out.get(key, "").strip():
                return None
    return out


def save_site(service: str, values: dict[str, str], store: CredentialStore | None = None) -> None:
    (store or default_store()).write(service, json.dumps(values, ensure_ascii=True, separators=(",", ":")))


def clear_site(service: str, store: CredentialStore | None = None) -> bool:
    return (store or default_store()).delete(service)


def prompt_and_save_site(
    service: str,
    *,
    store: CredentialStore | None = None,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
) -> bool:
    """Prompt locally in the terminal (secrets hidden) and save. Returns False if skipped."""
    spec = SITES[service]
    print_fn(f"\n{spec.label} (press Enter at the first prompt to skip)")
    values: dict[str, str] = {}
    for idx, (key, prompt, secret, required) in enumerate(spec.fields):
        val = (getpass_fn if secret else input_fn)(f"  {prompt}{' (hidden)' if secret else ''}: ")
        val = val if secret else val.strip()
        if not val:
            if idx == 0:
                print_fn(f"  Skipped {spec.label}.")
                return False
            if required:
                print_fn(f"  Skipped {spec.label}: required value was empty.")
                return False
        values[key] = val
    save_site(service, values, store)
    print_fn(f"  Saved {spec.label}.")
    return True


def _first_visible(scope: Any, selector: str) -> Any | None:
    loc = scope.locator(selector)
    for i in range(loc.count()):
        cand = loc.nth(i)
        try:
            if cand.is_visible():
                return cand
        except Exception:
            continue
    return None


def autofill_login(page: Any, service: str, store: CredentialStore | None = None) -> bool:
    """Best-effort: fill + submit a visible login form using vault creds. Never raises, never logs secrets.

    Returns True if a form was submitted. Callers must still verify sign-in and fall back to manual.
    """
    try:
        creds = load_site(service, store)
        if not creds:
            return False
        password = creds.get("password", "")
        user = creds.get("username") or creds.get("lux_id") or ""
        if not password or not user:
            return False
        pw = _first_visible(page, "input[type='password']")
        if pw is None:
            return False
        form = pw.locator("xpath=ancestor::form")
        scope = form.first if form.count() > 0 else page
        ui = _first_visible(
            scope,
            "input[name*='user' i], input[id*='user' i], input[name*='email' i], input[id*='email' i], "
            "input[type='email'], input[type='text']",
        )
        if ui is None:
            return False
        btn = None
        for sel in (
            "button#next",
            "button:text-is('Sign In')",
            "button:text-is('Log In')",
            "button:text-is('Login')",
            "input[type='submit']",
            "button[type='submit']",
        ):
            btn = _first_visible(scope, sel)
            if btn is not None:
                break
        ui.fill(user)
        pw.fill(password)
        if btn is not None:
            btn.click()
        else:
            pw.press("Enter")
        try:
            pw.wait_for(state="hidden", timeout=35000)  # TAB's first Sign In can take ~30s
        except Exception:
            pass
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        return True
    except Exception:
        return False
