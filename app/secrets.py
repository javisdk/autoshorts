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
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

ENC_PREFIX = "enc:v1:"
ENC_V2_PREFIX = "enc:v2:"
# Static domain-separated salt for passphrase-derived enc:v2: Fernet keys (kept fixed for compatibility).
_PBKDF2_SALT = b"autoshorts:fernet:v2"
_PBKDF2_ITERATIONS = 600_000
_v2_key_cache: dict[bytes, bytes] = {}
_v2_key_lock = threading.Lock()
KEY_FILENAME = ".secret.key"
SECRET_SETTING_KEYS = ("youtube_client_secret", "tiktok_client_secret", "meta_app_secret")
SECRET_ACCOUNT_FIELDS = ("access_token", "refresh_token")

_SECRET_KEY_NAMES = (
    r"(?:access_token|refresh_token|fb_exchange_token|client_secret|app_secret|id_token|"
    r"autoshorts_master_key)"
)
_REDACT_TOKEN_RE = re.compile(
    r"(?i)"
    r"(?P<enc>enc:v[12]:)[A-Za-z0-9_\-=]+"
    r"|(?<![A-Za-z0-9_])(?P<auth>authorization(?:\\?[\"'])?[ \t]*(?:[:=]|%3D)[ \t]*)"
    r"|(?<![A-Za-z0-9_])(?P<kv>" + _SECRET_KEY_NAMES + r"(?:\\?[\"'])?[ \t]*(?:[:=]|%3D)[ \t]*)"
    r"|(?<![A-Za-z0-9_])(?P<bearer>bearer[ \t]+)"
    r"|(?<![A-Za-z0-9_])(?P<code>code(?:=|%3D))"
)
_AUTH_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9._-]*)[ \t]+")
_RAW_VALUE_RE = re.compile(r"[^\"'&\s,}\]]+")
_KV_PARAM_RAW_VALUE_RE = re.compile(r"[^\"\s,}\]]+")
_BEARER_VALUE_RE = re.compile(r"[^\s\"'&,}\]]+")
_KV_PARAM_KEY_RE = re.compile(r"[A-Za-z0-9_.-]+[ \t]*=[ \t]*")
_COMMA_SEP_RE = re.compile(r"[ \t]*,[ \t]*")
_SPACE_SEP_RE = re.compile(r"[ \t]+")
_REDACTED_TOKEN = "[REDACTED]"
_REDACTED_DELIMS = frozenset(",&;}]")


def _is_redacted_at(text: str, pos: int) -> bool:
    if not text.startswith(_REDACTED_TOKEN, pos):
        return False
    end = pos + len(_REDACTED_TOKEN)
    return end == len(text) or text[end].isspace() or text[end] in _REDACTED_DELIMS


def _match_value_end(text: str, pos: int, regex: re.Pattern[str]) -> int:
    if text.startswith(_REDACTED_TOKEN, pos):
        cur = pos + len(_REDACTED_TOKEN)
        q = _opening_quote(text, cur)
        if q is not None:
            after_q = cur + len(q)
            if after_q == len(text) or text[after_q].isspace() or text[after_q] in _REDACTED_DELIMS or text[after_q] == ":":
                return cur
            return _scan_quoted(text, cur, q)
        m = regex.match(text, cur)
        return m.end() if m else cur
    m = regex.match(text, pos)
    return m.end() if m else pos


def _opening_quote(text: str, pos: int) -> str | None:
    if text.startswith('\\"', pos):
        return '\\"'
    if text.startswith("\\'", pos):
        return "\\'"
    if pos < len(text) and text[pos] in ('"', "'"):
        return text[pos]
    return None


def _scan_quoted(text: str, pos: int, quote: str) -> int:
    """Linear O(n) scanner returning the end index of a quoted value (handles escapes & unclosed quotes)."""
    n = len(text)
    escaped = len(quote) == 2
    qchar = quote[-1]
    i = pos + len(quote)
    while i < n:
        ch = text[i]
        if ch in ("\r", "\n"):
            return i  # unclosed quote: redact through end of line
        if ch == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            run = j - i
            if j < n and text[j] == qchar:
                if escaped:
                    # Double-encoded JSON: closing \" has 1, 5, 9... backslashes; escaped \" has 3, 7...
                    if run % 4 == 1:
                        return j + 1
                else:
                    # Standard quoted string: even run leaves quote unescaped (closing).
                    if run % 2 == 0:
                        return j + 1
                i = j + 1
                continue
            i = j
            continue
        if not escaped and ch == qchar:
            return i + 1
        i += 1
    return n  # unclosed quote: redact through end of string


