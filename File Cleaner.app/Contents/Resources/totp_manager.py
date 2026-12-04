"""Built-in TOTP Authenticator (Google Authenticator / RFC 6238) & 1-Click Autofill.

Features:
- Standard RFC 6238 / RFC 4226 rotating 6-digit (or 8-digit) codes (SHA1/SHA256/SHA512, 30s period)
- Supports manual Base32 rotary keys, otpauth://totp/... URIs, AND official Google Authenticator
  "Transfer accounts -> Export accounts" QR payloads (otpauth-migration://offline?data=...)
- Built-in macOS CoreImage QR code scanner: scan a 2FA QR code directly off the active browser tab
  or import a QR screenshot/image file with zero external Python packages
- Encrypted local vault (AES-128-CBC via macOS CommonCrypto + HMAC-SHA256) backed by a 32-byte
  master key stored in macOS Keychain
- Smart 1-click webpage autofill supporting both single OTP inputs (React/Vue/HTML) and 6-box
  split digit inputs
"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlsplit

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QTimer, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from chrome_sync import registrable_domain
from scan_cache import read_json, write_json


_KEYCHAIN_SERVICE = "File Cleaner TOTP Vault"
_KEYCHAIN_ACCOUNT = "master_v1"
_VAULT_MAGIC = b"FCT1"

_ISSUER_DOMAIN_HINTS: dict[str, str] = {
    "github": "github.com",
    "google": "google.com",
    "gmail": "google.com",
    "youtube": "youtube.com",
    "aws": "amazon.com",
    "amazon": "amazon.com",
    "amazon web services": "amazon.com",
    "cloudflare": "cloudflare.com",
    "discord": "discord.com",
    "stripe": "stripe.com",
    "vercel": "vercel.com",
    "netlify": "netlify.com",
    "gitlab": "gitlab.com",
    "bitbucket": "bitbucket.org",
    "atlassian": "atlassian.com",
    "microsoft": "microsoft.com",
    " slack": "slack.com",
    "slack": "slack.com",
    "dropbox": "dropbox.com",
    "openai": "openai.com",
    "anthropic": "anthropic.com",
    "supabase": "supabase.com",
    "firebase": "google.com",
    "digitalocean": "digitalocean.com",
    "npm": "npmjs.com",
    "pypi": "pypi.org",
    "apple": "apple.com",
    "x": "x.com",
    "twitter": "x.com",
    "reddit": "reddit.com",
    "twitch": "twitch.tv",
    "imaginy": "imaginy.ai",
}


class TOTPError(RuntimeError):
    """User-facing error raised by the TOTP Authenticator."""


@dataclass
class TOTPAccount:
    id: str
    issuer: str
    account: str
    secret: str  # Normalized uppercase Base32 without '=' padding
    domain: str = ""
    digits: int = 6
    period: int = 30
    algorithm: str = "SHA1"

    @property
    def display_title(self) -> str:
        if self.issuer and self.account:
            return f"{self.issuer} · {self.account}"
        return self.issuer or self.account or self.domain or "Authenticator Key"

    def matches_host(self, host: str) -> bool:
        base = registrable_domain(host)
        if not base:
            return False
        if self.domain:
            acct_base = registrable_domain(self.domain)
            if acct_base and (acct_base == base or base.endswith(f".{acct_base}")):
                return True
        issuer_low = self.issuer.strip().lower()
        if issuer_low:
            hint = _ISSUER_DOMAIN_HINTS.get(issuer_low, "")
            if hint and registrable_domain(hint) == base:
                return True
            host_stem = base.split(".", 1)[0]
            if len(host_stem) >= 3 and host_stem == re.sub(r"[^a-z0-9]", "", issuer_low):
                return True
        return False

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "issuer": self.issuer,
            "account": self.account,
            "secret": self.secret,
            "domain": self.domain,
            "digits": self.digits,
            "period": self.period,
            "algorithm": self.algorithm,
        }

    @staticmethod
    def from_dict(d: dict) -> "TOTPAccount | None":
        if not isinstance(d, dict) or not d.get("secret"):
            return None
        try:
            secret = normalize_base32_secret(str(d["secret"]))
        except TOTPError:
            return None
        digits = int(d.get("digits") or 6)
        if digits not in (6, 7, 8):
            digits = 6
        period = max(10, min(120, int(d.get("period") or 30)))
        algo = str(d.get("algorithm") or "SHA1").upper()
        if algo not in ("SHA1", "SHA256", "SHA512"):
            algo = "SHA1"
        return TOTPAccount(
            id=str(d.get("id") or secrets.token_hex(8)),
            issuer=str(d.get("issuer") or "").strip(),
            account=str(d.get("account") or "").strip(),
            secret=secret,
            domain=str(d.get("domain") or "").strip().lower(),
            digits=digits,
            period=period,
            algorithm=algo,
        )


# ----------------------------------------------------------------------
# RFC 6238 TOTP Calculation & URI / Google Migration Parsers
# ----------------------------------------------------------------------

def normalize_base32_secret(raw: str) -> str:
    cleaned = re.sub(r"[\s\-]+", "", (raw or "").strip()).upper().rstrip("=")
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+", cleaned):
        raise TOTPError("Invalid rotary secret key. Enter a valid Base32 key (letters A–Z and digits 2–7).")
    padded = cleaned + ("=" * ((8 - len(cleaned) % 8) % 8))
    try:
        decoded = base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise TOTPError("Invalid Base32 secret key.") from exc
    if not decoded:
        raise TOTPError("Secret key cannot be empty.")
    return cleaned


def _decode_base32(secret: str) -> bytes:
    cleaned = normalize_base32_secret(secret)
    padded = cleaned + ("=" * ((8 - len(cleaned) % 8) % 8))
    return base64.b32decode(padded, casefold=True)


def compute_totp(account: TOTPAccount, timestamp: float | None = None) -> tuple[str, float]:
    """Return (code_str, seconds_remaining) for the given TOTP account."""
    now = time.time() if timestamp is None else float(timestamp)
    period = max(10, int(account.period or 30))
    counter = int(now // period)
    remaining = period - (now % period)

    key = _decode_base32(account.secret)
    msg = struct.pack(">Q", counter)
    algo_map = {
        "SHA1": hashlib.sha1,
        "SHA256": hashlib.sha256,
        "SHA512": hashlib.sha512,
    }
    digest = hmac.new(key, msg, algo_map.get(account.algorithm.upper(), hashlib.sha1)).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    digits = account.digits if account.digits in (6, 7, 8) else 6
    code = str(binary % (10 ** digits)).zfill(digits)
    return code, remaining


def format_totp_code(code: str) -> str:
    if len(code) == 6:
        return f"{code[:3]} {code[3:]}"
    if len(code) == 8:
        return f"{code[:4]} {code[4:]}"
    return code


def _infer_domain_from_issuer(issuer: str, fallback_domain: str = "") -> str:
    low = (issuer or "").strip().lower()
    if low in _ISSUER_DOMAIN_HINTS:
        return _ISSUER_DOMAIN_HINTS[low]
    if "." in low and " " not in low:
        return registrable_domain(low)
    return registrable_domain(fallback_domain) if fallback_domain else ""


def parse_otpauth_uri(uri: str, *, fallback_domain: str = "") -> list[TOTPAccount]:
    """Parse an otpauth://totp/... or Google Authenticator otpauth-migration://... URI."""
    raw = (uri or "").strip()
    low = raw.lower()
    if low.startswith("otpauth-migration://"):
        return parse_google_migration_uri(raw)
    if not low.startswith("otpauth://"):
        raise TOTPError("Expected an otpauth:// or otpauth-migration:// URI.")

    parsed = urlsplit(raw)
    kind = parsed.netloc.lower()
    if kind != "totp":
        raise TOTPError(f"Unsupported OTP type '{kind}' (only TOTP rotating time keys are supported).")

    label = unquote(parsed.path.lstrip("/"))
    params = {k.lower(): v[0] for k, v in parse_qs(parsed.query).items() if v}
    secret = normalize_base32_secret(params.get("secret", ""))

    issuer = params.get("issuer", "").strip()
    account_name = label
    if ":" in label:
        label_issuer, account_name = label.split(":", 1)
        if not issuer:
            issuer = label_issuer.strip()
        account_name = account_name.strip()

    digits = int(params.get("digits") or 6)
    if digits not in (6, 7, 8):
        digits = 6
    period = max(10, min(120, int(params.get("period") or 30)))
    algo = params.get("algorithm", "SHA1").strip().upper()
    if algo not in ("SHA1", "SHA256", "SHA512"):
        algo = "SHA1"

    domain = _infer_domain_from_issuer(issuer, fallback_domain)
    return [
        TOTPAccount(
            id=secrets.token_hex(8),
            issuer=issuer or domain or "Authenticator",
            account=account_name,
            secret=secret,
            domain=domain,
            digits=digits,
            period=period,
            algorithm=algo,
        )
    ]


