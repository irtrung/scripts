"""macOS Keychain credential vault for VCP & Eyefinity verification logins (§1.2, §2.6).

Security guarantees:
- Credentials are stored in the user's encrypted macOS Keychain via `/usr/bin/security`.
- Secret values are passed to `/usr/bin/security -i` over stdin as hex (`-X <hex>`),
  never via command-line arguments (`ps`), environment variables, code, or logs.
- Credential dataclass `__repr__` methods redact all fields.
"""

from __future__ import annotations

import ctypes
import getpass
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Protocol


_SAFE_KEYCHAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9._@+-]+$")
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


class VaultError(RuntimeError):
    """Raised when macOS Keychain storage/retrieval fails (without secret leakage)."""


@dataclass(frozen=True)
class VcpCredentials:
    """Operator VCP sign-in credentials stored locally in macOS Keychain."""

    lux_id: str
    password: str
    store_id: str = ""

    def __repr__(self) -> str:
        return "VcpCredentials(lux_id='***', store_id='***', password='***')"


@dataclass(frozen=True)
class EyefinityCredentials:
    """Operator Eyefinity fallback sign-in credentials stored locally in macOS Keychain."""

    username: str
    password: str

    def __repr__(self) -> str:
        return "EyefinityCredentials(username='***', password='***')"


class CredentialVault(Protocol):
    """Protocol for saving, loading, and clearing local operator credentials."""

    def load_vcp(self) -> VcpCredentials | None: ...

    def save_vcp(self, creds: VcpCredentials) -> None: ...

    def clear_vcp(self) -> bool: ...

    def load_eyefinity(self) -> EyefinityCredentials | None: ...

    def save_eyefinity(self, creds: EyefinityCredentials) -> None: ...

    def clear_eyefinity(self) -> bool: ...


