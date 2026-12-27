#!/usr/bin/env python3
"""Lightweight Home Assistant WebSocket, REST, and History client for Kindle Python 3.9."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import socket
import ssl
import struct
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.parse

import certifi
import requests

import common

LOVELACE_CACHE = "/tmp/ha_dashboard_lovelace.json"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
IMAGE_MAX_BYTES = 8 * 1024 * 1024

logger = logging.getLogger("ha_dashboard.client")

_SESSION = requests.Session()
_SESSION.verify = certifi.where()


def _ws_send_text(sock: Any, text: str) -> None:
    """Send a masked RFC-6455 text frame."""
    payload = text.encode("utf-8")
    length = len(payload)
    mask_key = os.urandom(4)

    header = bytearray([0x81])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)

    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_send_pong(sock: Any, payload: bytes = b"") -> None:
    """Send a masked RFC-6455 pong frame."""
    length = min(125, len(payload))
    mask_key = os.urandom(4)
    header = bytearray([0x8A, 0x80 | length])
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload[:length]))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: Any, count: int, recv_buf: bytearray) -> bytes:
    """Receive exact byte count from recv_buf + socket or raise EOFError."""
    while len(recv_buf) < count:
        chunk = sock.recv(max(4096, count - len(recv_buf)))
        if not chunk:
            raise EOFError("WebSocket closed unexpectedly")
        recv_buf.extend(chunk)
    out = bytes(recv_buf[:count])
    del recv_buf[:count]
    return out


def _ws_recv_message(sock: Any, recv_buf: bytearray) -> str:
    """Receive one complete RFC-6455 message, handling fragmentation and pings."""
    fragments = bytearray()

    while True:
        b1, b2 = _recv_exact(sock, 2, recv_buf)
        fin = (b1 & 0x80) != 0
        opcode = b1 & 0x0F
        masked = (b2 & 0x80) != 0
        length = b2 & 0x7F

        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2, recv_buf))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8, recv_buf))[0]

        mask_key = _recv_exact(sock, 4, recv_buf) if masked else None
        data = _recv_exact(sock, length, recv_buf) if length else b""
        if mask_key:
            data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))

        if opcode == 0x9:  # Ping
            _ws_send_pong(sock, data)
            continue
        if opcode == 0xA:  # Pong
            continue
        if opcode == 0x8:  # Close
            raise EOFError("WebSocket closed by server")

        fragments.extend(data)
        if fin:
            return fragments.decode("utf-8", errors="replace")


def _read_http_headers(sock: Any) -> Tuple[str, bytearray]:
    """Read HTTP upgrade response headers until CRLFCRLF, returning (headers, leftover_buf)."""
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(1024)
        if not chunk:
            raise EOFError("Connection closed during WebSocket handshake")
        buf.extend(chunk)
        if len(buf) > 16384:
            raise ValueError("HTTP handshake header too large")
    head, rest = bytes(buf).split(b"\r\n\r\n", 1)
    return head.decode("latin-1", errors="replace"), bytearray(rest)


def _load_cached_lovelace(cache_path: str = LOVELACE_CACHE) -> Optional[Dict[str, Any]]:
    """Return cached Lovelace JSON if present and valid on disk."""
    if not cache_path or not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Lovelace cache '%s' unreadable: %s", cache_path, exc)
        return None


@contextmanager
def _ws_session(base_url: str, token: str, timeout: float = 6.0):
    """Open an authenticated Home Assistant WebSocket connection and yield (sock, recv_buf)."""
    parsed = urllib.parse.urlparse(base_url.rstrip("/"))
    use_tls = parsed.scheme == "https"
    host = parsed.hostname
    if not host:
        raise ValueError(f"Invalid HA base_url: {base_url!r}")
    port = parsed.port or (443 if use_tls else 80)
    ws_path = (parsed.path.rstrip("/") or "") + "/api/websocket"

    raw_sock: Optional[socket.socket] = None
    sock: Optional[socket.socket] = None
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        raw_sock.settimeout(timeout)
        if use_tls:
            ctx = ssl.create_default_context(cafile=certifi.where())
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock

        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        headers, recv_buf = _read_http_headers(sock)
        if "101 " not in headers.splitlines()[0]:
            raise RuntimeError(f"WS upgrade failed: {headers.splitlines()[0]}")
        expected_accept = base64.b64encode(
            hashlib.sha1((sec_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in headers:
            raise RuntimeError("Invalid Sec-WebSocket-Accept")

        msg = json.loads(_ws_recv_message(sock, recv_buf))
        if msg.get("type") == "auth_required":
            _ws_send_text(sock, json.dumps({"type": "auth", "access_token": token}))
            auth_resp = json.loads(_ws_recv_message(sock, recv_buf))
            if auth_resp.get("type") != "auth_ok":
                raise RuntimeError(f"WS auth failed: {auth_resp.get('message', auth_resp)}")

        yield sock, recv_buf
    finally:
        for s in (sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


def fetch_lovelace_config(
    base_url: str,
    token: str,
    url_path: str = "kindle-dashboard",
    timeout: float = 6.0,
    cache_path: str = LOVELACE_CACHE,
) -> Optional[Dict[str, Any]]:
    """Fetch Lovelace dashboard config via HA WebSocket API with atomic cache fallback."""
    if not base_url or not token:
        return _load_cached_lovelace(cache_path)

    parsed = urllib.parse.urlparse(base_url.rstrip("/"))
    if not parsed.hostname:
        return _load_cached_lovelace(cache_path)

    try:
        with _ws_session(base_url, token, timeout=timeout) as (sock, recv_buf):
            cmd: Dict[str, Any] = {"id": 1, "type": "lovelace/config"}
            if url_path and url_path not in ("default", "lovelace"):
                cmd["url_path"] = url_path
            _ws_send_text(sock, json.dumps(cmd))

            while True:
                resp = json.loads(_ws_recv_message(sock, recv_buf))
                if resp.get("id") == 1:
                    if not resp.get("success"):
                        raise RuntimeError(f"lovelace/config error: {resp.get('error')}")
                    cfg = resp.get("result", {})
                    try:
                        common.atomic_write_text(cache_path, json.dumps(cfg))
                    except Exception as exc:
                        logger.warning("Failed to write Lovelace cache '%s': %s", cache_path, exc)
                    return cfg
    except Exception as exc:
        cached = _load_cached_lovelace(cache_path)
        if cached is not None:
            logger.warning("Lovelace WS failed (%s) - using cached config", exc)
            return cached
        raise


def _auth_headers(token: str) -> Dict[str, str]:
    """Build standard HA REST authorization headers."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def probe_http(url: str, timeout: float = 2.0) -> str:
    """Check whether an HTTP(S) endpoint responds cleanly using certifi CA bundle."""
    if not url:
        return "not configured"
    t0 = time.time()
    try:
        resp = _SESSION.get(url, timeout=timeout)
        ms = int((time.time() - t0) * 1000)
        return f"Reachable (HTTP {resp.status_code}, {ms} ms)"
    except Exception as exc:
        return f"Unreachable ({type(exc).__name__})"