def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while idx < len(buf):
        b = buf[idx]
        idx += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, idx
        shift += 7
        if shift > 63:
            break
    raise TOTPError("Malformed Google Authenticator migration payload.")


def _parse_protobuf_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    fields: list[tuple[int, int, int | bytes]] = []
    idx = 0
    n = len(buf)
    while idx < n:
        tag, idx = _read_varint(buf, idx)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, idx = _read_varint(buf, idx)
            fields.append((field_num, wire_type, val))
        elif wire_type == 2:
            length, idx = _read_varint(buf, idx)
            if idx + length > n:
                raise TOTPError("Truncated Google Authenticator migration data.")
            fields.append((field_num, wire_type, buf[idx : idx + length]))
            idx += length
        elif wire_type == 1:
            idx += 8
        elif wire_type == 5:
            idx += 4
        else:
            raise TOTPError("Unsupported wire type in migration payload.")
    return fields


def parse_google_migration_uri(uri: str) -> list[TOTPAccount]:
    """Decode official Google Authenticator 'Transfer accounts -> Export accounts' QR URIs."""
    parsed = urlsplit(uri.strip())
    qs = parse_qs(parsed.query)
    raw_data = (qs.get("data") or [""])[0]
    if not raw_data:
        raise TOTPError("Missing 'data' parameter in Google Authenticator export link.")
    b64 = unquote(raw_data).strip().replace(" ", "+")
    b64 += "=" * ((4 - len(b64) % 4) % 4)
    try:
        payload = base64.b64decode(b64)
    except Exception as exc:
        raise TOTPError("Could not base64-decode Google Authenticator export data.") from exc

    accounts: list[TOTPAccount] = []
    algo_lookup = {1: "SHA1", 2: "SHA256", 3: "SHA512"}
    digits_lookup = {1: 6, 2: 8, 6: 6, 8: 8}

    for field_num, wire_type, val in _parse_protobuf_fields(payload):
        if field_num != 1 or wire_type != 2 or not isinstance(val, bytes):
            continue
        secret_bytes = b""
        name = ""
        issuer = ""
        algo = "SHA1"
        digits = 6
        otp_type = 2  # default TOTP
        for fnum, wtype, fval in _parse_protobuf_fields(val):
            if fnum == 1 and wtype == 2 and isinstance(fval, bytes):
                secret_bytes = fval
            elif fnum == 2 and wtype == 2 and isinstance(fval, bytes):
                name = fval.decode("utf-8", errors="replace").strip()
            elif fnum == 3 and wtype == 2 and isinstance(fval, bytes):
                issuer = fval.decode("utf-8", errors="replace").strip()
            elif fnum == 4 and wtype == 0 and isinstance(fval, int):
                algo = algo_lookup.get(fval, "SHA1")
            elif fnum == 5 and wtype == 0 and isinstance(fval, int):
                digits = digits_lookup.get(fval, 6)
            elif fnum == 6 and wtype == 0 and isinstance(fval, int):
                otp_type = fval

        if otp_type == 1 or not secret_bytes:
            # Skip HOTP counter-based keys or empty entries
            continue
        b32_secret = base64.b32encode(secret_bytes).decode("ascii").rstrip("=")
        if ":" in name:
            prefix, rest = name.split(":", 1)
            if not issuer:
                issuer = prefix.strip()
            name = rest.strip()
        domain = _infer_domain_from_issuer(issuer)
        accounts.append(
            TOTPAccount(
                id=secrets.token_hex(8),
                issuer=issuer or name or "Google Authenticator",
                account=name,
                secret=b32_secret,
                domain=domain,
                digits=digits,
                period=30,
                algorithm=algo,
            )
        )

    if not accounts:
        raise TOTPError("No TOTP rotating accounts were found in that Google Authenticator QR code.")
    return accounts


