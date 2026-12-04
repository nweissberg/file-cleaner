"""Connect File Cleaner's embedded Chromium browser to a logged-in Google Chrome user.

Provides two local, user-authorized ways to import sessions into QtWebEngine:
1. Direct Chrome Profile Cookie Sync (macOS Keychain prompt + CommonCrypto AES-128-CBC).
   Supports Chrome 130+ (32-byte host SHA-256 cookie prefix) and multiple profiles.
2. Live Chrome DevTools Protocol (CDP) connection over localhost (127.0.0.1:<port>)
   with copyable / runnable CLI helpers.

Zero third-party dependencies — uses macOS CommonCrypto, stdlib sqlite3/socket/hashlib,
and PySide6 QtNetwork / QtWebEngineCore.
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from PySide6.QtCore import QDateTime, QThread, QTimeZone, QTimer, Qt, QUrl, Signal
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


from ui_widgets import ScrollingTabBar


_WEBKIT_EPOCH_OFFSET = 11644473600  # seconds between 1601-01-01 and 1970-01-01
_MAX_UNIX_TIMESTAMP = 253402300799  # 9999-12-31T23:59:59Z

_COMMON_SECOND_LEVEL_TLDS = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk",
    "com.br", "org.br", "net.br", "gov.br",
    "com.au", "net.au", "org.au", "edu.au",
    "co.jp", "ne.jp", "or.jp", "ac.jp",
    "co.nz", "co.kr", "com.mx", "com.ar",
    "com.cn", "com.hk", "com.tw", "com.sg",
    "co.in", "co.za", "com.tr", "com.ua",
})

# (Display name, relative path under ~/Library/Application Support, Keychain service, Keychain account, macOS .app name)
_CHROMIUM_BROWSERS: tuple[tuple[str, str, str, str, str], ...] = (
    ("Google Chrome", "Google/Chrome", "Chrome Safe Storage", "Chrome", "Google Chrome"),
    ("Google Chrome Beta", "Google/Chrome Beta", "Chrome Safe Storage", "Chrome", "Google Chrome Beta"),
    ("Google Chrome Canary", "Google/Chrome Canary", "Chrome Safe Storage", "Chrome", "Google Chrome Canary"),
    ("Brave Browser", "BraveSoftware/Brave-Browser", "Brave Safe Storage", "Brave", "Brave Browser"),
    ("Arc", "Arc/User Data", "Arc Safe Storage", "Arc", "Arc"),
    ("Microsoft Edge", "Microsoft Edge", "Microsoft Edge Safe Storage", "Microsoft Edge", "Microsoft Edge"),
    ("Chromium", "Chromium", "Chromium Safe Storage", "Chromium", "Chromium"),
)


class ChromeSyncError(RuntimeError):
    """User-facing error raised during Chrome profile discovery or cookie sync."""


@dataclass(frozen=True)
class ChromeProfileInfo:
    browser_name: str
    app_name: str
    user_data_dir: Path
    profile_dir_name: str
    profile_path: Path
    cookies_path: Path
    display_name: str
    email: str
    is_last_used: bool
    keychain_service: str
    keychain_account: str

    @property
    def label(self) -> str:
        parts = [self.display_name]
        if self.email and self.email.lower() != self.display_name.lower():
            parts.append(self.email)
        text = " — ".join(parts)
        if self.browser_name != "Google Chrome":
            text = f"{text} ({self.browser_name})"
        elif self.is_last_used:
            text = f"{text} (Active)"
        return text

    @property
    def short_badge(self) -> str:
        if self.display_name and self.display_name.lower() not in ("default", "person 1", "your chrome"):
            return self.display_name[:16]
        if self.email:
            return self.email.split("@", 1)[0][:16]
        return self.display_name[:16] or "Chrome"

    def to_metadata(self, *, method: str = "keychain") -> dict:
        return {
            "browser_name": self.browser_name,
            "app_name": self.app_name,
            "profile_dir_name": self.profile_dir_name,
            "display_name": self.display_name,
            "email": self.email,
            "method": method,
            "last_sync": int(time.time()),
        }


@dataclass(frozen=True)
class SyncedCookie:
    domain: str
    name: str
    value: str
    path: str = "/"
    expires_unix: int | None = None
    secure: bool = False
    http_only: bool = False
    same_site: int = -1  # -1 default, 0 none, 1 lax, 2 strict


def registrable_domain(host: str) -> str:
    """Return the base domain for matching site cookies (e.g. mail.google.com -> google.com)."""
    clean = (host or "").strip().lower().lstrip(".")
    if not clean or clean == "localhost" or clean.replace(".", "").isdigit():
        return clean
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return clean
    last_two = ".".join(parts[-2:])
    if last_two in _COMMON_SECOND_LEVEL_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def _cookie_matches_domain(cookie_domain: str, target_base: str) -> bool:
    if not target_base:
        return True
    host = (cookie_domain or "").strip().lower().lstrip(".")
    base = target_base.strip().lower().lstrip(".")
    return host == base or host.endswith(f".{base}")


def _platform_chromium_browsers() -> list[tuple[str, Path, str, str, str]]:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        return [(n, base / rel, svc, acc, app) for n, rel, svc, acc, app in _CHROMIUM_BROWSERS]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return [
            ("Google Chrome", local_app / "Google" / "Chrome" / "User Data", "", "", "chrome.exe"),
            ("Google Chrome Beta", local_app / "Google" / "Chrome Beta" / "User Data", "", "", "chrome.exe"),
            ("Brave Browser", local_app / "BraveSoftware" / "Brave-Browser" / "User Data", "", "", "brave.exe"),
            ("Microsoft Edge", local_app / "Microsoft" / "Edge" / "User Data", "", "", "msedge.exe"),
            ("Chromium", local_app / "Chromium" / "User Data", "", "", "chrome.exe"),
        ]
    config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return [
        ("Google Chrome", config / "google-chrome", "Chrome Safe Storage", "chrome", "google-chrome"),
        ("Google Chrome Beta", config / "google-chrome-beta", "Chrome Safe Storage", "chrome", "google-chrome-beta"),
        ("Brave Browser", config / "BraveSoftware" / "Brave-Browser", "Brave Safe Storage", "brave", "brave-browser"),
        ("Microsoft Edge", config / "microsoft-edge", "Microsoft Edge Safe Storage", "edge", "microsoft-edge"),
        ("Chromium", config / "chromium", "Chromium Safe Storage", "chromium", "chromium"),
    ]


def discover_chrome_profiles() -> list[ChromeProfileInfo]:
    """Discover local Chrome / Chromium profiles without triggering Keychain."""
    discovered: list[ChromeProfileInfo] = []

    for browser_name, user_data_dir, kc_service, kc_account, app_name in _platform_chromium_browsers():
        if not user_data_dir.is_dir():
            continue

        info_cache: dict = {}
        last_used = ""
        local_state = user_data_dir / "Local State"
        if local_state.is_file():
            try:
                data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
                profile_section = data.get("profile") if isinstance(data, dict) else {}
                if isinstance(profile_section, dict):
                    cache = profile_section.get("info_cache")
                    if isinstance(cache, dict):
                        info_cache = cache
                    lu = profile_section.get("last_used")
                    if isinstance(lu, str):
                        last_used = lu
            except Exception:
                pass

        candidate_dirs: list[str] = []
        if last_used and (user_data_dir / last_used).is_dir():
            candidate_dirs.append(last_used)
        for name in info_cache.keys():
            if name not in candidate_dirs and (user_data_dir / name).is_dir():
                candidate_dirs.append(name)
        try:
            for child in sorted(user_data_dir.iterdir()):
                if not child.is_dir():
                    continue
                if child.name == "Default" or child.name.startswith("Profile "):
                    if child.name not in candidate_dirs:
                        candidate_dirs.append(child.name)
        except OSError:
            pass

        for dir_name in candidate_dirs:
            profile_path = user_data_dir / dir_name
            cookies_path = profile_path / "Cookies"
            if not cookies_path.is_file():
                alt = profile_path / "Network" / "Cookies"
                if alt.is_file():
                    cookies_path = alt
                else:
                    continue

            meta = info_cache.get(dir_name) if isinstance(info_cache.get(dir_name), dict) else {}
            email = str(meta.get("user_name") or "").strip()
            display_name = str(
                meta.get("name")
                or meta.get("gaia_name")
                or meta.get("shortcut_name")
                or dir_name
            ).strip()
            discovered.append(
                ChromeProfileInfo(
                    browser_name=browser_name,
                    app_name=app_name,
                    user_data_dir=user_data_dir,
                    profile_dir_name=dir_name,
                    profile_path=profile_path,
                    cookies_path=cookies_path,
                    display_name=display_name or dir_name,
                    email=email,
                    is_last_used=(dir_name == last_used),
                    keychain_service=kc_service,
                    keychain_account=kc_account,
                )
            )

    return discovered


def read_chrome_bookmarks(profile: ChromeProfileInfo, limit: int = 24) -> list[dict]:
    """Read top-level bookmarks from Chrome's Bookmarks JSON file."""
    bm_path = profile.profile_path / "Bookmarks"
    if not bm_path.is_file():
        return []
    try:
        data = json.loads(bm_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    roots = data.get("roots") if isinstance(data, dict) else None
    if not isinstance(roots, dict):
        return []

    results: list[dict] = []
    seen: set[str] = set()

    def _walk(node):
        if len(results) >= limit or not isinstance(node, dict):
            return
        ntype = node.get("type")
        if ntype == "url":
            url = str(node.get("url") or "").strip()
            if url.startswith(("http://", "https://")) and url not in seen:
                seen.add(url)
                title = str(node.get("name") or url).strip()
                results.append({"title": title, "url": url})
        elif ntype == "folder" or "children" in node:
            for child in node.get("children") or ():
                _walk(child)
                if len(results) >= limit:
                    return

    for key in ("bookmark_bar", "other", "synced"):
        if key in roots:
            _walk(roots[key])
            if len(results) >= limit:
                break
    return results


# ----------------------------------------------------------------------
# Native macOS Keychain + CommonCrypto AES-128-CBC Decryption
# ----------------------------------------------------------------------

_common_crypto = None


def _get_common_crypto():
    global _common_crypto
    if _common_crypto is None:
        lib = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
        lib.CCCrypt.argtypes = [
            ctypes.c_uint32,  # op
            ctypes.c_uint32,  # alg
            ctypes.c_uint32,  # options
            ctypes.c_void_p,  # key
            ctypes.c_size_t,  # keyLength
            ctypes.c_void_p,  # iv
            ctypes.c_void_p,  # dataIn
            ctypes.c_size_t,  # dataInLength
            ctypes.c_void_p,  # dataOut
            ctypes.c_size_t,  # dataOutAvailable
            ctypes.POINTER(ctypes.c_size_t),  # dataOutMoved
        ]
        lib.CCCrypt.restype = ctypes.c_int32
        _common_crypto = lib
    return _common_crypto


def _aes128_cbc_decrypt(key: bytes, ciphertext: bytes) -> bytes | None:
    if not ciphertext or (len(ciphertext) % 16) != 0:
        return None
    if sys.platform != "darwin":
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives import padding as sym_padding

            decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            unpadder = sym_padding.PKCS7(128).unpadder()
            return unpadder.update(padded) + unpadder.finalize()
        except Exception:
            return None
    cc = _get_common_crypto()
    kCCDecrypt = 1
    kCCAlgorithmAES128 = 0
    kCCOptionPKCS7Padding = 1
    iv = b" " * 16
    out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
    out_moved = ctypes.c_size_t(0)
    status = cc.CCCrypt(
        kCCDecrypt,
        kCCAlgorithmAES128,
        kCCOptionPKCS7Padding,
        key,
        len(key),
        iv,
        ciphertext,
        len(ciphertext),
        out_buf,
        len(out_buf),
        ctypes.byref(out_moved),
    )
    if status != 0:
        return None
    return out_buf.raw[: out_moved.value]


def _read_keychain_secret(service: str, account: str) -> bytes:
    """Ask macOS Keychain for Chrome's Safe Storage password (triggers native approval prompt)."""
    commands = [
        ["/usr/bin/security", "find-generic-password", "-w", "-s", service, "-a", account],
        ["/usr/bin/security", "find-generic-password", "-w", "-s", service],
    ]
    last_err = ""
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=90,
            )
        except subprocess.TimeoutExpired as exc:
            raise ChromeSyncError(
                "Timed out waiting for the macOS Keychain prompt. Try again and click Allow."
            ) from exc
        except OSError as exc:
            raise ChromeSyncError(f"Could not run macOS security tool: {exc}") from exc

        if proc.returncode == 0 and proc.stdout:
            return proc.stdout.rstrip("\r\n").encode("utf-8")
        last_err = (proc.stderr or "").strip()
        # Return code 44 = item not found; try without -a. Any other code (e.g. user cancelled = 128) stops immediately.
        if proc.returncode != 44:
            break

    low = last_err.lower()
    if "user canceled" in low or "denied" in low or "interaction is not allowed" in low:
        raise ChromeSyncError(
            "Keychain access was cancelled or denied. Click Allow when macOS asks for "
            f"'{service}', or use the Live Chrome (CLI) tab instead."
        )
    raise ChromeSyncError(
        f"Could not read '{service}' from macOS Keychain ({last_err or 'not found'}). "
        "Make sure Chrome has been opened at least once, or use the Live Chrome (CLI) tab."
    )


