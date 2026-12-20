#!/usr/bin/env python3
"""Local HTTP JSON API and pure-Python mDNS/Zeroconf announcer for Kindle PW2."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
import re
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import common

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
SERVICE_TYPE = "_kindle-ha._tcp.local."
ENUM_SERVICE_TYPE = "_services._dns-sd._udp.local."

logger = logging.getLogger("ha_dashboard.device_server")


def get_device_id(mac: str = "") -> str:
    """Read stable 8-char hardware ID from /proc/usid, falling back to MAC."""
    try:
        if os.path.exists("/proc/usid"):
            with open("/proc/usid", "r", encoding="ascii", errors="ignore") as fh:
                raw = fh.read().strip()
            if len(raw) >= 8:
                return raw[:8].upper()
    except Exception:
        pass
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    if len(clean_mac) >= 8:
        return f"PW2_{clean_mac[-8:]}"
    return "PW2_0001"


def get_wlan_info(iface: Optional[str] = None) -> Tuple[str, str]:
    """Return (ipv4, mac) for active WLAN interface using sysfs and /sbin/ifconfig."""
    dev = iface or common.detect_wlan_iface()
    ip = ""
    mac = ""
    try:
        sys_mac = f"/sys/class/net/{dev}/address"
        if os.path.exists(sys_mac):
            with open(sys_mac, "r", encoding="ascii", errors="ignore") as fh:
                mac = fh.read().strip().upper()
    except Exception:
        pass

    out = common.run_cmd(["/sbin/ifconfig", dev]) or common.run_cmd(["ifconfig", dev])
    if out:
        m_ip = re.search(r"inet addr:([0-9.]+)", out)
        if m_ip:
            ip = m_ip.group(1)
        if not mac:
            m_mac = re.search(r"HWaddr\s+([0-9A-Fa-f:]{17})", out)
            if m_mac:
                mac = m_mac.group(1).upper()
    return ip, mac


def _encode_dns_name(name: str) -> bytes:
    """Encode a dotted DNS domain name into length-prefixed labels."""
    clean = name.strip(".")
    if not clean:
        return b"\x00"
    out = bytearray()
    for label in clean.split("."):
        encoded = label.encode("utf-8")[:63]
        out.append(len(encoded))
        out.extend(encoded)
    out.append(0)
    return bytes(out)


def _decode_dns_name(packet: bytes, offset: int) -> Tuple[str, int]:
    """Decode a DNS domain name (supporting RFC-1035 pointers) from packet."""
    labels: List[str] = []
    cur = offset
    next_offset = offset
    jumped = False
    seen = set()

    while cur < len(packet):
        if cur in seen:
            break
        seen.add(cur)
        length = packet[cur]
        if length == 0:
            if not jumped:
                next_offset = cur + 1
            break
        if (length & 0xC0) == 0xC0:
            if cur + 1 >= len(packet):
                break
            ptr = ((length & 0x3F) << 8) | packet[cur + 1]
            if not jumped:
                next_offset = cur + 2
            jumped = True
            cur = ptr
            continue
        cur += 1
        end = cur + length
        labels.append(packet[cur:end].decode("utf-8", errors="replace"))
        cur = end
        if not jumped:
            next_offset = cur

    return ".".join(labels) + ("." if labels else ""), next_offset


def parse_mdns_queries(packet: bytes) -> List[Tuple[str, int]]:
    """Extract (qname_lower, qtype) pairs from an incoming mDNS query packet."""
    if len(packet) < 12:
        return []
    _txid, flags, qdcount, _ancount, _nscount, _arcount = struct.unpack("!HHHHHH", packet[:12])
    if (flags & 0x8000) != 0:
        return []  # Ignore responses
    offset = 12
    queries: List[Tuple[str, int]] = []
    for _ in range(qdcount):
        if offset >= len(packet):
            break
        qname, offset = _decode_dns_name(packet, offset)
        if offset + 4 > len(packet):
            break
        qtype, _qclass = struct.unpack("!HH", packet[offset:offset + 4])
        offset += 4
        queries.append((qname.lower(), qtype))
    return queries


def _encode_rr(name: str, rtype: int, rclass: int, ttl: int, rdata: bytes) -> bytes:
    """Encode a single DNS resource record."""
    return (
        _encode_dns_name(name)
        + struct.pack("!HHIH", rtype, rclass, max(0, int(ttl)), len(rdata))
        + rdata
    )


def build_mdns_response(
    ip: str,
    port: int,
    txt_kv: Dict[str, str],
    instance_fqdn: str,
    host_fqdn: str,
    ttl: int = 120,
) -> bytes:
    """Build an authoritative RFC-6762 mDNS response with PTR, SRV, TXT, and A records."""
    instance_rdata = _encode_dns_name(instance_fqdn)
    service_rdata = _encode_dns_name(SERVICE_TYPE)
    srv_rdata = struct.pack("!HHH", 0, 0, int(port)) + _encode_dns_name(host_fqdn)

    txt_buf = bytearray()
    for k, v in txt_kv.items():
        entry = f"{k}={v}".encode("utf-8")[:255]
        txt_buf.append(len(entry))
        txt_buf.extend(entry)
    if not txt_buf:
        txt_buf.append(0)

    ip_rdata = socket.inet_aton(ip)

    # Shared PTR records omit the cache-flush bit (0x0001); device-owned records set 0x8001
    records = [
        _encode_rr(ENUM_SERVICE_TYPE, 12, 0x0001, ttl, service_rdata),
        _encode_rr(SERVICE_TYPE, 12, 0x0001, ttl, instance_rdata),
        _encode_rr(instance_fqdn, 33, 0x8001, ttl, srv_rdata),
        _encode_rr(instance_fqdn, 16, 0x8001, ttl, bytes(txt_buf)),
        _encode_rr(host_fqdn, 1, 0x8001, ttl, ip_rdata),
    ]
    header = struct.pack("!HHHHHH", 0, 0x8400, 0, len(records), 0, 0)
    return header + b"".join(records)


class MdnsAnnouncer:
    """Pure-stdlib UDP 5353 multicast announcer for Home Assistant Zeroconf discovery."""

    def __init__(
        self,
        ip: str,
        port: int,
        device_id: str,
        mac: str,
        model: str = "Kindle Paperwhite 2",
        sw_version: str = "1.13.0",
    ) -> None:
        self.ip = ip
        self.port = int(port)
        self.device_id = device_id
        self.mac = mac
        self.model = model
        self.sw_version = sw_version
        clean_id = re.sub(r"[^A-Za-z0-9_-]", "", device_id) or "0001"
        self.instance_fqdn = f"Kindle-{clean_id}.{SERVICE_TYPE}"
        self.host_fqdn = f"kindle-{clean_id.lower()}.local."
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None

    def _build_packet(self, ttl: int = 120) -> bytes:
        return build_mdns_response(
            ip=self.ip,
            port=self.port,
            txt_kv={
                "id": self.device_id,
                "mac": self.mac,
                "model": self.model,
                "version": self.sw_version,
                "path": "/api/status",
            },
            instance_fqdn=self.instance_fqdn,
            host_fqdn=self.host_fqdn,
            ttl=ttl,
        )

    def start(self) -> None:
        """Bind multicast socket and start background announcement/responder loop."""
        if not self.ip or self._thread is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except Exception:
                pass
        sock.bind(("", MDNS_PORT))
        sock.settimeout(1.0)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.ip))
        mreq = socket.inet_aton(MDNS_GROUP) + socket.inet_aton(self.ip)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        self._sock = sock

        self._thread = threading.Thread(target=self._run, name="mdns-announcer", daemon=True)
        self._thread.start()
        logger.info("mDNS announcer started (%s -> %s:%s)", self.instance_fqdn, self.ip, self.port)

    def _send_packet(self, ttl: int = 120, target: Tuple[str, int] = (MDNS_GROUP, MDNS_PORT)) -> None:
        if self._sock is None:
            return
        try:
            self._sock.sendto(self._build_packet(ttl=ttl), target)
        except Exception as exc:
            logger.debug("mDNS sendto %s failed: %s", target, exc)

    def _run(self) -> None:
        sock = self._sock
        if sock is None:
            return
        # Initial burst for rapid discovery
        for delay in (0.0, 1.0, 3.0):
            if self._stop_event.wait(delay):
                return
            self._send_packet(ttl=120)

        last_announce = time.time()
        watched_names = {
            ENUM_SERVICE_TYPE.lower(),
            SERVICE_TYPE.lower(),
            self.instance_fqdn.lower(),
            self.host_fqdn.lower(),
        }

        while not self._stop_event.is_set():
            now = time.time()
            if (now - last_announce) >= 45.0:
                self._send_packet(ttl=120)
                last_announce = now

            try:
                data, _addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            queries = parse_mdns_queries(data)
            if any(qname in watched_names for qname, _qtype in queries):
                self._send_packet(ttl=120)

    def stop(self) -> None:
        """Send TTL=0 goodbye packet and close mDNS socket."""
        self._stop_event.set()
        if self._sock is not None:
            self._send_packet(ttl=0)
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class KindleApiServer:
    """Lightweight HTTP JSON server exposing /api/status, /api/control, /api/update, and /api/pair/*."""

    MAX_SEEN_CLIENTS = 15

    def __init__(
        self,
        port: int,
        get_status_cb: Callable[[], Dict[str, Any]],
        dispatch_cmd_cb: Callable[[Dict[str, Any]], Dict[str, Any]],
        api_token: str = "",
        client_tokens: Optional[Dict[str, str]] = None,
        pairing_cb: Optional[Callable[[str, str, Dict[str, Any]], Tuple[int, Dict[str, Any]]]] = None,
        host: str = "0.0.0.0",
        blocked_ips: Optional[Sequence[str]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.get_status_cb = get_status_cb
        self.dispatch_cmd_cb = dispatch_cmd_cb
        self.pairing_cb = pairing_cb
        self.api_token = (api_token or "").strip()
        self._ip_lock = threading.Lock()
        self._client_tokens: Dict[str, str] = {
            self._normalize_client_ip(k).lower(): str(v).strip()
            for k, v in (client_tokens or {}).items()
            if str(k or "").strip() and str(v or "").strip()
        }
        self._blocked_ips: Set[str] = {str(ip).strip() for ip in (blocked_ips or []) if str(ip).strip()}
        self._seen_clients: Dict[str, Dict[str, Any]] = {}
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _normalize_client_ip(raw_ip: str) -> str:
        ip = str(raw_ip or "").strip()
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        return ip

    def is_ip_allowed(self, raw_ip: str) -> bool:
        """Return True if raw_ip is not in the blocked IP list."""
        ip = self._normalize_client_ip(raw_ip)
        if ip in ("127.0.0.1", "::1"):
            return True
        with self._ip_lock:
            return ip not in self._blocked_ips

    def record_client(self, raw_ip: str, path: str, allowed: bool) -> None:
        """Record an incoming client IP request (bounded to MAX_SEEN_CLIENTS, evicting oldest unpaired first)."""
        ip = self._normalize_client_ip(raw_ip)
        if not ip:
            return
        now = time.time()
        with self._ip_lock:
            prev = self._seen_clients.get(ip)
            hits = int(prev["hits"]) + 1 if prev else 1
            self._seen_clients[ip] = {
                "ip": ip,
                "last_seen": now,
                "last_path": path,
                "hits": hits,
                "last_allowed": bool(allowed),
            }
            while len(self._seen_clients) > self.MAX_SEEN_CLIENTS:
                unpaired = [
                    item
                    for item in self._seen_clients.items()
                    if item[0].lower() not in self._client_tokens
                ]
                pool = unpaired if unpaired else list(self._seen_clients.items())
                oldest_ip = min(pool, key=lambda item: item[1]["last_seen"])[0]
                del self._seen_clients[oldest_ip]

    def set_blocked_ips(self, blocked_ips: Sequence[str]) -> None:
        """Atomically update the blocked client IP list."""
        with self._ip_lock:
            self._blocked_ips = {self._normalize_client_ip(ip) for ip in blocked_ips if str(ip).strip()}

    def get_api_token(self) -> str:
        """Return the optional manual/global API Bearer token (thread-safe)."""
        with self._ip_lock:
            return self.api_token

    def set_api_token(self, token: str) -> None:
        """Atomically update the optional manual/global API Bearer token."""
        with self._ip_lock:
            self.api_token = str(token or "").strip()

    def get_client_tokens(self) -> Dict[str, str]:
        """Return a thread-safe shallow copy of per-instance paired Bearer tokens."""
        with self._ip_lock:
            return dict(self._client_tokens)

    def set_client_tokens(self, tokens: Dict[str, str]) -> None:
        """Atomically replace the active per-instance paired Bearer tokens."""
        clean = {
            self._normalize_client_ip(k).lower(): str(v).strip()
            for k, v in (tokens or {}).items()
            if str(k or "").strip() and str(v or "").strip()
        }
        with self._ip_lock:
            self._client_tokens = clean

    def has_any_auth_token(self) -> bool:
        """Return True if at least one paired client token or manual API token is active."""
        with self._ip_lock:
            return bool(self.api_token) or bool(self._client_tokens)

    def verify_bearer_header(self, auth_header: str) -> Optional[str]:
        """Verify an Authorization: Bearer header against paired client tokens or manual API token."""
        hdr = str(auth_header or "").strip()
        if not hdr:
            return None
        hdr_bytes = hdr.encode("utf-8")
        with self._ip_lock:
            client_tokens = dict(self._client_tokens)
            global_tok = self.api_token
        matched: Optional[str] = None
        for host_key, tok in client_tokens.items():
            expected = f"Bearer {tok}".encode("utf-8")
            if hmac.compare_digest(hdr_bytes, expected):
                matched = host_key
        if global_tok:
            expected_global = f"Bearer {global_tok}".encode("utf-8")
            if hmac.compare_digest(hdr_bytes, expected_global):
                matched = matched or "__global__"
        return matched

    def get_seen_clients(self) -> Dict[str, Dict[str, Any]]:
        """Return thread-safe shallow copy of recently seen clients keyed by IP."""
        with self._ip_lock:
            return {ip: dict(meta) for ip, meta in self._seen_clients.items()}

    @property
    def server_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.port

    def start(self) -> None:
        """Start ThreadingHTTPServer in background daemon thread."""
        if self._httpd is not None:
            return
        parent = self

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True
            request_queue_size = 16

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 15.0

            def log_message(self, fmt: str, *args: Any) -> None:
                logger.debug("API %s - " + fmt, self.address_string(), *args)

            def _client_ip(self) -> str:
                return parent._normalize_client_ip(self.client_address[0] if self.client_address else "")

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _drain_body(self, length: int) -> None:
                if 0 < length <= 2 * 1024 * 1024:
                    try:
                        self.rfile.read(length)
                    except Exception:
                        pass

            def _check_auth(self) -> bool:
                return parent.verify_bearer_header(self.headers.get("Authorization") or "") is not None

            def do_GET(self) -> None:  # noqa: N802
                req_path = self.path.split("?", 1)[0]
                client_ip = self._client_ip()
                allowed = parent.is_ip_allowed(client_ip)
                parent.record_client(client_ip, req_path, allowed)
                if not allowed:
                    self._send_json(403, {"error": "forbidden_ip", "ip": client_ip})
                    return
                if req_path != "/api/status":
                    self._send_json(404, {"error": "not_found"})
                    return
                try:
                    status = parent.get_status_cb()
                    self._send_json(200, status)
                except Exception as exc:
                    logger.warning("GET /api/status error: %s", exc)
                    self._send_json(500, {"error": str(exc)})

            def do_POST(self) -> None:  # noqa: N802
                req_path = self.path.split("?", 1)[0]
                client_ip = self._client_ip()
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                allowed = parent.is_ip_allowed(client_ip)
                parent.record_client(client_ip, req_path, allowed)
                if not allowed:
                    self._drain_body(length)
                    self._send_json(403, {"error": "forbidden_ip", "ip": client_ip})
                    return
                if req_path in ("/api/pair/hello", "/api/pair/finish"):
                    if length < 0 or length > 4096:
                        self._drain_body(length)
                        self._send_json(400, {"ok": False, "error": "invalid_payload_size"})
                        return
                    raw_pair = self.rfile.read(length) if length > 0 else b""
                    if parent.pairing_cb is None:
                        self._send_json(403, {"ok": False, "error": "pairing_not_active"})
                        return
                    pair_body: Dict[str, Any] = {}
                    if raw_pair:
                        try:
                            parsed = json.loads(raw_pair.decode("utf-8"))
                            if isinstance(parsed, dict):
                                pair_body = parsed
                            else:
                                self._send_json(400, {"ok": False, "error": "invalid_json"})
                                return
                        except Exception:
                            self._send_json(400, {"ok": False, "error": "invalid_json"})
                            return
                    step = "hello" if req_path == "/api/pair/hello" else "finish"
                    try:
                        code, pair_res = parent.pairing_cb(step, client_ip, pair_body)
                        self._send_json(int(code), pair_res)
                    except TimeoutError:
                        self._send_json(504, {"ok": False, "error": "pairing_timeout"})
                    except Exception as exc:
                        logger.warning("POST %s error: %s", req_path, exc)
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return

                if req_path not in ("/api/control", "/api/update"):
                    self._send_json(404, {"error": "not_found"})
                    return
                if not self._check_auth():
                    self._drain_body(length)
                    err_code = "api_token_not_configured" if not parent.has_any_auth_token() else "unauthorized"
                    self._send_json(401, {"error": err_code})
                    return

                if req_path == "/api/update":
                    max_update_bytes = 2 * 1024 * 1024
                    if length <= 0 or length > max_update_bytes:
                        self._send_json(400, {"error": "invalid_payload_size"})
                        return
                    raw = self.rfile.read(length)
                    cmd = {
                        "action": "apply_update",
                        "tar_bytes": raw,
                        "expected_sha256": (self.headers.get("X-Update-Sha256") or "").strip().lower(),
                        "target_version": (self.headers.get("X-Update-Version") or "").strip(),
                    }
                    try:
                        result = parent.dispatch_cmd_cb(cmd)
                        code = int(result.get("status_code") or (200 if result.get("ok", True) else 400))
                        self._send_json(code, result)
                    except TimeoutError:
                        self._send_json(504, {"error": "update_timeout"})
                    except Exception as exc:
                        logger.warning("POST /api/update error: %s", exc)
                        self._send_json(500, {"error": str(exc)})
                    return

                if length <= 0 or length > 16384:
                    self._send_json(400, {"error": "invalid_payload_size"})
                    return

                raw = self.rfile.read(length)
                try:
                    cmd = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(cmd, dict) or not cmd.get("action"):
                    self._send_json(400, {"error": "missing_action"})
                    return

                try:
                    result = parent.dispatch_cmd_cb(cmd)
                    code = int(result.get("status_code") or (200 if result.get("ok", True) else 400))
                    self._send_json(code, result)
                except TimeoutError:
                    self._send_json(504, {"error": "command_timeout"})
                except Exception as exc:
                    logger.warning("POST /api/control error: %s", exc)
                    self._send_json(500, {"error": str(exc)})

        self._httpd = _Server((self.host, self.port), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="kindle-api-http", daemon=True)
        self._thread.start()
        logger.info("HTTP device API listening on %s:%s", self.host, self.server_port)

    def stop(self) -> None:
        """Shutdown HTTP server cleanly."""
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