# ----------------------------------------------------------------------
# macOS CoreImage QR Code Scanner (Zero External Dependencies)
# ----------------------------------------------------------------------

_qr_detector = None


def decode_qr_codes_from_bytes(image_bytes: bytes) -> list[str]:
    """Decode QR code payload strings from PNG/JPEG/HEIC/TIFF bytes using macOS CoreImage."""
    global _qr_detector
    if not image_bytes:
        return []
    try:
        import objc
        from Foundation import NSData
        ctypes.CDLL("/System/Library/Frameworks/CoreImage.framework/CoreImage")
        CIImage = objc.lookUpClass("CIImage")
        CIDetector = objc.lookUpClass("CIDetector")
        if _qr_detector is None:
            _qr_detector = CIDetector.detectorOfType_context_options_(
                "CIDetectorTypeQRCode",
                None,
                {"CIDetectorAccuracy": "CIDetectorAccuracyHigh"},
            )
        ns_data = NSData.dataWithBytes_length_(image_bytes, len(image_bytes))
        ci_img = CIImage.imageWithData_(ns_data)
        if ci_img is None or _qr_detector is None:
            return []
        features = _qr_detector.featuresInImage_(ci_img)
        results: list[str] = []
        for feat in features or ():
            msg = feat.messageString()
            if msg:
                results.append(str(msg))
        return results
    except Exception:
        return []


def decode_qr_codes_from_qimage(image: QImage) -> list[str]:
    if image.isNull():
        return []
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    buf.close()
    return decode_qr_codes_from_bytes(bytes(ba))


# ----------------------------------------------------------------------
# Keychain-Backed AES-128-CBC + HMAC-SHA256 Encrypted Vault
# ----------------------------------------------------------------------

_cc_lib = None


def _common_crypto():
    global _cc_lib
    if _cc_lib is None:
        lib = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
        lib.CCCrypt.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        lib.CCCrypt.restype = ctypes.c_int32
        _cc_lib = lib
    return _cc_lib


def _aes128_cbc_crypt(encrypt: bool, key16: bytes, iv16: bytes, data: bytes) -> bytes:
    cc = _common_crypto()
    op = 0 if encrypt else 1  # kCCEncrypt=0, kCCDecrypt=1
    out_buf = ctypes.create_string_buffer(len(data) + 32)
    moved = ctypes.c_size_t(0)
    rc = cc.CCCrypt(
        op,
        0,  # kCCAlgorithmAES128
        1,  # kCCOptionPKCS7Padding
        key16,
        16,
        iv16,
        data,
        len(data),
        out_buf,
        len(out_buf),
        ctypes.byref(moved),
    )
    if rc != 0:
        raise TOTPError("Vault encryption/decryption failed.")
    return out_buf.raw[: moved.value]


