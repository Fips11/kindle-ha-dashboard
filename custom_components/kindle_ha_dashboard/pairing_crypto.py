"""Zero-dependency SPEKE Diffie-Hellman pairing (6-digit PIN -> 256-bit API token).

Client/server compatible mirror of extensions/ha_dashboard/bin/pairing_crypto.py.
Uses RFC 3526 Group 14 (2048-bit MODP safe prime P = 2Q + 1) with a PIN-derived
subgroup generator g = H(PIN, device_id, nonce)^2 mod P of exact prime order Q.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from typing import Any

# RFC 3526 Section 3: 2048-bit MODP Group (Group 14) safe prime P = 2Q + 1
RFC3526_GROUP14_PRIME_HEX = (
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
    "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
    "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
    "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
    "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
    "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AACAA68FFFFFFFFFFFFFFFF"
)

P: int = int(RFC3526_GROUP14_PRIME_HEX, 16)
Q: int = (P - 1) // 2
PRIME_BYTES: int = 256  # 2048 bits

_PIN_RE = re.compile(r"^\d{6}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,1024}$")


def normalize_pin(raw: Any) -> str:
    """Strip spaces and hyphens from a user-entered pairing PIN."""
    return re.sub(r"[\s-]+", "", str(raw or "").strip())


def is_pairing_pin(raw: Any) -> bool:
    """Return True when raw looks like a 6-digit pairing PIN (ignoring spaces/hyphens)."""
    return bool(_PIN_RE.fullmatch(normalize_pin(raw)))


def validate_public_key(pub: int) -> bool:
    """Validate that pub is in the prime-order subgroup Q of Z_P^*."""
    if not isinstance(pub, int):
        return False
    if pub <= 1 or pub >= P - 1:
        return False
    return pow(pub, Q, P) == 1


def parse_public_key_hex(raw_hex: Any) -> int:
    """Parse and subgroup-validate a hex-encoded DH public key."""
    clean = str(raw_hex or "").strip()
    if not _HEX_RE.fullmatch(clean):
        raise ValueError("Invalid hex public key format")
    pub = int(clean, 16)
    if not validate_public_key(pub):
        raise ValueError("Public key failed prime-order subgroup validation")
    return pub


def derive_speke_generator(pin: str, device_id: str, nonce_hex: str) -> int:
    """Derive a prime-order Q generator g = H(pin, device_id, nonce)^2 mod P."""
    norm_pin = normalize_pin(pin)
    if not _PIN_RE.fullmatch(norm_pin):
        raise ValueError("Pairing PIN must be 6 digits")
    dev = str(device_id or "").strip().upper()
    nonce = str(nonce_hex or "").strip().lower()
    if not dev or not nonce:
        raise ValueError("device_id and nonce are required")

    for counter in range(64):
        seed = f"kindle-ha-speke-gen-v1|{norm_pin}|{dev}|{nonce}|{counter}".encode("utf-8")
        h = int.from_bytes(hashlib.sha512(seed).digest(), "big") % P
        g = pow(h, 2, P)
        if 1 < g < P - 1 and pow(g, Q, P) == 1:
            return g
    raise RuntimeError("Failed to derive valid SPEKE generator")


def derive_session_keys(
    shared_secret: int,
    device_id: str,
    nonce_hex: str,
    device_pub: int,
    client_pub: int,
) -> tuple[str, str, str]:
    """Derive (confirm_ha_hex, confirm_kindle_hex, api_token) from shared DH secret."""
    dev = str(device_id or "").strip().upper()
    nonce = str(nonce_hex or "").strip().lower()
    secret_bytes = shared_secret.to_bytes(PRIME_BYTES, "big")
    prk = hashlib.sha256(
        b"kindle-ha-speke-kdf-v1|"
        + secret_bytes
        + b"|"
        + dev.encode("ascii", errors="ignore")
        + b"|"
        + nonce.encode("ascii", errors="ignore")
    ).digest()

    transcript = f"{dev}|{nonce}|{device_pub:x}|{client_pub:x}".encode("ascii")
    confirm_ha = hmac.new(prk, b"confirm-ha|" + transcript, hashlib.sha256).hexdigest()
    confirm_kindle = hmac.new(prk, b"confirm-kindle|" + transcript, hashlib.sha256).hexdigest()
    token_raw = hmac.new(prk, b"api-token|" + transcript, hashlib.sha256).digest()
    api_token = base64.urlsafe_b64encode(token_raw).decode("ascii").rstrip("=")
    return confirm_ha, confirm_kindle, api_token


def client_compute_exchange(
    pin: str,
    device_id: str,
    nonce_hex: str,
    device_pub_hex: str,
) -> tuple[str, str, str, str]:
    """Client (HA) SPEKE step: return (client_pub_hex, confirm_ha, expected_kindle_confirm, api_token)."""
    device_pub = parse_public_key_hex(device_pub_hex)
    g = derive_speke_generator(pin, device_id, nonce_hex)
    priv_b = secrets.randbelow(Q - 2) + 2
    client_pub = pow(g, priv_b, P)
    shared = pow(device_pub, priv_b, P)
    confirm_ha, expected_confirm_kindle, api_token = derive_session_keys(
        shared_secret=shared,
        device_id=device_id,
        nonce_hex=nonce_hex,
        device_pub=device_pub,
        client_pub=client_pub,
    )
    return format(client_pub, "x"), confirm_ha, expected_confirm_kindle, api_token


def verify_server_confirm(received_confirm: str, expected_confirm: str) -> bool:
    """Constant-time verification of the Kindle's key-confirmation MAC."""
    a = str(received_confirm or "").strip().lower().encode("ascii", errors="ignore")
    b = str(expected_confirm or "").strip().lower().encode("ascii", errors="ignore")
    if not a or not b or len(a) != len(b):
        return False
    return hmac.compare_digest(a, b)
