#!/usr/bin/env python3
"""Zero-dependency SPEKE Diffie-Hellman pairing (6-digit PIN -> 256-bit API token).

Uses RFC 3526 Group 14 (2048-bit MODP safe prime P = 2Q + 1) with a PIN-derived
subgroup generator g = H(PIN, device_id, nonce)^2 mod P of exact prime order Q.
Both sides verify subgroup membership and perform explicit HMAC key confirmation
(client proves PIN knowledge first) so the derived 256-bit API token is never
transmitted over the network.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Any, Dict, Optional, Tuple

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

PIN_LENGTH = 6
PAIRING_TTL_SEC = 180
PAIRING_MAX_ATTEMPTS = 3

_PIN_RE = re.compile(r"^\d{6}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,1024}$")


def normalize_pin(raw: Any) -> str:
    """Strip spaces and hyphens from a user-entered pairing PIN."""
    return re.sub(r"[\s-]+", "", str(raw or "").strip())


def is_pairing_pin(raw: Any) -> bool:
    """Return True when raw looks like a 6-digit pairing PIN (ignoring spaces/hyphens)."""
    return bool(_PIN_RE.fullmatch(normalize_pin(raw)))


def format_pin_display(pin: str) -> str:
    """Format a 6-digit PIN as '123 456' for high readability on E-Ink."""
    norm = normalize_pin(pin)
    if len(norm) == 6:
        return f"{norm[:3]} {norm[3:]}"
    return norm


def generate_pin() -> str:
    """Generate a cryptographically random 6-digit pairing PIN."""
    return f"{secrets.randbelow(1_000_000):06d}"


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
        # Stretch with SHA-512 to cover 512 bits before squaring mod P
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
) -> Tuple[str, str, str]:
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
) -> Tuple[str, str, str, str]:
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


class PairingSession:
    """Thread-safe server-side (Kindle) SPEKE pairing window.

    Security invariants:
    - Closed by default; must be opened explicitly on the Kindle UI.
    - Expires automatically after ttl_sec (default 180s).
    - Permanently closes after max_attempts (default 3) failed PIN verifications
      (never auto-regenerates a new PIN without explicit user action).
    - Closes immediately after a successful pairing.
    """

    def __init__(self, device_id: str) -> None:
        self._lock = threading.Lock()
        self.device_id = str(device_id or "KINDLE").strip().upper()
        self._active = False
        self._pin = ""
        self._target_ip = ""
        self._created_at = 0.0
        self._expires_at = 0.0
        self._failed_attempts = 0
        self._max_attempts = PAIRING_MAX_ATTEMPTS
        self._closed_reason = ""
        self._challenge_nonce = ""
        self._challenge_priv = 0
        self._challenge_pub = 0

    def _clear_challenge_locked(self) -> None:
        self._challenge_nonce = ""
        self._challenge_priv = 0
        self._challenge_pub = 0

    def _close_locked(self, reason: str) -> None:
        self._active = False
        self._pin = ""
        self._closed_reason = reason
        self._clear_challenge_locked()

    def _check_expiry_locked(self, now: float) -> bool:
        if self._active and now >= self._expires_at:
            self._close_locked("expired")
            return True
        return False

    def start(
        self,
        target_ip: str = "",
        ttl_sec: int = PAIRING_TTL_SEC,
        max_attempts: int = PAIRING_MAX_ATTEMPTS,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Open a fresh pairing window with a new 6-digit PIN."""
        cur = time.time() if now is None else float(now)
        with self._lock:
            self._active = True
            self._pin = generate_pin()
            self._target_ip = str(target_ip or "").strip()
            self._created_at = cur
            self._expires_at = cur + max(15, int(ttl_sec))
            self._failed_attempts = 0
            self._max_attempts = max(1, int(max_attempts))
            self._closed_reason = ""
            self._clear_challenge_locked()
            return self._status_locked(cur)

    def cancel(self, reason: str = "cancelled") -> None:
        """Close the active pairing window immediately."""
        with self._lock:
            self._close_locked(reason)

    def _status_locked(self, now: float) -> Dict[str, Any]:
        self._check_expiry_locked(now)
        remaining = max(0, int(round(self._expires_at - now))) if self._active else 0
        return {
            "active": self._active,
            "pin": self._pin if self._active else "",
            "pin_display": format_pin_display(self._pin) if self._active else "",
            "target_ip": self._target_ip,
            "remaining_sec": remaining,
            "attempts_used": self._failed_attempts,
            "max_attempts": self._max_attempts,
            "closed_reason": self._closed_reason,
        }

    def status(self, now: Optional[float] = None) -> Dict[str, Any]:
        """Return a snapshot of the pairing state for local Kindle UI rendering."""
        cur = time.time() if now is None else float(now)
        with self._lock:
            return self._status_locked(cur)

    def handle_hello(
        self,
        client_ip: str,
        now: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Process POST /api/pair/hello and emit a fresh ephemeral SPEKE challenge."""
        cur = time.time() if now is None else float(now)
        norm_ip = str(client_ip or "").strip()
        with self._lock:
            self._check_expiry_locked(cur)
            if not self._active:
                return (
                    403,
                    {
                        "ok": False,
                        "error": "pairing_not_active",
                        "reason": self._closed_reason or "closed",
                    },
                )
            if self._target_ip and norm_ip and norm_ip != self._target_ip:
                return (
                    403,
                    {
                        "ok": False,
                        "error": "pairing_ip_mismatch",
                        "expected_ip": self._target_ip,
                    },
                )
            nonce_hex = secrets.token_hex(16)
            g = derive_speke_generator(self._pin, self.device_id, nonce_hex)
            priv_a = secrets.randbelow(Q - 2) + 2
            device_pub = pow(g, priv_a, P)
            self._challenge_nonce = nonce_hex
            self._challenge_priv = priv_a
            self._challenge_pub = device_pub
            remaining = max(1, int(round(self._expires_at - cur)))
            return (
                200,
                {
                    "ok": True,
                    "device_id": self.device_id,
                    "nonce": nonce_hex,
                    "device_pub": format(device_pub, "x"),
                    "expires_in": remaining,
                    "attempts_remaining": max(0, self._max_attempts - self._failed_attempts),
                },
            )

    def handle_finish(
        self,
        client_ip: str,
        nonce_hex: str,
        client_pub_hex: str,
        confirm_ha: str,
        now: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any], Optional[str]]:
        """Process POST /api/pair/finish.

        Returns (http_status_code, json_payload, derived_api_token_or_None).
        """
        cur = time.time() if now is None else float(now)
        norm_ip = str(client_ip or "").strip()
        req_nonce = str(nonce_hex or "").strip().lower()
        req_confirm = str(confirm_ha or "").strip().lower()

        with self._lock:
            self._check_expiry_locked(cur)
            if not self._active:
                return (
                    403,
                    {
                        "ok": False,
                        "error": "pairing_not_active",
                        "reason": self._closed_reason or "closed",
                    },
                    None,
                )
            if self._target_ip and norm_ip and norm_ip != self._target_ip:
                return (
                    403,
                    {
                        "ok": False,
                        "error": "pairing_ip_mismatch",
                        "expected_ip": self._target_ip,
                    },
                    None,
                )
            if not self._challenge_nonce or not hmac.compare_digest(req_nonce, self._challenge_nonce):
                return (400, {"ok": False, "error": "invalid_nonce"}, None)

            try:
                client_pub = parse_public_key_hex(client_pub_hex)
            except ValueError:
                return (400, {"ok": False, "error": "invalid_public_key"}, None)

            shared = pow(client_pub, self._challenge_priv, P)
            expected_ha, confirm_kindle, api_token = derive_session_keys(
                shared_secret=shared,
                device_id=self.device_id,
                nonce_hex=self._challenge_nonce,
                device_pub=self._challenge_pub,
                client_pub=client_pub,
            )

            if not req_confirm or not hmac.compare_digest(req_confirm, expected_ha):
                self._failed_attempts += 1
                self._clear_challenge_locked()
                remaining_attempts = max(0, self._max_attempts - self._failed_attempts)
                locked = remaining_attempts == 0
                if locked:
                    self._close_locked("max_attempts")
                return (
                    401,
                    {
                        "ok": False,
                        "error": "invalid_pin",
                        "attempts_remaining": remaining_attempts,
                        "locked": locked,
                    },
                    None,
                )

            self._close_locked("paired")
            return (
                200,
                {
                    "ok": True,
                    "device_id": self.device_id,
                    "confirm": confirm_kindle,
                },
                api_token,
            )