class TOTPVault:
    """Manages encrypted TOTP secrets on disk with master key in macOS Keychain."""

    def __init__(self, support_dir: Path):
        self.vault_path = support_dir / "totp_vault.bin"
        self.index_path = support_dir / "totp_domains.json"
        self._master_key: bytes | None = None
        self._accounts_cache: list[TOTPAccount] | None = None

    def has_matching_domain_hint(self, host: str) -> bool:
        """Fast Keychain-free check for toolbar badge highlighting."""
        base = registrable_domain(host)
        if not base:
            return False
        if self._accounts_cache is not None:
            return any(a.matches_host(host) for a in self._accounts_cache)
        hints = read_json(self.index_path)
        if not isinstance(hints, list):
            return False
        for item in hints:
            if not isinstance(item, dict):
                continue
            fake = TOTPAccount(
                id="",
                issuer=str(item.get("issuer") or ""),
                account="",
                secret="JBSWY3DP",
                domain=str(item.get("domain") or ""),
            )
            if fake.matches_host(host):
                return True
        return False

    def _get_or_create_master_key(self, *, create_if_missing: bool) -> bytes | None:
        if self._master_key is not None:
            return self._master_key

        proc = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-w",
                "-s",
                _KEYCHAIN_SERVICE,
                "-a",
                _KEYCHAIN_ACCOUNT,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw_hex = proc.stdout.strip()
            try:
                key = bytes.fromhex(raw_hex)
                if len(key) == 32:
                    self._master_key = key
                    return key
            except ValueError:
                pass

        if proc.returncode not in (0, 44):
            err = (proc.stderr or "").strip().lower()
            if "canceled" in err or "denied" in err:
                raise TOTPError("macOS Keychain access was cancelled.")

        if not create_if_missing:
            return None

        new_key = secrets.token_bytes(32)
        hex_key = new_key.hex()
        # Pass command via stdin to `security -i` so the key never appears in process arguments!
        stdin_cmd = (
            f'add-generic-password -U -s "{_KEYCHAIN_SERVICE}" '
            f'-a "{_KEYCHAIN_ACCOUNT}" -w "{hex_key}"\n'
        )
        save_proc = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=stdin_cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if save_proc.returncode != 0:
            raise TOTPError(f"Could not store TOTP master key in macOS Keychain: {save_proc.stderr.strip()}")
        self._master_key = new_key
        return new_key

    def load_accounts(self) -> list[TOTPAccount]:
        if self._accounts_cache is not None:
            return list(self._accounts_cache)
        if not self.vault_path.is_file():
            self._accounts_cache = []
            return []

        raw = self.vault_path.read_bytes()
        if len(raw) < 4 + 16 + 32 + 16 or raw[:4] != _VAULT_MAGIC:
            raise TOTPError("TOTP vault file is corrupted.")

        key = self._get_or_create_master_key(create_if_missing=False)
        if key is None:
            raise TOTPError("TOTP master key was not found in macOS Keychain.")

        aes_key, mac_key = key[:16], key[16:]
        iv = raw[4:20]
        stored_mac = raw[20:52]
        ciphertext = raw[52:]
        expected_mac = hmac.new(mac_key, _VAULT_MAGIC + iv + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(stored_mac, expected_mac):
            raise TOTPError("TOTP vault integrity verification failed.")

        plaintext = _aes128_cbc_crypt(False, aes_key, iv, ciphertext)
        records = json.loads(plaintext.decode("utf-8"))
        accounts: list[TOTPAccount] = []
        if isinstance(records, list):
            for item in records:
                acct = TOTPAccount.from_dict(item)
                if acct is not None:
                    accounts.append(acct)
        self._accounts_cache = accounts
        return list(accounts)

    def save_accounts(self, accounts: list[TOTPAccount]) -> None:
        key = self._get_or_create_master_key(create_if_missing=True)
        assert key is not None
        aes_key, mac_key = key[:16], key[16:]
        iv = os.urandom(16)
        payload = json.dumps([a.to_dict() for a in accounts], ensure_ascii=False).encode("utf-8")
        ciphertext = _aes128_cbc_crypt(True, aes_key, iv, payload)
        mac = hmac.new(mac_key, _VAULT_MAGIC + iv + ciphertext, hashlib.sha256).digest()
        blob = _VAULT_MAGIC + iv + mac + ciphertext

        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.vault_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, self.vault_path)

        hints = [{"issuer": a.issuer, "domain": a.domain} for a in accounts]
        try:
            write_json(self.index_path, hints)
        except OSError:
            pass
        self._accounts_cache = list(accounts)

    def upsert_accounts(self, new_accounts: list[TOTPAccount]) -> int:
        existing = self.load_accounts()
        added = 0
        for cand in new_accounts:
            dup = next(
                (
                    a for a in existing
                    if a.secret == cand.secret and a.account.lower() == cand.account.lower()
                ),
                None,
            )
            if dup is not None:
                if cand.domain and not dup.domain:
                    dup.domain = cand.domain
                if cand.issuer and not dup.issuer:
                    dup.issuer = cand.issuer
            else:
                existing.insert(0, cand)
                added += 1
        self.save_accounts(existing)
        return added


# ----------------------------------------------------------------------
# Smart Webpage OTP Autofill (Single Input + 6-Box Split Digit Inputs)
# ----------------------------------------------------------------------