class MacOSKeychainVault:
    """CredentialVault backed by `/usr/bin/security` and macOS login Keychain."""

    VCP_SERVICE = "assignment_verifier.vcp"
    EYEFINITY_SERVICE = "assignment_verifier.eyefinity"
    DEFAULT_ACCOUNT = "default"
    SECURITY_BIN = "/usr/bin/security"

    def __init__(
        self,
        *,
        account: str = DEFAULT_ACCOUNT,
        vcp_service: str = VCP_SERVICE,
        eyefinity_service: str = EYEFINITY_SERVICE,
        security_bin: str = SECURITY_BIN,
    ) -> None:
        self.account = _validate_label(account, "account")
        self.vcp_service = _validate_label(vcp_service, "vcp_service")
        self.eyefinity_service = _validate_label(eyefinity_service, "eyefinity_service")
        self.security_bin = security_bin

    def load_vcp(self) -> VcpCredentials | None:
        data = self._load_json(self.vcp_service)
        if not data:
            return None
        lux_id = str(data.get("lux_id", "")).strip()
        password = str(data.get("password", ""))
        store_id = str(data.get("store_id", "")).strip()
        if not lux_id or not password:
            return None
        return VcpCredentials(lux_id=lux_id, password=password, store_id=store_id)

    def save_vcp(self, creds: VcpCredentials) -> None:
        lux_id = creds.lux_id.strip()
        store_id = creds.store_id.strip()
        if not lux_id or not creds.password:
            raise VaultError("VCP lux_id and password must be non-empty.")
        self._save_json(
            self.vcp_service,
            {"lux_id": lux_id, "password": creds.password, "store_id": store_id},
        )

    def clear_vcp(self) -> bool:
        return self._delete_item(self.vcp_service)

    def load_eyefinity(self) -> EyefinityCredentials | None:
        data = self._load_json(self.eyefinity_service)
        if not data:
            return None
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if not username or not password:
            return None
        return EyefinityCredentials(username=username, password=password)

    def save_eyefinity(self, creds: EyefinityCredentials) -> None:
        username = creds.username.strip()
        if not username or not creds.password:
            raise VaultError("Eyefinity username and password must be non-empty.")
        self._save_json(
            self.eyefinity_service,
            {"username": username, "password": creds.password},
        )

    def clear_eyefinity(self) -> bool:
        return self._delete_item(self.eyefinity_service)

    def _ensure_darwin(self) -> None:
        if sys.platform != "darwin":
            raise VaultError("MacOSKeychainVault is only supported on macOS (darwin).")

    def _save_json(self, service: str, payload: dict[str, str]) -> None:
        self._ensure_darwin()
        # Compact ASCII JSON encoded as hex avoids shell/interactive tokenization and argv visibility.
        raw_bytes = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        hex_secret = raw_bytes.hex()
        interactive_cmd = f"add-generic-password -U -a {self.account} -s {service} -X {hex_secret}\n"
        try:
            proc = subprocess.run(
                [self.security_bin, "-i"],
                input=interactive_cmd,
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise VaultError(f"Failed to invoke {self.security_bin}: {exc}") from exc

        combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if proc.returncode != 0 or "security:" in combined_err.lower() or "error" in combined_err.lower():
            raise VaultError(f"Failed to store Keychain item for service '{service}' (exit={proc.returncode}).")

    def _load_json(self, service: str) -> dict[str, Any] | None:
        self._ensure_darwin()
        try:
            proc = subprocess.run(
                [
                    self.security_bin,
                    "find-generic-password",
                    "-a",
                    self.account,
                    "-s",
                    service,
                    "-w",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise VaultError(f"Failed to invoke {self.security_bin}: {exc}") from exc

        if proc.returncode != 0:
            err_lower = (proc.stderr or "").lower()
            if proc.returncode == 44 or "could not be found" in err_lower:
                return None
            raise VaultError(f"Failed to read Keychain item for service '{service}' (exit={proc.returncode}).")

        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        parsed = _decode_payload(raw)
        if parsed is None:
            raise VaultError(f"Stored Keychain item for service '{service}' has invalid format.")
        return parsed

    def _delete_item(self, service: str) -> bool:
        self._ensure_darwin()
        try:
            proc = subprocess.run(
                [
                    self.security_bin,
                    "delete-generic-password",
                    "-a",
                    self.account,
                    "-s",
                    service,
                ],
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise VaultError(f"Failed to invoke {self.security_bin}: {exc}") from exc

        if proc.returncode == 0:
            return True
        err_lower = (proc.stderr or "").lower()
        if proc.returncode == 44 or "could not be found" in err_lower:
            return False
        raise VaultError(f"Failed to delete Keychain item for service '{service}' (exit={proc.returncode}).")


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


class WindowsCredentialVault:
    """CredentialVault backed by Windows Credential Manager (`advapi32.dll`)."""

    VCP_SERVICE = MacOSKeychainVault.VCP_SERVICE
    EYEFINITY_SERVICE = MacOSKeychainVault.EYEFINITY_SERVICE
    DEFAULT_ACCOUNT = MacOSKeychainVault.DEFAULT_ACCOUNT

    def __init__(
        self,
        *,
        account: str = DEFAULT_ACCOUNT,
        vcp_service: str = VCP_SERVICE,
        eyefinity_service: str = EYEFINITY_SERVICE,
    ) -> None:
        self.account = _validate_label(account, "account")
        self.vcp_service = _validate_label(vcp_service, "vcp_service")
        self.eyefinity_service = _validate_label(eyefinity_service, "eyefinity_service")

    def load_vcp(self) -> VcpCredentials | None:
        data = self._load_json(self.vcp_service)
        if not data:
            return None
        lux_id = str(data.get("lux_id", "")).strip()
        password = str(data.get("password", ""))
        store_id = str(data.get("store_id", "")).strip()
        if not lux_id or not password:
            return None
        return VcpCredentials(lux_id=lux_id, password=password, store_id=store_id)

    def save_vcp(self, creds: VcpCredentials) -> None:
        lux_id = creds.lux_id.strip()
        store_id = creds.store_id.strip()
        if not lux_id or not creds.password:
            raise VaultError("VCP lux_id and password must be non-empty.")
        self._save_json(
            self.vcp_service,
            {"lux_id": lux_id, "password": creds.password, "store_id": store_id},
        )

    def clear_vcp(self) -> bool:
        return self._delete_item(self.vcp_service)

    def load_eyefinity(self) -> EyefinityCredentials | None:
        data = self._load_json(self.eyefinity_service)
        if not data:
            return None
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        if not username or not password:
            return None
        return EyefinityCredentials(username=username, password=password)

    def save_eyefinity(self, creds: EyefinityCredentials) -> None:
        username = creds.username.strip()
        if not username or not creds.password:
            raise VaultError("Eyefinity username and password must be non-empty.")
        self._save_json(
            self.eyefinity_service,
            {"username": username, "password": creds.password},
        )

    def clear_eyefinity(self) -> bool:
        return self._delete_item(self.eyefinity_service)

    def _ensure_win32(self) -> None:
        if sys.platform != "win32":
            raise VaultError("WindowsCredentialVault is only supported on Windows (win32).")

    def _target_name(self, service: str) -> str:
        return f"{service}:{self.account}" if self.account != self.DEFAULT_ACCOUNT else service

    def _save_json(self, service: str, payload: dict[str, str]) -> None:
        self._ensure_win32()
        advapi32, CREDENTIALW = _win_advapi32()
        raw_bytes = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        blob_buf = (ctypes.c_ubyte * len(raw_bytes)).from_buffer_copy(raw_bytes)
        cred = CREDENTIALW(
            Flags=0,
            Type=_CRED_TYPE_GENERIC,
            TargetName=self._target_name(service),
            Comment=None,
            CredentialBlobSize=len(raw_bytes),
            CredentialBlob=blob_buf,
            Persist=_CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=self.account,
        )
        if not advapi32.CredWriteW(ctypes.byref(cred), 0):
            err = ctypes.get_last_error()
            raise VaultError(
                f"Failed to store Windows Credential Manager item for service '{service}' (winerr={err})."
            )

    def _load_json(self, service: str) -> dict[str, Any] | None:
        self._ensure_win32()
        advapi32, CREDENTIALW = _win_advapi32()
        cred_ptr = ctypes.POINTER(CREDENTIALW)()
        if not advapi32.CredReadW(
            self._target_name(service), _CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)
        ):
            err = ctypes.get_last_error()
            if err == _ERROR_NOT_FOUND:
                return None
            raise VaultError(
                f"Failed to read Windows Credential Manager item for service '{service}' (winerr={err})."
            )
        try:
            cred = cred_ptr.contents
            if not cred.CredentialBlob or cred.CredentialBlobSize <= 0:
                return None
            raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VaultError(
                f"Stored Windows Credential Manager item for service '{service}' has invalid encoding."
            ) from exc
        finally:
            advapi32.CredFree(cred_ptr)

        parsed = _decode_payload(raw)
        if parsed is None:
            raise VaultError(
                f"Stored Windows Credential Manager item for service '{service}' has invalid format."
            )
        return parsed

    def _delete_item(self, service: str) -> bool:
        self._ensure_win32()
        advapi32, _ = _win_advapi32()
        if advapi32.CredDeleteW(self._target_name(service), _CRED_TYPE_GENERIC, 0):
            return True
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return False
        raise VaultError(
            f"Failed to delete Windows Credential Manager item for service '{service}' (winerr={err})."
        )


def default_credential_vault() -> CredentialVault:
    """Return the platform-native CredentialVault (Windows Credential Manager or macOS Keychain)."""
    if sys.platform == "win32":
        return WindowsCredentialVault()
    return MacOSKeychainVault()


def _validate_label(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _SAFE_KEYCHAIN_LABEL_RE.match(cleaned):
        raise ValueError(f"Invalid Keychain {field_name}; allowed characters: A-Za-z0-9._@+-")
    return cleaned


def _decode_payload(raw: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback in case `security -w` returned hex-encoded bytes.
    if len(raw) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", raw):
        try:
            decoded = bytes.fromhex(raw).decode("utf-8")
            obj = json.loads(decoded)
            if isinstance(obj, dict):
                return obj
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
    return None


def prompt_and_save_credentials(
    vault: CredentialVault,
    *,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
) -> dict[str, bool]:
    """Interactively prompt in the local terminal and store credentials in the OS vault."""
    vault_name = (
        "Windows Credential Manager"
        if isinstance(vault, WindowsCredentialVault)
        else "macOS Keychain"
    )
    print_fn(f"Saving portal logins to your {vault_name} (leave a username blank to skip that portal).")
    vcp_saved = False
    eyefinity_saved = False

    lux_id = input_fn("VCP 6-digit Lux ID (Enter to skip VCP): ").strip()
    if lux_id:
        vcp_password = getpass_fn("VCP password (hidden): ")
        if not vcp_password:
            print_fn("Skipped VCP: password was empty.")
        else:
            store_id = input_fn("VCP 4-digit Store ID (e.g. 9669, Enter if optional): ").strip()
            vault.save_vcp(VcpCredentials(lux_id=lux_id, password=vcp_password, store_id=store_id))
            vcp_saved = True
            print_fn(f"Saved VCP credentials to {vault_name}.")

    ef_username = input_fn("Eyefinity username (Enter to skip Eyefinity): ").strip()
    if ef_username:
        ef_password = getpass_fn("Eyefinity password (hidden): ")
        if not ef_password:
            print_fn("Skipped Eyefinity: password was empty.")
        else:
            vault.save_eyefinity(EyefinityCredentials(username=ef_username, password=ef_password))
            eyefinity_saved = True
            print_fn(f"Saved Eyefinity credentials to {vault_name}.")

    return {"vcp_saved": vcp_saved, "eyefinity_saved": eyefinity_saved}