def _consume_kv_params(text: str, pos: int) -> int:
    """Consume comma- or space-separated key=value auth parameters (e.g. Digest, AWS4-HMAC-SHA256) in O(n)."""
    n = len(text)
    end = pos
    while pos < n:
        if _is_redacted_at(text, pos):
            vpos = pos + len(_REDACTED_TOKEN)
        else:
            km = _KV_PARAM_KEY_RE.match(text, pos)
            if not km:
                break
            vpos = km.end()
            q = _opening_quote(text, vpos)
            if q is not None:
                vpos = _scan_quoted(text, vpos, q)
            elif _is_redacted_at(text, vpos):
                vpos += len(_REDACTED_TOKEN)
            else:
                vpos = _match_value_end(text, vpos, _KV_PARAM_RAW_VALUE_RE)
        end = vpos
        cm = _COMMA_SEP_RE.match(text, vpos)
        if cm:
            pos = cm.end()
            continue
        sm = _SPACE_SEP_RE.match(text, vpos)
        if sm and _KV_PARAM_KEY_RE.match(text, sm.end()):
            pos = sm.end()
            continue
        break
    return end


def _extend_kv_params(text: str, end: int) -> int:
    """Extend a consumed auth value through any trailing comma- or space-separated key=value params."""
    cm = _COMMA_SEP_RE.match(text, end)
    if cm and (_KV_PARAM_KEY_RE.match(text, cm.end()) or _is_redacted_at(text, cm.end())):
        kv_end = _consume_kv_params(text, cm.end())
        if kv_end > cm.end():
            return kv_end
    sm = _SPACE_SEP_RE.match(text, end)
    if sm and _KV_PARAM_KEY_RE.match(text, sm.end()):
        kv_end = _consume_kv_params(text, sm.end())
        if kv_end > sm.end():
            return kv_end
    return end


def _consume_auth_value(text: str, pos: int) -> tuple[str, int]:
    """Redact credential value after an Authorization: label safely in linear time."""
    n = len(text)
    if pos >= n:
        return "", pos
    q = _opening_quote(text, pos)
    if q is not None:
        return f"{q}[REDACTED]{q}", _extend_kv_params(text, _scan_quoted(text, pos, q))
    if _is_redacted_at(text, pos):
        return _REDACTED_TOKEN, _extend_kv_params(text, pos + len(_REDACTED_TOKEN))
    if _KV_PARAM_KEY_RE.match(text, pos):
        end = _consume_kv_params(text, pos)
        if end > pos:
            return "[REDACTED]", end
    sm = _AUTH_SCHEME_RE.match(text, pos)
    if sm:
        scheme = sm.group(1)
        after = sm.end()
        if after >= n or text[after] in ("\r", "\n"):
            return text[pos:after], after
        q2 = _opening_quote(text, after)
        if q2 is not None:
            return f"{scheme} {q2}[REDACTED]{q2}", _extend_kv_params(text, _scan_quoted(text, after, q2))
        if _is_redacted_at(text, after):
            return f"{scheme} {_REDACTED_TOKEN}", _extend_kv_params(text, after + len(_REDACTED_TOKEN))
        if scheme.lower() in ("digest", "aws4-hmac-sha256") or _KV_PARAM_KEY_RE.match(text, after):
            end = _consume_kv_params(text, after)
            if end > after:
                return f"{scheme} [REDACTED]", end
        vend = _match_value_end(text, after, _RAW_VALUE_RE)
        if vend > after:
            return f"{scheme} [REDACTED]", _extend_kv_params(text, vend)
        return text[pos:after], after
    vend = _match_value_end(text, pos, _RAW_VALUE_RE)
    if vend > pos:
        return "[REDACTED]", _extend_kv_params(text, vend)
    return "", pos


def _consume_kv_value(text: str, pos: int) -> tuple[str, int]:
    q = _opening_quote(text, pos)
    if q is not None:
        return f"{q}[REDACTED]{q}", _scan_quoted(text, pos, q)
    if _is_redacted_at(text, pos):
        return _REDACTED_TOKEN, pos + len(_REDACTED_TOKEN)
    vend = _match_value_end(text, pos, _RAW_VALUE_RE)
    if vend > pos:
        return "[REDACTED]", vend
    return "", pos


class SecretError(RuntimeError):
    """Raised when the encryption key is invalid or stored secrets cannot be decrypted."""


def key_path(data_dir: Path) -> Path:
    return Path(data_dir) / KEY_FILENAME


def key_source() -> str:
    return "env" if os.environ.get("AUTOSHORTS_MASTER_KEY", "").strip() else "file"


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and (value.startswith(ENC_PREFIX) or value.startswith(ENC_V2_PREFIX))