_AUTOFILL_OTP_JS_TEMPLATE = r"""
(() => {
  const code = __CODE_JSON__;
  const setNativeValue = (el, val) => {
    const proto = Object.getPrototypeOf(el);
    const desc = (proto && Object.getOwnPropertyDescriptor(proto, "value"))
      || Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    if (desc && desc.set) {
      desc.set.call(el, val);
    } else {
      el.value = val;
    }
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new KeyboardEvent("keyup", { bubbles: true, key: val.slice(-1) || "0" }));
  };

  const isVisible = (el) => {
    if (!el || el.disabled || el.readOnly) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) return false;
    const st = window.getComputedStyle(el);
    return st.visibility !== "hidden" && st.display !== "none";
  };

  const allInputs = Array.from(document.querySelectorAll("input")).filter(el => {
    const t = (el.type || "text").toLowerCase();
    return ["text", "tel", "number", "password", "search", ""].includes(t) && isVisible(el);
  });

  // 1. Check for N-box split OTP inputs (maxlength === 1)
  const singleCharInputs = allInputs.filter(el => Number(el.maxLength) === 1);
  if (singleCharInputs.length >= code.length) {
    const boxes = singleCharInputs.slice(0, code.length);
    for (let i = 0; i < code.length; i++) {
      boxes[i].focus();
      setNativeValue(boxes[i], code[i]);
    }
    return "filled_boxes";
  }

  // 2. Currently focused eligible input
  const active = document.activeElement;
  if (active && active.tagName === "INPUT" && allInputs.includes(active) && Number(active.maxLength) !== 1) {
    setNativeValue(active, code);
    return "filled_focused";
  }

  // 3. Best OTP / 2FA input by autocomplete or attribute hints
  const scoreInput = (el) => {
    let score = 0;
    const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
    if (ac.includes("one-time-code")) score += 100;
    const hay = [
      el.name, el.id, el.placeholder,
      el.getAttribute("aria-label"), el.className,
    ].filter(Boolean).join(" ").toLowerCase();
    if (/\b(totp|otp|2fa|mfa|two[-_ ]?factor|verification|authenticator|security[-_ ]?code|passcode|pin|token|code)\b/.test(hay)) {
      score += 50;
    }
    if ((el.getAttribute("inputmode") || "").toLowerCase() === "numeric") score += 20;
    if (Number(el.maxLength) === code.length) score += 25;
    if ((el.type || "").toLowerCase() === "password" && score < 50) score -= 40;
    return score;
  };

  let best = null;
  let bestScore = 0;
  for (const el of allInputs) {
    const s = scoreInput(el);
    if (s > bestScore) {
      bestScore = s;
      best = el;
    }
  }
  if (best && bestScore >= 20) {
    best.focus();
    setNativeValue(best, code);
    return "filled_input";
  }
  return "copied_only";
})();
"""


def autofill_totp_in_view(view, code: str, on_result=None) -> None:
    """Copy TOTP code to clipboard AND autofill into the active QWebEngineView."""
    cb = QApplication.clipboard()
    if cb is not None:
        cb.setText(code)
    if view is None or view.page() is None:
        if callable(on_result):
            on_result("copied_only")
        return
    js = _AUTOFILL_OTP_JS_TEMPLATE.replace("__CODE_JSON__", json.dumps(code))
    try:
        view.page().runJavaScript(js, lambda res: on_result(res or "copied_only") if callable(on_result) else None)
    except Exception:
        if callable(on_result):
            on_result("copied_only")


# ----------------------------------------------------------------------
# Live-Updating TOTP Authenticator Dialog
# ----------------------------------------------------------------------

class _TOTPRowWidget(QFrame):
    """Single Authenticator row displaying live rotating 6-digit code + Autofill/Copy."""

    def __init__(self, account: TOTPAccount, *, matched: bool, colors: dict, on_autofill, on_copy, on_delete, parent=None):
        super().__init__(parent)
        self.setObjectName("TOTPRowCard")
        self.setProperty("matched", "true" if matched else "false")
        self.account = account
        self.colors = colors

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 9, 10, 9)
        lay.setSpacing(10)

        meta_col = QVBoxLayout()
        meta_col.setSpacing(2)

        top_line = QHBoxLayout()
        top_line.setSpacing(6)
        self.title_lbl = QLabel(account.display_title, self)
        self.title_lbl.setObjectName("TOTPRowTitle")
        top_line.addWidget(self.title_lbl)
        if matched:
            badge = QLabel("Current Site", self)
            badge.setObjectName("TOTPMatchBadge")
            top_line.addWidget(badge)
        top_line.addStretch(1)
        meta_col.addLayout(top_line)

        sub_parts = []
        if account.domain:
            sub_parts.append(account.domain)
        sub_parts.append(f"{account.digits}-digit · {account.period}s")
        self.sub_lbl = QLabel(" · ".join(sub_parts), self)
        self.sub_lbl.setObjectName("TOTPMuted")
        meta_col.addWidget(self.sub_lbl)

        code_row = QHBoxLayout()
        code_row.setSpacing(8)
        self.code_lbl = QLabel("--- ---", self)
        self.code_lbl.setObjectName("TOTPCodeDigits")
        self.sec_lbl = QLabel("", self)
        self.sec_lbl.setObjectName("TOTPMuted")
        self.progress = QProgressBar(self)
        self.progress.setObjectName("TOTPCountdown")
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedSize(56, 5)
        code_row.addWidget(self.code_lbl)
        code_row.addWidget(self.progress)
        code_row.addWidget(self.sec_lbl)
        code_row.addStretch(1)
        meta_col.addLayout(code_row)

        lay.addLayout(meta_col, 1)

        btn_col = QHBoxLayout()
        btn_col.setSpacing(5)
        self.fill_btn = QPushButton("Autofill", self)
        self.fill_btn.setProperty("role", "totp_primary")
        self.fill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fill_btn.setToolTip("Fill code directly into active webpage & copy to clipboard")
        self.fill_btn.clicked.connect(lambda: on_autofill(self.account))

        self.copy_btn = QPushButton("Copy", self)
        self.copy_btn.setProperty("role", "totp_pill")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.clicked.connect(lambda: on_copy(self.account))

        self.del_btn = QPushButton("×", self)
        self.del_btn.setProperty("role", "totp_icon")
        self.del_btn.setFixedSize(24, 24)
        self.del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.del_btn.setToolTip("Remove this authenticator key")
        self.del_btn.clicked.connect(lambda: on_delete(self.account))

        btn_col.addWidget(self.fill_btn)
        btn_col.addWidget(self.copy_btn)
        btn_col.addWidget(self.del_btn)
        lay.addLayout(btn_col)

        self.refresh_tick()

    def refresh_tick(self) -> None:
        code, rem = compute_totp(self.account)
        self.code_lbl.setText(format_totp_code(code))
        self.sec_lbl.setText(f"{int(rem) + 1}s")
        pct = int((rem / max(1, self.account.period)) * 1000)
        self.progress.setValue(max(0, min(1000, pct)))
        expiring = rem <= 5.0
        self.code_lbl.setProperty("expiring", "true" if expiring else "false")
        self.code_lbl.style().unpolish(self.code_lbl)
        self.code_lbl.style().polish(self.code_lbl)