def fetch_states(base_url: str, token: str, timeout: float = 5.0) -> Dict[str, Dict[str, Any]]:
    """Fetch all Home Assistant entity states as {entity_id: state_dict}."""
    url = f"{base_url.rstrip('/')}/api/states"
    resp = _SESSION.get(url, headers=_auth_headers(token), timeout=timeout)
    resp.raise_for_status()
    items = resp.json()
    return {item["entity_id"]: item for item in items if "entity_id" in item}


def fetch_entity_state(
    base_url: str,
    token: str,
    entity_id: str,
    timeout: float = 5.0,
) -> Optional[Dict[str, Any]]:
    """Fetch state dict for a single Home Assistant entity, or None if not found."""
    clean_eid = str(entity_id or "").strip()
    if not clean_eid:
        return None
    quoted = urllib.parse.quote(clean_eid, safe="")
    url = f"{base_url.rstrip('/')}/api/states/{quoted}"
    resp = _SESSION.get(url, headers=_auth_headers(token), timeout=timeout)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else None


def _parse_iso_epoch(ts_str: Optional[str]) -> Optional[float]:
    """Parse Home Assistant ISO-8601 timestamp into UTC epoch seconds (Python 3.9 safe)."""
    if not ts_str:
        return None
    clean = ts_str.strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _downsample(
    points: List[Tuple[float, float]],
    max_points: int = 100,
) -> List[Tuple[float, float]]:
    """Downsample (epoch, value) points cleanly while keeping start and end."""
    if len(points) <= max_points:
        return points
    if max_points <= 1:
        return points[:1]
    step = float(len(points) - 1) / float(max_points - 1)
    return [points[int(round(i * step))] for i in range(max_points)]


def fetch_history(
    base_url: str,
    token: str,
    entity_ids: Sequence[str],
    hours: int = 24,
    timeout: float = 8.0,
) -> Dict[str, List[Tuple[float, float]]]:
    """Fetch compact numeric history for entity_ids over the last N hours."""
    clean_ids = [eid for eid in entity_ids if eid]
    if not clean_ids:
        return {}

    start_dt = datetime.now(timezone.utc) - timedelta(hours=int(hours))
    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"{base_url.rstrip('/')}/api/history/period/{start_iso}"
    params = {
        "filter_entity_id": ",".join(clean_ids),
        "minimal_response": "1",
        "significant_changes_only": "1",
    }
    resp = _SESSION.get(url, headers=_auth_headers(token), params=params, timeout=timeout)
    resp.raise_for_status()

    result: Dict[str, List[Tuple[float, float]]] = {eid: [] for eid in clean_ids}
    payload = resp.json()
    if not isinstance(payload, list):
        return result

    for series in payload:
        if not series:
            continue
        eid = series[0].get("entity_id")
        if not eid:
            continue
        pts: List[Tuple[float, float]] = []
        for entry in series:
            raw_val = entry.get("state")
            if raw_val in (None, "unavailable", "unknown", ""):
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            epoch = _parse_iso_epoch(entry.get("last_changed") or entry.get("last_updated"))
            if epoch is not None:
                pts.append((epoch, val))
        result[eid] = _downsample(pts, max_points=100)
    return result


