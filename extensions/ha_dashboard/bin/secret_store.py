#!/usr/bin/env python3
"""Device-bound token encryption (Encrypt-then-MAC) using /proc/usid and /var/local keyfile."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
from typing import Optional, Tuple

PREFIX = "enc:v1:"
USID_PATH = "/proc/usid"
LOCAL_KEY_PATH = "/var/local/ha_dashboard.key"
PBKDF2_ITERS = 50_000
SALT_LEN = 16
NONCE_LEN = 16
MAC_LEN = 32

logger = logging.getLogger("ha_dashboard.secret_store")


class SecretDecryptError(ValueError):
    """Raised when an encrypted token cannot be decrypted or authenticated."""


def is_encrypted(value: str) -> bool:
    return str(value or "").strip().startswith(PREFIX)


def read_full_usid(usid_path: Optional[str] = None) -> str:
    """Return full normalized Kindle serial from /proc/usid, or '' if unavailable."""
    if usid_path is None:
        usid_path = USID_PATH
    try:
        if usid_path and os.path.isfile(usid_path):
            with open(usid_path, "r", encoding="ascii", errors="ignore") as fh:
                raw = "".join(ch for ch in fh.read().strip() if ch.isalnum()).upper()
            if len(raw) >= 12:
                return raw
    except OSError as exc:
        logger.warning("Failed to read USID from %s: %s", usid_path, exc)
    return ""


def get_or_create_local_key(key_path: Optional[str] = None, create: bool = True) -> bytes:
    """Read 32-byte key from /var/local, creating it with mode 0600 on first Kindle boot."""
    if key_path is None:
        key_path = LOCAL_KEY_PATH
    if not key_path:
        return b""
    try:
        if os.path.isfile(key_path):
            with open(key_path, "rb") as fh:
                data = fh.read()
            if len(data) >= 32:
                return data[:32]
    except OSError as exc:
        logger.warning("Failed to read local keyfile %s: %s", key_path, exc)
        return b""

    if not create:
        return b""

    parent = os.path.dirname(key_path)
    if not parent or not os.path.isdir(parent) or not os.access(parent, os.W_OK):
        return b""

    raw_key = os.urandom(32)
    tmp_path = f"{key_path}.tmp.{os.getpid()}"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.write(fd, raw_key)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, key_path)
        os.chmod(key_path, 0o600)
        return raw_key
    except OSError as exc:
        logger.warning("Could not create local keyfile %s: %s", key_path, exc)
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        return b""


def _build_master_secret(
    mode: Optional[str] = None,
    *,
    usid_path: Optional[str] = None,
    key_path: Optional[str] = None,
    create_key: bool = False,
) -> Optional[Tuple[str, bytes]]:
    """Collect hardware key material for the requested (or strongest available) mode."""
    if usid_path is None:
        usid_path = USID_PATH
    if key_path is None:
        key_path = LOCAL_KEY_PATH
    usid = read_full_usid(usid_path)
    if not usid:
        return None

    if mode == "usid":
        return "usid", f"kindle-ha:v1:usid:{usid}".encode("ascii")

    local_key = get_or_create_local_key(key_path, create=create_key)
    if mode == "usid+key":
        if not local_key:
            return None
        return "usid+key", f"kindle-ha:v1:usid+key:{usid}:".encode("ascii") + local_key

    if local_key:
        return "usid+key", f"kindle-ha:v1:usid+key:{usid}:".encode("ascii") + local_key
    return "usid", f"kindle-ha:v1:usid:{usid}".encode("ascii")


def _derive_keys(master: bytes, salt: bytes) -> Tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac("sha256", master, salt, PBKDF2_ITERS, dklen=64)
    return dk[:32], dk[32:]


def _xor_keystream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    offset = 0
    while offset < len(data):
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        chunk = data[offset : offset + len(block)]
        for idx, b in enumerate(chunk):
            out[offset + idx] = b ^ block[idx]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def encrypt_token(
    plaintext: str,
    *,
    usid_path: Optional[str] = None,
    key_path: Optional[str] = None,
) -> str:
    """Encrypt a non-empty plaintext token. Returns original value if device keys are unavailable."""
    if usid_path is None:
        usid_path = USID_PATH
    if key_path is None:
        key_path = LOCAL_KEY_PATH
    clean = str(plaintext or "").strip()
    if not clean or is_encrypted(clean):
        return clean

    secret = _build_master_secret(None, usid_path=usid_path, key_path=key_path, create_key=True)
    if secret is None:
        logger.warning("Device serial unavailable; storing token without device encryption")
        return clean

    mode, master = secret
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    enc_key, mac_key = _derive_keys(master, salt)

    ct = _xor_keystream(enc_key, nonce, clean.encode("utf-8"))
    aad = f"{PREFIX}{mode}:".encode("ascii")
    tag = hmac.new(mac_key, aad + salt + nonce + ct, hashlib.sha256).digest()

    blob = base64.urlsafe_b64encode(salt + nonce + ct + tag).decode("ascii")
    return f"{PREFIX}{mode}:{blob}"


def decrypt_token(
    stored: str,
    *,
    usid_path: Optional[str] = None,
    key_path: Optional[str] = None,
) -> str:
    """Decrypt an enc:v1 token, or return plaintext values unchanged."""
    if usid_path is None:
        usid_path = USID_PATH
    if key_path is None:
        key_path = LOCAL_KEY_PATH
    clean = str(stored or "").strip()
    if not clean or not is_encrypted(clean):
        return clean

    rest = clean[len(PREFIX) :]
    if ":" not in rest:
        raise SecretDecryptError("Malformed encrypted token header")
    mode, b64_blob = rest.split(":", 1)
    if mode not in ("usid", "usid+key"):
        raise SecretDecryptError(f"Unsupported encryption mode: {mode}")

    secret = _build_master_secret(mode, usid_path=usid_path, key_path=key_path, create_key=False)
    if secret is None:
        raise SecretDecryptError(f"Required device key material unavailable for mode '{mode}'")
    _, master = secret

    try:
        raw = base64.urlsafe_b64decode(b64_blob.encode("ascii"))
    except Exception as exc:
        raise SecretDecryptError("Invalid base64 payload") from exc

    min_len = SALT_LEN + NONCE_LEN + MAC_LEN + 1
    if len(raw) < min_len:
        raise SecretDecryptError("Encrypted payload too short")

    salt = raw[:SALT_LEN]
    nonce = raw[SALT_LEN : SALT_LEN + NONCE_LEN]
    tag = raw[-MAC_LEN:]
    ct = raw[SALT_LEN + NONCE_LEN : -MAC_LEN]

    enc_key, mac_key = _derive_keys(master, salt)
    aad = f"{PREFIX}{mode}:".encode("ascii")
    expected_tag = hmac.new(mac_key, aad + salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise SecretDecryptError("MAC verification failed (wrong device, reset keyfile, or corrupted token)")

    try:
        return _xor_keystream(enc_key, nonce, ct).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretDecryptError("Decrypted payload is not valid UTF-8") from exc