class TOTPAuthenticatorDialog(QDialog):
    """Built-in Google Authenticator compatible rotary key manager & 1-click autofiller."""

    def __init__(
        self,
        app,
        vault: TOTPVault,
        *,
        current_host: str = "",
        active_view=None,
        on_vault_changed=None,
        parent=None,
    ):
        super().__init__(parent)
        self.app = app
        self.vault = vault
        self._current_host = (current_host or "").strip().lower()
        self._current_domain = registrable_domain(self._current_host)
        self._active_view = active_view
        self._on_vault_changed = on_vault_changed
        self._accounts: list[TOTPAccount] = []
        self._row_widgets: list[_TOTPRowWidget] = []

        self.setWindowTitle("2FA Authenticator (TOTP Rotary Keys)")
        self.setModal(True)
        self.setMinimumSize(500, 440)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(250)
        self._tick_timer.timeout.connect(self._on_tick)

        self._build_ui()
        self._apply_theme()
        self._reload_accounts()
        self._tick_timer.start()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("2FA Authenticator", self)
        title.setObjectName("TOTPDlgTitle")
        sub = QLabel(
            "Compatible with Google Authenticator rotary keys · Encrypted in macOS Keychain",
            self,
        )
        sub.setObjectName("TOTPMuted")
        title_col.addWidget(title)
        title_col.addWidget(sub)
        header.addLayout(title_col, 1)
        root.addLayout(header)

        # Quick action toolbar: Scan QR on Page | Import QR Image | + Add Key
        actions = QHBoxLayout()
        actions.setSpacing(6)

        self.scan_page_btn = QPushButton("Scan QR on Page", self)
        self.scan_page_btn.setProperty("role", "totp_pill")
        self.scan_page_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scan_page_btn.setEnabled(self._active_view is not None)
        self.scan_page_btn.setToolTip("Scan a 2FA setup QR code directly from the current browser tab")
        self.scan_page_btn.clicked.connect(self._scan_qr_from_active_page)

        self.import_qr_btn = QPushButton("Import QR Image…", self)
        self.import_qr_btn.setProperty("role", "totp_pill")
        self.import_qr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.import_qr_btn.setToolTip(
            "Import a QR screenshot — supports standard 2FA QRs AND Google Authenticator 'Export accounts' QRs"
        )
        self.import_qr_btn.clicked.connect(self._import_qr_from_file)

        self.toggle_add_btn = QPushButton("+ Enter Secret Key", self)
        self.toggle_add_btn.setProperty("role", "totp_primary")
        self.toggle_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_add_btn.clicked.connect(self._toggle_add_form)

        actions.addWidget(self.scan_page_btn)
        actions.addWidget(self.import_qr_btn)
        actions.addStretch(1)
        actions.addWidget(self.toggle_add_btn)
        root.addLayout(actions)

        # Collapsible Add Key Form
        self.add_frame = QFrame(self)
        self.add_frame.setObjectName("TOTPAddCard")
        add_lay = QVBoxLayout(self.add_frame)
        add_lay.setContentsMargins(12, 10, 12, 10)
        add_lay.setSpacing(8)

        self.secret_input = QLineEdit(self.add_frame)
        self.secret_input.setPlaceholderText(
            "Paste Base32 rotary secret key (e.g. JBSW Y3DP…) or otpauth:// URI"
        )
        add_lay.addWidget(self.secret_input)

        meta_inputs = QHBoxLayout()
        meta_inputs.setSpacing(6)
        self.issuer_input = QLineEdit(self.add_frame)
        self.issuer_input.setPlaceholderText("Service (e.g. GitHub, Google)")
        if self._current_domain:
            self.issuer_input.setText(self._current_domain.split(".", 1)[0].capitalize())
        self.account_input = QLineEdit(self.add_frame)
        self.account_input.setPlaceholderText("Account / email (optional)")
        self.domain_input = QLineEdit(self.add_frame)
        self.domain_input.setPlaceholderText("Website domain (e.g. github.com)")
        if self._current_domain:
            self.domain_input.setText(self._current_domain)
        meta_inputs.addWidget(self.issuer_input, 1)
        meta_inputs.addWidget(self.account_input, 1)
        meta_inputs.addWidget(self.domain_input, 1)
        add_lay.addLayout(meta_inputs)

        add_btns = QHBoxLayout()
        add_btns.addStretch(1)
        cancel_add = QPushButton("Cancel", self.add_frame)
        cancel_add.setProperty("role", "totp_pill")
        cancel_add.clicked.connect(self.add_frame.hide)
        save_add = QPushButton("Save Key", self.add_frame)
        save_add.setProperty("role", "totp_primary")
        save_add.clicked.connect(self._save_manual_key)
        add_btns.addWidget(cancel_add)
        add_btns.addWidget(save_add)
        add_lay.addLayout(add_btns)
        self.add_frame.hide()
        root.addWidget(self.add_frame)

        # Search filter
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Filter saved authenticator accounts…")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._rebuild_rows)
        root.addWidget(self.search_input)

        # Scrollable Accounts List
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("TOTPScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.list_host = QWidget(self.scroll)
        self.list_host.setObjectName("TOTPListHost")
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(8)
        self.scroll.setWidget(self.list_host)
        root.addWidget(self.scroll, 1)

        # Status Bar + Close
        footer = QHBoxLayout()
        self.status_lbl = QLabel("", self)
        self.status_lbl.setObjectName("TOTPMuted")
        self.status_lbl.setWordWrap(True)
        close_btn = QPushButton("Done", self)
        close_btn.setProperty("role", "totp_pill")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(self.status_lbl, 1)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def _apply_theme(self) -> None:
        c = self.app.colors
        self.setStyleSheet(f"""
            QDialog, #TOTPListHost {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #TOTPScroll {{
                background: transparent;
                border: none;
            }}
            #TOTPDlgTitle {{
                font-size: 16px;
                font-weight: 700;
                color: {c["text"]};
            }}
            #TOTPMuted {{
                font-size: 11px;
                color: {c["muted"]};
                background: transparent;
            }}
            #TOTPRowCard, #TOTPAddCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 9px;
            }}
            #TOTPRowCard[matched="true"] {{
                border: 1.5px solid {c["accent"]};
            }}
            #TOTPRowTitle {{
                font-size: 13px;
                font-weight: 600;
                color: {c["text"]};
                background: transparent;
            }}
            #TOTPMatchBadge {{
                font-size: 10px;
                font-weight: 700;
                color: {c["selected_text"]};
                background: {c["accent"]};
                border-radius: 5px;
                padding: 1px 6px;
            }}
            #TOTPCodeDigits {{
                font-family: Menlo, Monaco, "SF Mono", monospace;
                font-size: 20px;
                font-weight: 700;
                letter-spacing: 1px;
                color: {c["accent"]};
                background: transparent;
            }}
            #TOTPCodeDigits[expiring="true"] {{
                color: #E67E22;
            }}
            #TOTPCountdown {{
                background: {c["line"]};
                border: none;
                border-radius: 2px;
            }}
            #TOTPCountdown::chunk {{
                background: {c["accent"]};
                border-radius: 2px;
            }}
            QLineEdit {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                padding: 5px 8px;
                font-size: 12px;
            }}
            QLineEdit:focus {{
                border-color: {c["accent"]};
            }}
            QPushButton[role="totp_pill"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 5px 11px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="totp_pill"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="totp_primary"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: 1px solid {c["accent"]};
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="totp_primary"]:hover {{
                background: {c["accent_hover"]};
            }}
            QPushButton[role="totp_icon"] {{
                background: transparent;
                color: {c["muted"]};
                border: none;
                border-radius: 5px;
                font-size: 15px;
                font-weight: 600;
            }}
            QPushButton[role="totp_icon"]:hover {{
                background: #E05A5A;
                color: #FFFFFF;
            }}
        """)

    def _reload_accounts(self) -> None:
        try:
            self._accounts = self.vault.load_accounts()
        except TOTPError as exc:
            self._accounts = []
            self.status_lbl.setText(str(exc))
        if not self._accounts:
            self.add_frame.show()
        self.search_input.setVisible(len(self._accounts) > 2)
        self._rebuild_rows()

    def _rebuild_rows(self) -> None:
        self._row_widgets.clear()
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        query = self.search_input.text().strip().lower()
        ordered = sorted(
            self._accounts,
            key=lambda a: (0 if a.matches_host(self._current_host) else 1, a.display_title.lower()),
        )
        shown = 0
        for acct in ordered:
            if query:
                hay = f"{acct.issuer} {acct.account} {acct.domain}".lower()
                if query not in hay:
                    continue
            matched = acct.matches_host(self._current_host)
            row = _TOTPRowWidget(
                acct,
                matched=matched,
                colors=self.app.colors,
                on_autofill=self._handle_autofill,
                on_copy=self._handle_copy,
                on_delete=self._handle_delete,
                parent=self.list_host,
            )
            self.list_layout.addWidget(row)
            self._row_widgets.append(row)
            shown += 1

        if shown == 0:
            empty = QLabel(
                "No rotary authenticator keys saved yet.\n"
                "Scan a 2FA QR on the webpage, import a Google Authenticator export QR image, "
                "or paste a Base32 secret key above.",
                self.list_host,
            )
            empty.setObjectName("TOTPMuted")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setWordWrap(True)
            empty.setContentsMargins(20, 28, 20, 28)
            self.list_layout.addWidget(empty)
        self.list_layout.addStretch(1)

    def _on_tick(self) -> None:
        for row in self._row_widgets:
            row.refresh_tick()

    def _toggle_add_form(self) -> None:
        vis = not self.add_frame.isVisible()
        self.add_frame.setVisible(vis)
        if vis:
            self.secret_input.setFocus()

    def _save_manual_key(self) -> None:
        raw = self.secret_input.text().strip()
        if not raw:
            self.status_lbl.setText("Enter a Base32 secret key or otpauth:// URI first.")
            return
        try:
            if raw.lower().startswith(("otpauth://", "otpauth-migration://")):
                new_accts = parse_otpauth_uri(raw, fallback_domain=self.domain_input.text().strip())
            else:
                secret = normalize_base32_secret(raw)
                issuer = self.issuer_input.text().strip() or self._current_domain or "Authenticator"
                account = self.account_input.text().strip()
                domain = registrable_domain(self.domain_input.text().strip()) or _infer_domain_from_issuer(issuer, self._current_domain)
                new_accts = [
                    TOTPAccount(
                        id=secrets.token_hex(8),
                        issuer=issuer,
                        account=account,
                        secret=secret,
                        domain=domain,
                    )
                ]
            added = self.vault.upsert_accounts(new_accts)
        except TOTPError as exc:
            self.status_lbl.setText(str(exc))
            return

        self.secret_input.clear()
        self.account_input.clear()
        self.add_frame.hide()
        self._reload_accounts()
        if callable(self._on_vault_changed):
            self._on_vault_changed()
        self.status_lbl.setText(f"Saved {max(1, added)} authenticator key(s).")

    def _import_decoded_qr_strings(self, payloads: list[str], source_label: str) -> None:
        imported: list[TOTPAccount] = []
        for text in payloads:
            t = text.strip()
            if t.lower().startswith(("otpauth://", "otpauth-migration://")):
                imported.extend(parse_otpauth_uri(t, fallback_domain=self._current_domain))
        if not imported:
            self.status_lbl.setText(f"No 2FA otpauth:// QR code was found in {source_label}.")
            return
        added = self.vault.upsert_accounts(imported)
        self.add_frame.hide()
        self._reload_accounts()
        if callable(self._on_vault_changed):
            self._on_vault_changed()
        self.status_lbl.setText(f"Imported {len(imported)} key(s) ({added} new) from {source_label}.")

    def _scan_qr_from_active_page(self) -> None:
        if self._active_view is None:
            self.status_lbl.setText("No active webpage to scan.")
            return
        pix = self._active_view.grab()
        payloads = decode_qr_codes_from_qimage(pix.toImage())
        try:
            self._import_decoded_qr_strings(payloads, "current webpage")
        except TOTPError as exc:
            self.status_lbl.setText(str(exc))

    def _import_qr_from_file(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select 2FA or Google Authenticator Export QR Image",
            str(Path.home() / "Desktop"),
            "Images (*.png *.jpg *.jpeg *.heic *.webp *.tiff *.bmp);;All Files (*)",
        )
        if not file_path:
            return
        try:
            raw_bytes = Path(file_path).read_bytes()
            payloads = decode_qr_codes_from_bytes(raw_bytes)
            self._import_decoded_qr_strings(payloads, Path(file_path).name)
        except (OSError, TOTPError) as exc:
            self.status_lbl.setText(str(exc))

    def _handle_copy(self, acct: TOTPAccount) -> None:
        code, _ = compute_totp(acct)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(code)
        self.status_lbl.setText(f"Copied {code} ({acct.display_title}) to clipboard.")

    def _handle_autofill(self, acct: TOTPAccount) -> None:
        code, _ = compute_totp(acct)

        def _done(mode: str):
            if mode.startswith("filled"):
                self.accept()
            else:
                self.status_lbl.setText(f"Copied {code} — click the 2FA box on the page and press ⌘V.")

        autofill_totp_in_view(self._active_view, code, on_result=_done)

    def _handle_delete(self, acct: TOTPAccount) -> None:
        ans = QMessageBox.question(
            self,
            "Remove Authenticator Key",
            f"Remove the 2FA rotary key for '{acct.display_title}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        remaining = [a for a in self._accounts if a.id != acct.id]
        try:
            self.vault.save_accounts(remaining)
        except TOTPError as exc:
            self.status_lbl.setText(str(exc))
            return
        self._reload_accounts()
        if callable(self._on_vault_changed):
            self._on_vault_changed()
        self.status_lbl.setText(f"Removed {acct.display_title}.")

    def closeEvent(self, event) -> None:
        self._tick_timer.stop()
        super().closeEvent(event)