def call_service(
    base_url: str,
    token: str,
    domain: str,
    service: str,
    entity_id: str,
    data: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> int:
    """Invoke a Home Assistant service on entity_id."""
    url = f"{base_url.rstrip('/')}/api/services/{domain}/{service}"
    body: Dict[str, Any] = {"entity_id": entity_id}
    if data:
        body.update(data)
    resp = _SESSION.post(url, headers=_auth_headers(token), json=body, timeout=timeout)
    resp.raise_for_status()
    return int(resp.status_code)


def fire_event(
    base_url: str,
    token: str,
    event_type: str,
    event_data: Dict[str, Any],
    timeout: float = 5.0,
) -> int:
    """Fire a custom event on Home Assistant via POST /api/events/<event_type>."""
    if not base_url or not token:
        raise ValueError("Missing HA_URL or HA_TOKEN")
    url = f"{base_url.rstrip('/')}/api/events/{event_type}"
    resp = _SESSION.post(url, headers=_auth_headers(token), json=event_data, timeout=timeout)
    resp.raise_for_status()
    return int(resp.status_code)


def resolve_image_url(base_url: str, raw_url: str) -> Tuple[str, bool]:
    """Resolve a card image URL/path against HA base_url.

    Returns (resolved_url, is_ha_origin). Only HA-origin URLs should receive
    the Home Assistant Bearer token.
    """
    raw = str(raw_url or "").strip()
    if not raw:
        return "", False

    base = str(base_url or "").strip().rstrip("/")
    parsed_raw = urllib.parse.urlparse(raw)
    if parsed_raw.scheme in ("http", "https"):
        if not parsed_raw.netloc:
            return "", False
        is_ha = False
        if base:
            parsed_base = urllib.parse.urlparse(base)
            is_ha = (
                parsed_raw.scheme.lower() == parsed_base.scheme.lower()
                and parsed_raw.netloc.lower() == parsed_base.netloc.lower()
            )
        return raw, is_ha

    if raw.startswith("/") and base:
        return f"{base}{raw}", True

    return "", False


def fetch_image(
    base_url: str,
    token: str,
    image_url: str,
    timeout: float = 6.0,
    max_bytes: int = IMAGE_MAX_BYTES,
) -> bytes:
    """Fetch raw image bytes from Home Assistant or an external HTTP(S) URL."""
    url, is_ha = resolve_image_url(base_url, image_url)
    if not url:
        raise ValueError(f"Unsupported or empty image URL: {image_url!r}")

    headers: Dict[str, str] = {}
    if is_ha and token:
        headers["Authorization"] = f"Bearer {token}"

    resp = _SESSION.get(url, headers=headers, timeout=timeout, stream=True)
    try:
        resp.raise_for_status()
        cl_raw = resp.headers.get("Content-Length")
        if cl_raw is not None:
            try:
                if int(cl_raw) > max_bytes:
                    raise ValueError(f"Image exceeds max size ({cl_raw} > {max_bytes} bytes)")
            except ValueError as exc:
                if "exceeds max size" in str(exc):
                    raise

        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(f"Image exceeds max size ({max_bytes} bytes)")
        if not buf:
            raise ValueError("Empty image response")
        return bytes(buf)
    finally:
        resp.close()


def render_template(
    base_url: str,
    token: str,
    template: str,
    timeout: float = 5.0,
) -> str:
    """Render a Jinja2 template via Home Assistant WebSocket render_template API.

    Uses the WebSocket API rather than POST /api/template so non-admin Home
    Assistant users (such as kiosk/Kindle dashboard tokens) can render
    Lovelace markdown card templates.
    """
    if not base_url or not token:
        raise ValueError("Missing HA_URL or HA_TOKEN")
    with _ws_session(base_url, token, timeout=timeout) as (sock, recv_buf):
        cmd = {
            "id": 1,
            "type": "render_template",
            "template": template,
            "report_errors": True,
        }
        _ws_send_text(sock, json.dumps(cmd))
        while True:
            resp = json.loads(_ws_recv_message(sock, recv_buf))
            if resp.get("id") != 1:
                continue
            rtype = resp.get("type")
            if rtype == "result":
                if not resp.get("success"):
                    raise RuntimeError(f"render_template error: {resp.get('error')}")
                continue
            if rtype == "event":
                ev = resp.get("event") or {}
                if ev.get("error"):
                    raise RuntimeError(f"render_template error: {ev.get('error')}")
                val = ev.get("result")
                return "" if val is None else str(val)