def _win_dpapi_unprotect(blob: bytes) -> bytes:
    """Unprotect a Windows DPAPI blob using CryptUnprotectData."""
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    in_blob = DATA_BLOB(len(blob), ctypes.create_string_buffer(blob, len(blob)))
    out_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise ChromeSyncError(
            "Could not unwrap Chrome's encryption key via Windows DPAPI. "
            "Newer Chrome builds with App-Bound Encryption require using the Live Chrome (CLI) tab."
        )
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _read_windows_chrome_key(user_data_dir: Path) -> bytes:
    local_state = user_data_dir / "Local State"
    if not local_state.is_file():
        raise ChromeSyncError(f"Chrome Local State not found at {local_state}")
    try:
        data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
        enc_b64 = (data.get("os_crypt") or {}).get("encrypted_key", "")
        raw = base64.b64decode(enc_b64)
    except Exception as exc:
        raise ChromeSyncError(f"Could not read Chrome's encrypted_key from Local State: {exc}") from exc
    if not raw.startswith(b"DPAPI"):
        raise ChromeSyncError(
            "Chrome is using an unsupported key format (such as App-Bound Encryption). "
            "Use the Live Chrome (CLI) tab instead."
        )
    return _win_dpapi_unprotect(raw[5:])


def _read_linux_secret(service: str, account: str) -> bytes:
    """Read Chrome's Safe Storage password from Linux Secret Service, falling back to 'peanuts'."""
    if shutil.which("secret-tool"):
        for args in (
            ["secret-tool", "lookup", "application", account],
            ["secret-tool", "lookup", "service", service],
        ):
            try:
                proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip().encode("utf-8")
            except OSError:
                break
    return b"peanuts"