def redact(text: str) -> str:
    """Mask accidental secret or token substrings in O(n) time before writing to logs."""
    src = str(text)
    if not src:
        return src
    parts: list[str] = []
    pos = 0
    n = len(src)
    while pos < n:
        match = _REDACT_TOKEN_RE.search(src, pos)
        if not match:
            parts.append(src[pos:])
            break
        parts.append(src[pos:match.start()])
        if match.group("enc") is not None:
            parts.append(match.group("enc"))
            parts.append("[REDACTED]")
            pos = match.end()
        elif match.group("auth") is not None:
            parts.append(match.group("auth"))
            repl, pos = _consume_auth_value(src, match.end())
            parts.append(repl)
        elif match.group("kv") is not None:
            parts.append(match.group("kv"))
            repl, pos = _consume_kv_value(src, match.end())
            parts.append(repl)
        elif match.group("bearer") is not None:
            parts.append(match.group("bearer"))
            vpos = match.end()
            q = _opening_quote(src, vpos)
            if q is not None:
                parts.append(f"{q}[REDACTED]{q}")
                pos = _scan_quoted(src, vpos, q)
            elif _is_redacted_at(src, vpos):
                parts.append(_REDACTED_TOKEN)
                pos = vpos + len(_REDACTED_TOKEN)
            else:
                vend = _match_value_end(src, vpos, _BEARER_VALUE_RE)
                if vend > vpos:
                    parts.append("[REDACTED]")
                    pos = vend
                else:
                    pos = vpos
        else:  # code= / code%3D
            parts.append(match.group("code"))
            repl, pos = _consume_kv_value(src, match.end())
            parts.append(repl)
    return "".join(parts)


def _is_raw_fernet_key(candidate: bytes) -> bool:
    try:
        Fernet(candidate)
        return True
    except Exception:
        return False


def _derive_fernet_key(raw: str) -> bytes:
    """Accept a valid Fernet key directly, or derive a legacy v1 key via SHA-256."""
    candidate = raw.strip().encode("utf-8")
    if _is_raw_fernet_key(candidate):
        return candidate
    digest = hashlib.sha256(candidate).digest()
    return base64.urlsafe_b64encode(digest)


def _derive_fernet_key_v2(raw: str) -> bytes:
    """Derive a v2 Fernet key from an arbitrary passphrase using PBKDF2-HMAC-SHA256 (thread-safe cache)."""
    candidate = raw.strip().encode("utf-8")
    with _v2_key_lock:
        cached = _v2_key_cache.get(candidate)
        if cached is not None:
            return cached
    digest = hashlib.pbkdf2_hmac("sha256", candidate, _PBKDF2_SALT, _PBKDF2_ITERATIONS, dklen=32)
    key = base64.urlsafe_b64encode(digest)
    with _v2_key_lock:
        if len(_v2_key_cache) >= 8:
            _v2_key_cache.clear()
        _v2_key_cache[candidate] = key
    return key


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
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return raw


def _write_key_file(path: Path, key: bytes) -> bytes:
    """Create the key file atomically with strict 0600 permissions without overwriting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_key_file(path)
    try:
        if hasattr(os, "fchmod"):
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
    """Encrypt a non-empty string with Fernet (``enc:v1:`` for raw Fernet keys, ``enc:v2:`` for passphrases)."""
    if value is None or value == "":
        return value
    text = str(value)
    if is_encrypted(text):
        return text
    env_raw = os.environ.get("AUTOSHORTS_MASTER_KEY", "").strip()
    if env_raw and not _is_raw_fernet_key(env_raw.encode("utf-8")):
        token = Fernet(_derive_fernet_key_v2(env_raw)).encrypt(text.encode("utf-8")).decode("ascii")
        return f"{ENC_V2_PREFIX}{token}"
    token = _fernet(data_dir, create=True).encrypt(text.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt(value: str | None, data_dir: Path) -> str | None:
    """Decrypt an ``enc:v1:`` or ``enc:v2:`` value. Returns legacy plaintext unchanged for migration."""
    if value is None or value == "":
        return value
    text = str(value)
    if not is_encrypted(text):
        return text
    is_v2 = text.startswith(ENC_V2_PREFIX)
    prefix = ENC_V2_PREFIX if is_v2 else ENC_PREFIX
    try:
        token = text[len(prefix):].encode("ascii")
        if is_v2:
            env_raw = os.environ.get("AUTOSHORTS_MASTER_KEY", "").strip()
            if not env_raw:
                raise SecretError(
                    "Stored enc:v2 secret requires AUTOSHORTS_MASTER_KEY passphrase to decrypt."
                )
            key = _derive_fernet_key_v2(env_raw)
            return Fernet(key).decrypt(token).decode("utf-8")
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
    present = (not path.is_symlink()) and path.is_file()
    mode_ok = None
    if present:
        try:
            mode_ok = (path.stat().st_mode & 0o777) == 0o600
        except OSError:
            mode_ok = False
    return {
        "enabled": True,
        "algorithm": "fernet",
        "key_source": key_source(),
        "key_file_present": present,
        "key_file_mode_ok": mode_ok,
    }
