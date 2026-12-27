"""Authenticated encryption at rest for OAuth secrets and account tokens.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from ``cryptography``.
Key source priority:
  1. ``AUTOSHORTS_MASTER_KEY`` environment variable (Fernet key or passphrase).
  2. Auto-generated key stored in ``<AUTOSHORTS_DATA>/.secret.key`` (mode ``0600``).
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

ENC_PREFIX = "enc:v1:"
KEY_FILENAME = ".secret.key"
SECRET_SETTING_KEYS = ("youtube_client_secret", "tiktok_client_secret", "meta_app_secret")
SECRET_ACCOUNT_FIELDS = ("access_token", "refresh_token")

_REDACT_PATTERNS = (
    re.compile(r"enc:v1:[A-Za-z0-9_\-=]+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=%]+"),
    re.compile(r"(?i)(authorization(?:\\?[\"'])?\s*(?:[:=]|%3D)\s*(?:\\?[\"'])?(?:bearer|oauth)\s+)[A-Za-z0-9._\-~+/=%]+"),
    re.compile(
        r"(?i)((?:access_token|refresh_token|fb_exchange_token|client_secret|app_secret|id_token|authorization)"
        r"(?:\\?[\"'])?\s*(?:[:=]|%3D)\s*(?:\\?[\"'])?)[^\"'&\s,}\\]+",
    ),
)


class SecretError(RuntimeError):
    """Raised when the encryption key is invalid or stored secrets cannot be decrypted."""


def key_path(data_dir: Path) -> Path:
    return Path(data_dir) / KEY_FILENAME


def key_source() -> str:
    return "env" if os.environ.get("AUTOSHORTS_MASTER_KEY", "").strip() else "file"


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def redact(text: str) -> str:
    """Mask accidental secret or token substrings before writing to logs."""
    out = str(text)
    out = _REDACT_PATTERNS[0].sub("enc:v1:[REDACTED]", out)
    out = _REDACT_PATTERNS[1].sub(r"\1[REDACTED]", out)
    out = _REDACT_PATTERNS[2].sub(r"\1[REDACTED]", out)
    out = _REDACT_PATTERNS[3].sub(r"\1[REDACTED]", out)
    return out


def _derive_fernet_key(raw: str) -> bytes:
    """Accept a valid Fernet key directly, or derive one from an arbitrary passphrase."""
    candidate = raw.strip().encode("utf-8")
    try:
        Fernet(candidate)
        return candidate
    except Exception:
        digest = hashlib.sha256(candidate).digest()
        return base64.urlsafe_b64encode(digest)


def _read_key_file(path: Path) -> bytes:
    if path.is_symlink():
        raise SecretError(f"Stored key file {KEY_FILENAME} must not be a symlink.")
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read().strip()
        Fernet(raw)
    except SecretError:
        raise
    except Exception as exc:
        raise SecretError(
            f"Stored key file {KEY_FILENAME} is unreadable or invalid. "
            "Restore it or set AUTOSHORTS_MASTER_KEY."
        ) from exc
    os.chmod(path, 0o600)
    return raw


def _write_key_file(path: Path, key: bytes) -> bytes:
    """Create the key file atomically with strict 0600 permissions without overwriting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_key_file(path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return key


def load_key(data_dir: Path, create: bool = True) -> bytes:
    """Resolve the active Fernet key from env or ``<data_dir>/.secret.key``."""
    env_raw = os.environ.get("AUTOSHORTS_MASTER_KEY", "").strip()
    if env_raw:
        return _derive_fernet_key(env_raw)

    path = key_path(data_dir)
    if path.is_symlink():
        raise SecretError(f"Stored key file {KEY_FILENAME} must not be a symlink.")
    if path.is_file():
        return _read_key_file(path)

    if not create:
        raise SecretError(
            f"Missing encryption key ({KEY_FILENAME}). Restore the key file or set AUTOSHORTS_MASTER_KEY."
        )

    key = Fernet.generate_key()
    return _write_key_file(path, key)


def ensure_key(data_dir: Path) -> None:
    """Ensure an encryption key exists and is valid (called during db.init)."""
    load_key(data_dir, create=True)


def _fernet(data_dir: Path, create: bool = True) -> Fernet:
    return Fernet(load_key(data_dir, create=create))


def encrypt(value: str | None, data_dir: Path) -> str | None:
    """Encrypt a non-empty string with Fernet, prefixed with ``enc:v1:``."""
    if value is None or value == "":
        return value
    text = str(value)
    if is_encrypted(text):
        return text
    token = _fernet(data_dir, create=True).encrypt(text.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt(value: str | None, data_dir: Path) -> str | None:
    """Decrypt an ``enc:v1:`` value. Returns legacy plaintext unchanged for migration."""
    if value is None or value == "":
        return value
    text = str(value)
    if not is_encrypted(text):
        return text
    token = text[len(ENC_PREFIX):].encode("ascii")
    try:
        return _fernet(data_dir, create=False).decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise SecretError(
            "Could not decrypt stored secret. Verify AUTOSHORTS_MASTER_KEY matches the key used to "
            f"encrypt the database, or restore {KEY_FILENAME}."
        ) from exc
    except SecretError:
        raise
    except Exception as exc:
        raise SecretError(
            f"Failed to decrypt stored secret. Verify AUTOSHORTS_MASTER_KEY or {KEY_FILENAME}."
        ) from exc


def status(data_dir: Path) -> dict:
    """Return non-sensitive encryption status suitable for API/UI display."""
    path = key_path(data_dir)
    present = path.is_file()
    mode_ok = None
    if present:
        mode_ok = (path.stat().st_mode & 0o777) == 0o600
    return {
        "enabled": True,
        "algorithm": "fernet",
        "key_source": key_source(),
        "key_file_present": present,
        "key_file_mode_ok": mode_ok,
    }