def _decrypt_chrome_cookie_value(
    host_key: str,
    plain_value: str,
    encrypted_value: bytes | memoryview | None,
    aes_key: bytes,
) -> str | None:
    if plain_value:
        return plain_value
    if not encrypted_value:
        return ""
    raw = bytes(encrypted_value)
    if not raw:
        return ""
    if sys.platform == "win32" and raw.startswith((b"v10", b"v11")):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            nonce = raw[3:15]
            ciphertext = raw[15:]
            decrypted = AESGCM(aes_key).decrypt(nonce, ciphertext, None)
        except Exception:
            return None
        if len(decrypted) >= 32:
            host_digest = hashlib.sha256(host_key.encode("utf-8")).digest()
            if decrypted[:32] == host_digest:
                decrypted = decrypted[32:]
        try:
            return decrypted.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if raw.startswith((b"v10", b"v11")):
        decrypted = _aes128_cbc_decrypt(aes_key, raw[3:])
        if decrypted is None:
            return None
        # Chrome 130+ (cookie DB v24+) prepends SHA-256(host_key) (32 bytes) to the plaintext value.
        if len(decrypted) >= 32:
            host_digest = hashlib.sha256(host_key.encode("utf-8")).digest()
            if decrypted[:32] == host_digest:
                decrypted = decrypted[32:]
        try:
            return decrypted.decode("utf-8")
        except UnicodeDecodeError:
            # Some legacy cookies contain non-UTF-8 bytes; keep Latin-1 safe characters if printable
            return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_chrome_cookies_keychain(
    profile: ChromeProfileInfo,
    *,
    domain_filter: str | None = None,
) -> list[SyncedCookie]:
    """Read and decrypt cookies from a local Chrome profile using the OS credential store."""
    if not profile.cookies_path.is_file():
        raise ChromeSyncError(f"Cookies database not found at {profile.cookies_path}")

    if sys.platform == "win32":
        aes_key = _read_windows_chrome_key(profile.user_data_dir)
    elif sys.platform == "darwin":
        secret = _read_keychain_secret(profile.keychain_service, profile.keychain_account)
        aes_key = hashlib.pbkdf2_hmac("sha1", secret, b"saltysalt", 1003, 16)
    else:
        secret = _read_linux_secret(profile.keychain_service, profile.keychain_account)
        aes_key = hashlib.pbkdf2_hmac("sha1", secret, b"saltysalt", 1, 16)

    target_base = registrable_domain(domain_filter) if domain_filter else ""
    now_unix = int(time.time())
    cookies: list[SyncedCookie] = []

    with tempfile.TemporaryDirectory(prefix="fc_chrome_") as tmpdir:
        tmp_dir = Path(tmpdir)
        tmp_db = tmp_dir / "Cookies"
        try:
            shutil.copy2(profile.cookies_path, tmp_db)
            for suffix in ("-wal", "-shm"):
                sidecar = profile.cookies_path.with_name(profile.cookies_path.name + suffix)
                if sidecar.is_file():
                    shutil.copy2(sidecar, tmp_dir / (tmp_db.name + suffix))
        except OSError as exc:
            raise ChromeSyncError(f"Could not read Chrome's Cookies database: {exc}") from exc

        conn = sqlite3.connect(str(tmp_db), timeout=5.0)
        try:
            cur = conn.cursor()
            cols = {row[1] for row in cur.execute("PRAGMA table_info(cookies)").fetchall()}
            has_samesite = "samesite" in cols
            has_expires_col = "has_expires" in cols

            select_cols = [
                "host_key",
                "name",
                "value",
                "encrypted_value",
                "path",
                "expires_utc",
                "is_secure",
                "is_httponly",
                "samesite" if has_samesite else "-1",
                "has_expires" if has_expires_col else "1",
            ]
            rows = cur.execute(f"SELECT {', '.join(select_cols)} FROM cookies").fetchall()
        except sqlite3.Error as exc:
            raise ChromeSyncError(f"Failed to query Chrome Cookies database: {exc}") from exc
        finally:
            conn.close()

    for host_key, name, value, enc_val, path, expires_utc, is_secure, is_httponly, samesite, has_expires in rows:
        if not host_key or not name:
            continue
        if target_base and not _cookie_matches_domain(host_key, target_base):
            continue

        expires_unix: int | None = None
        if has_expires and expires_utc and int(expires_utc) > 0:
            unix_ts = int(int(expires_utc) / 1_000_000 - _WEBKIT_EPOCH_OFFSET)
            if unix_ts <= now_unix:
                continue
            expires_unix = min(unix_ts, _MAX_UNIX_TIMESTAMP)

        decrypted = _decrypt_chrome_cookie_value(str(host_key), str(value or ""), enc_val, aes_key)
        if decrypted is None:
            continue

        cookies.append(
            SyncedCookie(
                domain=str(host_key),
                name=str(name),
                value=decrypted,
                path=str(path or "/"),
                expires_unix=expires_unix,
                secure=bool(is_secure),
                http_only=bool(is_httponly),
                same_site=int(samesite) if samesite is not None else -1,
            )
        )

    return cookies


# ----------------------------------------------------------------------
# Live Chrome DevTools Protocol (CDP) Cookie Sync over 127.0.0.1
# ----------------------------------------------------------------------

def _ws_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ChromeSyncError("Chrome remote debugging socket closed unexpectedly.")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(sock: socket.socket) -> str:
    message = bytearray()
    while True:
        first, second = _ws_recv_exact(sock, 2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        mask_key = _ws_recv_exact(sock, 4) if masked else None
        payload = _ws_recv_exact(sock, length)
        if mask_key:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

        if opcode == 0x8:  # close
            raise ChromeSyncError("Chrome closed the remote debugging connection.")
        if opcode == 0x9:  # ping
            _ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0xA:  # pong
            continue
        message.extend(payload)
        if fin:
            return message.decode("utf-8", errors="replace")


def _cdp_call(ws_url: str, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
    parsed = urlsplit(ws_url)
    host = parsed.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ChromeSyncError("Only local Chrome debugging endpoints (127.0.0.1) are supported.")
    port = parsed.port or 9222
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(handshake)
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise ChromeSyncError("Chrome remote debugging handshake failed.")
            resp += chunk
            if len(resp) > 65536:
                raise ChromeSyncError("Invalid HTTP response from Chrome debugging endpoint.")
        status_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        if "101" not in status_line:
            raise ChromeSyncError(f"Chrome rejected WebSocket upgrade ({status_line}).")

        req_id = 1
        body = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8")
        _ws_send_frame(sock, 0x1, body)
        while True:
            text = _ws_recv_text(sock)
            msg = json.loads(text)
            if msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    raise ChromeSyncError(str(err.get("message") if isinstance(err, dict) else err))
                return msg.get("result") or {}


def probe_cdp_endpoint(port: int = 9222, timeout: float = 1.2) -> dict | None:
    """Return /json/version dict if a local Chrome debugging port is listening."""
    try:
        with urlopen(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def read_chrome_cookies_cdp(
    port: int = 9222,
    *,
    domain_filter: str | None = None,
) -> tuple[list[SyncedCookie], str]:
    """Fetch all cookies from a live Chrome instance with remote debugging enabled."""
    version_info = probe_cdp_endpoint(port)
    if not version_info:
        raise ChromeSyncError(
            f"No Chrome remote debugging server found on 127.0.0.1:{port}. "
            "Enable remote debugging in Chrome (chrome://inspect/#remote-debugging) "
            "or launch Chrome with the CLI command shown below."
        )

    raw_cookies: list[dict] | None = None
    browser_ws = version_info.get("webSocketDebuggerUrl")
    if isinstance(browser_ws, str) and browser_ws:
        try:
            res = _cdp_call(browser_ws, "Storage.getCookies")
            if isinstance(res.get("cookies"), list):
                raw_cookies = res["cookies"]
        except ChromeSyncError:
            raw_cookies = None

    if raw_cookies is None:
        try:
            with urlopen(f"http://127.0.0.1:{int(port)}/json/list", timeout=2.5) as resp:
                targets = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except (URLError, OSError, ValueError) as exc:
            raise ChromeSyncError(f"Could not list Chrome tabs on port {port}: {exc}") from exc

        for target in targets if isinstance(targets, list) else ():
            ws_url = target.get("webSocketDebuggerUrl") if isinstance(target, dict) else None
            if isinstance(ws_url, str) and ws_url:
                try:
                    res = _cdp_call(ws_url, "Network.getAllCookies")
                    if isinstance(res.get("cookies"), list):
                        raw_cookies = res["cookies"]
                        break
                except ChromeSyncError:
                    continue

    if raw_cookies is None:
        raise ChromeSyncError(
            f"Connected to Chrome on port {port}, but could not read cookies. "
            "Make sure at least one tab is open in Chrome."
        )

    target_base = registrable_domain(domain_filter) if domain_filter else ""
    now_unix = int(time.time())
    same_site_map = {"none": 0, "lax": 1, "strict": 2}
    cookies: list[SyncedCookie] = []

    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "")
        name = str(item.get("name") or "")
        if not domain or not name:
            continue
        if target_base and not _cookie_matches_domain(domain, target_base):
            continue

        expires_raw = item.get("expires")
        expires_unix: int | None = None
        if isinstance(expires_raw, (int, float)) and expires_raw > 0:
            ts = int(expires_raw)
            if ts <= now_unix:
                continue
            expires_unix = min(ts, _MAX_UNIX_TIMESTAMP)

        ss_str = str(item.get("sameSite") or "").strip().lower()
        cookies.append(
            SyncedCookie(
                domain=domain,
                name=name,
                value=str(item.get("value") or ""),
                path=str(item.get("path") or "/"),
                expires_unix=expires_unix,
                secure=bool(item.get("secure")),
                http_only=bool(item.get("httpOnly")),
                same_site=same_site_map.get(ss_str, -1),
            )
        )

    browser_label = str(version_info.get("Browser") or f"Chrome :{port}")
    return cookies, browser_label


def build_chrome_cli_command(port: int = 9222, profile: ChromeProfileInfo | None = None) -> str:
    """Build a macOS CLI command to launch Chrome with remote debugging enabled."""
    app_name = profile.app_name if profile is not None else "Google Chrome"
    debug_dir = Path.home() / "Library" / "Application Support" / "File Cleaner" / "ChromeDebugProfile"
    return (
        f"open -na {shlex.quote(app_name)} --args "
        f"--remote-debugging-port={int(port)} "
        f"--user-data-dir={shlex.quote(str(debug_dir))}"
    )


def open_cli_in_terminal(command: str) -> None:
    """Open macOS Terminal and run/display the Chrome CLI command."""
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    script = f'tell application "Terminal"\nactivate\ndo script "{escaped}"\nend tell'
    subprocess.Popen(
        ["/usr/bin/osascript", "-e", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ----------------------------------------------------------------------
# Injecting Synced Cookies into QtWebEngineProfile
# ----------------------------------------------------------------------

def apply_cookies_to_profile(profile, cookies: list[SyncedCookie]) -> tuple[int, int]:
    """Inject decrypted Chrome cookies into QtWebEngine's persistent cookie store.

    Returns (imported_cookie_count, unique_domain_count).
    """
    if profile is None or not cookies:
        return (0, 0)
    cookie_store = profile.cookieStore()
    if cookie_store is None:
        return (0, 0)

    has_samesite = hasattr(QNetworkCookie, "SameSite") and hasattr(QNetworkCookie, "setSameSitePolicy")
    if has_samesite:
        ss_enum = QNetworkCookie.SameSite
        samesite_lookup = {
            0: getattr(ss_enum, "None_", ss_enum.Default),
            1: getattr(ss_enum, "Lax", ss_enum.Default),
            2: getattr(ss_enum, "Strict", ss_enum.Default),
        }
    else:
        samesite_lookup = {}

    imported = 0
    domains: set[str] = set()
    utc_tz = QTimeZone.utc()

    for c in cookies:
        host = c.domain.lstrip(".").strip()
        if not host or any(ch in host for ch in (" ", "/", "\\", "\r", "\n")):
            continue
        try:
            name_bytes = c.name.encode("utf-8")
            val_bytes = c.value.encode("utf-8")
        except UnicodeEncodeError:
            continue

        qcookie = QNetworkCookie(name_bytes, val_bytes)
        # Preserve host-only semantics (required by __Host- cookies and strict auth sessions).
        if c.domain.startswith("."):
            qcookie.setDomain(c.domain)
        path = c.path if c.path.startswith("/") else "/"
        qcookie.setPath(path)
        qcookie.setSecure(c.secure)
        qcookie.setHttpOnly(c.http_only)

        if c.expires_unix is not None and c.expires_unix > 0:
            qcookie.setExpirationDate(QDateTime.fromSecsSinceEpoch(int(c.expires_unix), utc_tz))

        if has_samesite and c.same_site in samesite_lookup:
            qcookie.setSameSitePolicy(samesite_lookup[c.same_site])

        scheme = "https" if c.secure else "http"
        origin = QUrl(f"{scheme}://{host}{path}")
        if not origin.isValid():
            origin = QUrl(f"{scheme}://{host}/")
        cookie_store.setCookie(qcookie, origin)
        imported += 1
        domains.add(host.lower())

    return (imported, len(domains))


# ----------------------------------------------------------------------
# Background Sync Worker (keeps UI responsive during Keychain prompt)
# ----------------------------------------------------------------------

class ChromeSyncWorker(QThread):
    finished_ok = Signal(object, object, object)  # (cookies, bookmarks, metadata_dict)
    failed = Signal(str)

    def __init__(
        self,
        *,
        mode: str,
        profile: ChromeProfileInfo | None = None,
        domain_filter: str | None = None,
        import_bookmarks: bool = False,
        cdp_port: int = 9222,
        parent=None,
    ):
        super().__init__(parent)
        self._mode = mode
        self._profile = profile
        self._domain_filter = domain_filter
        self._import_bookmarks = import_bookmarks
        self._cdp_port = cdp_port

    def run(self) -> None:
        try:
            if self._mode == "keychain":
                if self._profile is None:
                    raise ChromeSyncError("No Chrome profile selected.")
                cookies = read_chrome_cookies_keychain(
                    self._profile,
                    domain_filter=self._domain_filter,
                )
                bookmarks = read_chrome_bookmarks(self._profile) if self._import_bookmarks else []
                meta = self._profile.to_metadata(method="keychain")
                self.finished_ok.emit(cookies, bookmarks, meta)
            elif self._mode == "cdp":
                cookies, label = read_chrome_cookies_cdp(
                    self._cdp_port,
                    domain_filter=self._domain_filter,
                )
                meta = {
                    "browser_name": "Google Chrome",
                    "app_name": "Google Chrome",
                    "profile_dir_name": f"cdp:{self._cdp_port}",
                    "display_name": label,
                    "email": f"localhost:{self._cdp_port}",
                    "method": "cdp",
                    "cdp_port": int(self._cdp_port),
                    "last_sync": int(time.time()),
                }
                self.finished_ok.emit(cookies, [], meta)
            else:
                raise ChromeSyncError(f"Unknown sync mode: {self._mode}")
        except ChromeSyncError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(f"Unexpected error syncing from Chrome: {exc}")


# ----------------------------------------------------------------------
# Native-Themed Chrome Connect Dialog
# ----------------------------------------------------------------------

class ChromeConnectDialog(QDialog):
    """Modal dialog for connecting a Chrome user profile or live CDP session."""

    def __init__(
        self,
        app,
        *,
        current_host: str = "",
        linked_meta: dict | None = None,
        on_synced=None,
        parent=None,
    ):
        super().__init__(parent)
        self.app = app
        self._current_host = (current_host or "").strip().lower()
        self._current_base = registrable_domain(self._current_host)
        self._linked_meta = linked_meta if isinstance(linked_meta, dict) else None
        self._on_synced = on_synced
        self._profiles: list[ChromeProfileInfo] = discover_chrome_profiles()
        self._worker: ChromeSyncWorker | None = None
        self._cdp_poll_timer = QTimer(self)
        self._cdp_poll_timer.setInterval(1000)
        self._cdp_poll_timer.timeout.connect(self._poll_cdp_ready)
        self._cdp_poll_attempts = 0

        self.setWindowTitle("Connect Chrome User")
        self.setModal(False)
        self.setMinimumWidth(510)
        self._build_ui()
        self._apply_theme()
        self._refresh_cdp_status()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        title = QLabel("Connect Your Chrome User", self)
        title.setObjectName("ChromeDlgTitle")
        root.addWidget(title)

        subtitle = QLabel(
            "Bring your logged-in Chrome sessions into File Cleaner's browser so you don't have to sign in again.",
            self,
        )
        subtitle.setObjectName("ChromeDlgMuted")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        self.tabs = QTabWidget(self)
        self.tabs.setTabBar(ScrollingTabBar(self.tabs))
        self.tabs.tabBar().setUsesScrollButtons(True)
        self.tabs.setObjectName("ChromeDlgTabs")
        root.addWidget(self.tabs, 1)

        # ---- Tab 1: Direct Chrome Profile (Keychain) ----
        profile_tab = QWidget(self.tabs)
        p_layout = QVBoxLayout(profile_tab)
        p_layout.setContentsMargins(14, 14, 14, 14)
        p_layout.setSpacing(10)

        prof_label = QLabel("Chrome Profile", profile_tab)
        prof_label.setObjectName("ChromeDlgLabel")
        p_layout.addWidget(prof_label)

        self.profile_combo = QComboBox(profile_tab)
        self.profile_combo.setObjectName("ChromeDlgCombo")
        if self._profiles:
            selected_idx = 0
            linked_dir = (self._linked_meta or {}).get("profile_dir_name")
            linked_browser = (self._linked_meta or {}).get("browser_name")
            for idx, prof in enumerate(self._profiles):
                self.profile_combo.addItem(prof.label, prof)
                if linked_dir and prof.profile_dir_name == linked_dir and prof.browser_name == linked_browser:
                    selected_idx = idx
            self.profile_combo.setCurrentIndex(selected_idx)
        else:
            self.profile_combo.addItem("No local Chrome profiles found", None)
            self.profile_combo.setEnabled(False)
        self.profile_combo.currentIndexChanged.connect(self._refresh_cli_command)
        p_layout.addWidget(self.profile_combo)

        scope_label = QLabel("Cookies to Sync", profile_tab)
        scope_label.setObjectName("ChromeDlgLabel")
        p_layout.addWidget(scope_label)

        self.scope_group = QButtonGroup(self)
        self.scope_all_radio = QRadioButton("All logged-in websites (recommended)", profile_tab)
        self.scope_all_radio.setChecked(True)
        self.scope_group.addButton(self.scope_all_radio)
        p_layout.addWidget(self.scope_all_radio)

        site_text = (
            f"Current site only ({self._current_base})"
            if self._current_base
            else "Current site only (open a website first)"
        )
        self.scope_site_radio = QRadioButton(site_text, profile_tab)
        self.scope_site_radio.setEnabled(bool(self._current_base))
        self.scope_group.addButton(self.scope_site_radio)
        p_layout.addWidget(self.scope_site_radio)

        self.import_bookmarks_cb = QCheckBox("Also import bookmarks from this Chrome profile", profile_tab)
        self.import_bookmarks_cb.setChecked(False)
        p_layout.addWidget(self.import_bookmarks_cb)

        note = QFrame(profile_tab)
        note.setObjectName("ChromeDlgNote")
        note_lay = QVBoxLayout(note)
        note_lay.setContentsMargins(10, 8, 10, 8)
        note_lbl = QLabel(
            "macOS will prompt you once to Allow reading 'Chrome Safe Storage' from your Keychain. "
            "Everything stays local on your Mac and Chrome's files are never modified.",
            note,
        )
        note_lbl.setObjectName("ChromeDlgMuted")
        note_lbl.setWordWrap(True)
        note_lay.addWidget(note_lbl)
        p_layout.addWidget(note)
        p_layout.addStretch(1)

        self.tabs.addTab(profile_tab, "Chrome Profile (1-Click)")

        # ---- Tab 2: Live Chrome Connection (CDP / CLI) ----
        cdp_tab = QWidget(self.tabs)
        c_layout = QVBoxLayout(cdp_tab)
        c_layout.setContentsMargins(14, 14, 14, 14)
        c_layout.setSpacing(10)

        cdp_intro = QLabel(
            "Connect directly to a running Chrome instance with Remote Debugging enabled (no Keychain prompt needed). "
            "Click Connect & Launch Chrome below to run the command inside File Cleaner's Terminal and open Chrome, "
            "or enable remote debugging in your already-open Chrome at chrome://inspect/#remote-debugging.",
            cdp_tab,
        )
        cdp_intro.setObjectName("ChromeDlgMuted")
        cdp_intro.setWordWrap(True)
        c_layout.addWidget(cdp_intro)

        port_row = QHBoxLayout()
        port_row.setSpacing(8)
        port_lbl = QLabel("Debug Port:", cdp_tab)
        port_lbl.setObjectName("ChromeDlgLabel")
        self.cdp_port_spin = QSpinBox(cdp_tab)
        self.cdp_port_spin.setRange(1024, 65535)
        self.cdp_port_spin.setValue(int((self._linked_meta or {}).get("cdp_port") or 9222))
        self.cdp_port_spin.valueChanged.connect(self._on_cdp_port_changed)

        self.cdp_probe_btn = QPushButton("Check Connection", cdp_tab)
        self.cdp_probe_btn.setProperty("role", "dlg_pill")
        self.cdp_probe_btn.clicked.connect(self._refresh_cdp_status)

        self.cdp_status_lbl = QLabel("", cdp_tab)
        self.cdp_status_lbl.setObjectName("ChromeDlgMuted")

        port_row.addWidget(port_lbl)
        port_row.addWidget(self.cdp_port_spin)
        port_row.addWidget(self.cdp_probe_btn)
        port_row.addWidget(self.cdp_status_lbl, 1)
        c_layout.addLayout(port_row)

        cli_lbl = QLabel("Terminal CLI Command", cdp_tab)
        cli_lbl.setObjectName("ChromeDlgLabel")
        c_layout.addWidget(cli_lbl)

        self.cli_edit = QLineEdit(cdp_tab)
        self.cli_edit.setObjectName("ChromeDlgCli")
        self.cli_edit.setReadOnly(True)
        self.cli_edit.setText(build_chrome_cli_command(self.cdp_port_spin.value(), self._selected_profile()))
        c_layout.addWidget(self.cli_edit)

        cli_btns = QHBoxLayout()
        cli_btns.setSpacing(8)

        self.launch_terminal_btn = QPushButton("Connect & Launch Chrome", cdp_tab)
        self.launch_terminal_btn.setProperty("role", "dlg_primary")
        self.launch_terminal_btn.setToolTip("Run this command in File Cleaner's Terminal and open Chrome")
        self.launch_terminal_btn.clicked.connect(self._launch_chrome_in_terminal)

        self.copy_cli_btn = QPushButton("Copy Command", cdp_tab)
        self.copy_cli_btn.setProperty("role", "dlg_pill")
        self.copy_cli_btn.clicked.connect(self._copy_cli_command)

        self.open_inspect_btn = QPushButton("Chrome Remote Debug…", cdp_tab)
        self.open_inspect_btn.setProperty("role", "dlg_pill")
        self.open_inspect_btn.clicked.connect(self._open_chrome_inspect)

        cli_btns.addWidget(self.launch_terminal_btn)
        cli_btns.addWidget(self.copy_cli_btn)
        cli_btns.addWidget(self.open_inspect_btn)
        cli_btns.addStretch(1)
        c_layout.addLayout(cli_btns)
        c_layout.addStretch(1)

        self.tabs.addTab(cdp_tab, "Live Chrome (CLI / Port)")
        if (self._linked_meta or {}).get("method") == "cdp":
            self.tabs.setCurrentIndex(1)

        # ---- Status + Footer Buttons ----
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("ChromeDlgStatus")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        root.addWidget(self.status_label)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)

        self.cancel_btn = QPushButton("Cancel", self)
        self.cancel_btn.setProperty("role", "dlg_pill")
        self.cancel_btn.clicked.connect(self.reject)

        self.sync_btn = QPushButton("Connect & Sync Cookies", self)
        self.sync_btn.setProperty("role", "dlg_primary")
        self.sync_btn.setDefault(True)
        self.sync_btn.clicked.connect(self._start_sync)

        footer.addWidget(self.cancel_btn)
        footer.addWidget(self.sync_btn)
        root.addLayout(footer)

        self.tabs.currentChanged.connect(self._update_sync_button_state)
        self._update_sync_button_state()

    def _apply_theme(self) -> None:
        c = self.app.colors
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #ChromeDlgTitle {{
                font-size: 16px;
                font-weight: 700;
                color: {c["text"]};
            }}
            #ChromeDlgLabel {{
                font-size: 12px;
                font-weight: 600;
                color: {c["text"]};
            }}
            #ChromeDlgMuted {{
                font-size: 11px;
                color: {c["muted"]};
            }}
            #ChromeDlgStatus {{
                font-size: 11px;
                color: {c["text"]};
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 7px 10px;
            }}
            #ChromeDlgNote {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            QTabWidget::pane {{
                border: 1px solid {c["line"]};
                border-radius: 8px;
                background: {c["alternate"]};
            }}
            QTabBar::tab {{
                background: {c["surface"]};
                color: {c["muted"]};
                border: 1px solid {c["line"]};
                border-bottom: none;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                padding: 6px 12px;
                margin-right: 3px;
                font-size: 12px;
                font-weight: 500;
            }}
            QTabBar::tab:selected {{
                background: {c["alternate"]};
                color: {c["text"]};
                font-weight: 600;
            }}
            QComboBox, QSpinBox, #ChromeDlgCli {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                padding: 5px 8px;
                font-size: 12px;
            }}
            #ChromeDlgCli {{
                font-family: Menlo, Monaco, monospace;
                font-size: 11px;
            }}
            QRadioButton, QCheckBox {{
                color: {c["text"]};
                font-size: 12px;
                spacing: 6px;
            }}
            QPushButton[role="dlg_pill"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 6px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="dlg_pill"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="dlg_primary"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: 1px solid {c["accent"]};
                border-radius: 7px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="dlg_primary"]:hover {{
                background: {c["accent_hover"]};
            }}
            QPushButton:disabled {{
                color: {c["button_disabled_text"]};
            }}
        """)

    def _selected_profile(self) -> ChromeProfileInfo | None:
        return self.profile_combo.currentData() if hasattr(self, "profile_combo") else None

    def _update_sync_button_state(self) -> None:
        busy = self._worker is not None and self._worker.isRunning()
        if self.tabs.currentIndex() == 0:
            self.sync_btn.setText("Syncing…" if busy else "Connect & Sync Cookies")
            self.sync_btn.setEnabled((not busy) and (self._selected_profile() is not None))
        else:
            self.sync_btn.setText("Connecting…" if busy else "Pull Cookies from Live Chrome")
            self.sync_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)

    def _refresh_cli_command(self) -> None:
        if hasattr(self, "cli_edit"):
            self.cli_edit.setText(build_chrome_cli_command(self.cdp_port_spin.value(), self._selected_profile()))

    def _on_cdp_port_changed(self, _value: int) -> None:
        self._cdp_poll_timer.stop()
        self._refresh_cli_command()
        self._refresh_cdp_status()

    def _refresh_cdp_status(self, *, timeout: float = 0.5) -> dict | None:
        info = probe_cdp_endpoint(self.cdp_port_spin.value(), timeout=timeout)
        if info:
            ver = info.get("Browser") or "Chrome"
            self.cdp_status_lbl.setText(f"Connected: {ver}")
        else:
            self.cdp_status_lbl.setText("Not listening yet")
        return info

    def _copy_cli_command(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.cli_edit.text())
        self._show_status("Copied CLI command to clipboard.")

    def _launch_chrome_in_terminal(self) -> None:
        cmd = self.cli_edit.text().strip()
        if not cmd:
            return
        ran_internal = bool(hasattr(self.app, "run_in_terminal") and self.app.run_in_terminal(cmd, execute=True))
        if not ran_internal:
            open_cli_in_terminal(cmd)
        self.cdp_status_lbl.setText("Waiting for Chrome…")
        self._cdp_poll_attempts = 0
        self._cdp_poll_timer.start()
        if ran_internal:
            self._show_status(
                "Running command in File Cleaner's Terminal to launch Chrome… "
                "Sign in inside Chrome if needed, then click Pull Cookies from Live Chrome."
            )
        else:
            self._show_status(
                "Opened Terminal with the Chrome debug CLI command. "
                "Sign in inside Chrome if needed, then click Pull Cookies from Live Chrome."
            )

    def _poll_cdp_ready(self) -> None:
        self._cdp_poll_attempts += 1
        info = self._refresh_cdp_status(timeout=0.25)
        if info:
            self._cdp_poll_timer.stop()
            self._show_status(
                "Chrome is connected! Sign in inside Chrome if needed, then click Pull Cookies from Live Chrome."
            )
        elif self._cdp_poll_attempts >= 30:
            self._cdp_poll_timer.stop()
            port = self.cdp_port_spin.value()
            self._show_status(
                f"Still waiting for Chrome on port {port}. Check File Cleaner's Terminal, then click Check Connection."
            )

    def _open_chrome_inspect(self) -> None:
        subprocess.Popen(
            ["/usr/bin/open", "-a", "Google Chrome", "chrome://inspect/#remote-debugging"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._show_status("Opened Chrome remote debugging settings. Toggle it on, then click Check Connection.")

    def _show_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.show()

    def _start_sync(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        domain_filter = self._current_base if (self.scope_site_radio.isChecked() and self._current_base) else None

        if self.tabs.currentIndex() == 0:
            profile = self._selected_profile()
            if profile is None:
                self._show_status("No local Chrome profile was detected on this Mac.")
                return
            self._show_status(
                f"Waiting for macOS Keychain authorization to read cookies from {profile.display_name}…"
            )
            self._worker = ChromeSyncWorker(
                mode="keychain",
                profile=profile,
                domain_filter=domain_filter,
                import_bookmarks=self.import_bookmarks_cb.isChecked(),
                parent=self,
            )
        else:
            port = self.cdp_port_spin.value()
            self._show_status(f"Connecting to live Chrome on 127.0.0.1:{port}…")
            self._worker = ChromeSyncWorker(
                mode="cdp",
                domain_filter=domain_filter,
                cdp_port=port,
                parent=self,
            )

        self._worker.finished_ok.connect(self._on_worker_ok)
        self._worker.failed.connect(self._on_worker_failed)
        self._update_sync_button_state()
        self._worker.start()

    def _on_worker_ok(self, cookies: list[SyncedCookie], bookmarks: list[dict], meta: dict) -> None:
        self._worker = None
        self._update_sync_button_state()
        if callable(self._on_synced):
            self._on_synced(cookies, bookmarks, meta)
        self.accept()

    def _on_worker_failed(self, error_message: str) -> None:
        self._worker = None
        self._update_sync_button_state()
        self._show_status(error_message)

    def done(self, result: int) -> None:
        self._cdp_poll_timer.stop()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._cdp_poll_timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.quit()
            self._worker.wait(1000)
            self._worker = None
        super().closeEvent(event)


def format_last_sync(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone()
        return dt.strftime("%b %d, %H:%M")
    except Exception:
        return ""
