#!/usr/bin/env python3
"""Interactive Multi-Page Home Assistant Touch-Dashboard for Kindle PW2."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import math
import os
import py_compile
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import libevdev  # type: ignore[import-not-found]
except ImportError:  # Allows importing logic in offline unit tests on non-Linux hosts
    libevdev = None

from PIL import Image

BIN_DIR = os.path.dirname(os.path.abspath(__file__))
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import device_server  # noqa: E402
import eink_renderer  # noqa: E402
import ha_client  # noqa: E402
import i18n  # noqa: E402
import pattern_lock  # noqa: E402
import wifi_locator  # noqa: E402
import wifi_scanner  # noqa: E402

WIDTH = eink_renderer.WIDTH
HEIGHT = eink_renderer.HEIGHT
PID_FILE = "/tmp/ha_dashboard_touch.pid"
OUT_PNG = "/tmp/ha_dashboard_touch.png"
SLEEP_OUT_PNG = "/tmp/ha_dashboard_sleep.png"
SLEEP_LOVELACE_CACHE = "/tmp/ha_dashboard_sleep_lovelace.json"
SLEEP_STARTED_FILE = "/tmp/ha_dashboard_sleep_started.ts"
EXIT_SWITCH_TO_INTERACTIVE = 10
TELEMETRY_EVENT = "kindle_ha_dashboard_telemetry"
SW_VERSION = "1.9.0"

HISTORY_CACHE_TTL = 60.0
HISTORY_CACHE_MAX_ENTRIES = 16

UPDATE_MAX_FILES = 64
UPDATE_MAX_UNPACKED_BYTES = 8 * 1024 * 1024
UPDATE_PROTECTED_FILES = frozenset({"config.sh", "ha_profiles.json", "wifi_points.json", "autostart", ".env", ".env.example"})
_UPDATE_ALLOWED_FILE_RE = re.compile(
    r"^(?:config\.xml|menu\.json|bin/[A-Za-z0-9_.-]+\.(?:py|sh)|fonts/[A-Za-z0-9_.-]+\.(?:ttf|otf))$"
)


def validate_and_apply_update_tar(
    tar_bytes: bytes,
    target_dir: str,
    expected_sha256: str = "",
) -> List[str]:
    """Validate a gzipped Kindle app update bundle, pre-flight check syntax, and install atomically.

    Never overwrites user configuration (config.sh, ha_profiles.json, autostart).
    Restores all backed-up files if any write fails midway.
    """
    if not tar_bytes:
        raise ValueError("Empty update archive")
    actual_sha = hashlib.sha256(tar_bytes).hexdigest()
    exp = (expected_sha256 or "").strip().lower()
    if exp:
        if not re.fullmatch(r"[0-9a-f]{64}", exp):
            raise ValueError("Invalid SHA-256 header format")
        if not hmac.compare_digest(actual_sha, exp):
            raise ValueError("Update archive SHA-256 mismatch")

    staged: Dict[str, bytes] = {}
    total_size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(f"Unsupported archive entry type: {member.name}")
                rel = member.name.replace("\\", "/")
                while rel.startswith("./"):
                    rel = rel[2:]
                if rel.startswith("/") or ".." in rel.split("/"):
                    raise ValueError(f"Invalid archive path: {member.name}")
                if rel in UPDATE_PROTECTED_FILES or os.path.basename(rel) in UPDATE_PROTECTED_FILES:
                    raise ValueError(f"Refusing to overwrite protected file: {rel}")
                if not _UPDATE_ALLOWED_FILE_RE.fullmatch(rel):
                    raise ValueError(f"Disallowed file in update bundle: {rel}")
                if len(staged) >= UPDATE_MAX_FILES:
                    raise ValueError("Too many files in update archive")
                fh = tf.extractfile(member)
                if fh is None:
                    raise ValueError(f"Unreadable archive entry: {rel}")
                data = fh.read(UPDATE_MAX_UNPACKED_BYTES + 1)
                total_size += len(data)
                if total_size > UPDATE_MAX_UNPACKED_BYTES:
                    raise ValueError("Update archive exceeds maximum unpacked size")
                if rel.endswith(".sh"):
                    data = data.replace(b"\r\n", b"\n")
                staged[rel] = data
    except tarfile.TarError as exc:
        raise ValueError(f"Invalid tar.gz archive: {exc}") from exc

    if "bin/touch_dashboard.py" not in staged or "bin/dashboard.sh" not in staged:
        raise ValueError("Update bundle missing required core files (bin/touch_dashboard.py, bin/dashboard.sh)")

    stage_dir = tempfile.mkdtemp(prefix="ha_update_stage_")
    try:
        for rel, data in staged.items():
            sp = os.path.join(stage_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            with open(sp, "wb") as out_f:
                out_f.write(data)
            if rel.endswith(".py"):
                try:
                    py_compile.compile(sp, cfile=sp + "c", doraise=True)
                except py_compile.PyCompileError as exc:
                    raise ValueError(f"Python syntax check failed for {rel}: {exc}") from exc
            elif rel.endswith(".json"):
                try:
                    json.loads(data.decode("utf-8"))
                except Exception as exc:
                    raise ValueError(f"Invalid JSON in {rel}: {exc}") from exc
            elif rel.endswith(".sh") and os.path.exists("/bin/sh"):
                res = subprocess.run(
                    ["/bin/sh", "-n", sp],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                if res.returncode != 0:
                    err = res.stderr.decode("utf-8", errors="ignore").strip()
                    raise ValueError(f"Shell syntax check failed for {rel}: {err}")

        backups: Dict[str, Optional[bytes]] = {}
        written: List[str] = []
        for rel in staged:
            dest = os.path.join(target_dir, *rel.split("/"))
            if os.path.exists(dest):
                with open(dest, "rb") as cur_f:
                    backups[dest] = cur_f.read()
            else:
                backups[dest] = None

        try:
            for rel, data in staged.items():
                dest = os.path.join(target_dir, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                common.atomic_write_bytes(dest, data)
                if rel.endswith(".sh") and os.name != "nt":
                    os.chmod(dest, 0o755)
                written.append(dest)
        except Exception:
            for dest in reversed(written):
                prev = backups.get(dest)
                try:
                    if prev is None:
                        if os.path.exists(dest):
                            os.remove(dest)
                    else:
                        common.atomic_write_bytes(dest, prev)
                except Exception:
                    pass
            raise
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    return sorted(staged.keys())


def get_frontlight() -> int:
    """Read current frontlight intensity."""
    val = common.run_cmd(["lipc-get-prop", "com.lab126.powerd", "flIntensity"])
    try:
        return int(val)
    except Exception:
        return 0


def set_frontlight(level: int, max_level: int = 24) -> int:
    """Set Kindle frontlight intensity clamped to 0..max_level."""
    clamped = max(0, min(max(1, int(max_level)), int(level)))
    subprocess.call(
        ["lipc-set-prop", "-i", "com.lab126.powerd", "flIntensity", str(clamped)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return clamped


def classify_gesture(down_x: int, down_y: int, cur_x: int, cur_y: int, swipe_px: int = 90) -> str:
    """Classify a finger press-release into swipe_left, swipe_right, or tap."""
    dx = cur_x - down_x
    dy = cur_y - down_y
    if dx <= -swipe_px and abs(dx) > abs(dy) * 1.3:
        return "swipe_left"
    if dx >= swipe_px and abs(dx) > abs(dy) * 1.3:
        return "swipe_right"
    return "tap"


def cycle_hours(current_hours: int) -> int:
    """Cycle chart timeframe 6 -> 24 -> 48 -> 6 hours."""
    order = (6, 24, 48)
    try:
        idx = order.index(int(current_hours))
        return order[(idx + 1) % len(order)]
    except ValueError:
        return 24


class TouchDashboardApp:
    """Multi-page Lovelace-backed E-Ink Touch Dashboard with swipe & native charts."""

    def __init__(self, cfg_path: str = common.CFG_FILE) -> None:
        self.cfg_path = cfg_path
        self.cfg = common.parse_config(cfg_path)
        max_bytes = int(self.cfg.get("LOG_MAX_BYTES", common.DEFAULT_LOG_MAX_BYTES) or common.DEFAULT_LOG_MAX_BYTES)
        self.logger = common.setup_logging(
            "ha_dashboard",
            log_file=self.cfg.get("LOG_FILE") or common.DEFAULT_LOG_FILE,
            max_bytes=max_bytes,
        )
        self.fbink_bin = common.find_fbink(self.cfg.get("FBINK_BIN", ""))
        self.display_info = common.detect_display_info(self.fbink_bin, self.cfg)
        self.width = int(self.display_info["width"])
        self.height = int(self.display_info["height"])
        self.swipe_px = max(60, int(round(90.0 * self.width / float(WIDTH))))
        try:
            self.frontlight_max = max(1, int(self.cfg.get("FRONTLIGHT_MAX", "24") or 24))
        except Exception:
            self.frontlight_max = 24
        self.touch_device, self.touch_bounds = common.detect_touch_device(self.cfg.get("TOUCH_DEVICE", ""))
        raw_name = str(self.display_info.get("device_name") or "Kindle").strip()
        self.model_name = raw_name if raw_name.lower().startswith("kindle") else f"Kindle {raw_name}"

        self.ui_lang = self._normalize_ui_lang(self.cfg.get("UI_LANG", i18n.DEFAULT_LANG))
        self.renderer = eink_renderer.EinkDashboardRenderer(width=self.width, height=self.height, lang=self.ui_lang)
        self.views: List[Dict[str, Any]] = []
        self.view_idx = 0
        self.states: Dict[str, Dict[str, Any]] = {}
        self.history_cache: Dict[Tuple[int, int, Tuple[str, ...]], Tuple[float, Dict[str, List[Tuple[float, float]]]]] = {}
        self.chart_hours: Dict[str, int] = {}
        self.hit_boxes: List[eink_renderer.HitBox] = []
        self.last_action = i18n.t(self.ui_lang, "ready")
        self.ha_sync_str = "--:--:--"
        self.partial_count = 0
        self.running = True
        self.paused_ui = False
        self.grabbed_dev: Any = None
        self.show_controls = str(self.cfg.get("SHOW_CONTROLS", "1")).strip() != "0"
        self.sleep_dashboard_path = str(self.cfg.get("SLEEP_DASHBOARD_PATH", "") or "").strip()
        self.allow_remote_update = str(self.cfg.get("ALLOW_REMOTE_UPDATE", "0")).strip() == "1"
        self._pending_sleep_handoff = False
        self._pending_reboot = False
        self._pending_restart = False
        self._pending_pattern_enroll = False
        self.lock_mode = self._normalize_lock_mode(self.cfg.get("LOCK_MODE", "off"))
        try:
            self.lock_timeout_sec = max(15, min(600, int(self.cfg.get("LOCK_TIMEOUT_SEC", "60") or 60)))
        except Exception:
            self.lock_timeout_sec = 60
        self.lock_hash = str(self.cfg.get("LOCK_PATTERN_HASH", "") or "").strip()
        self.unlocked_until = 0.0
        self.lock_screen_active = self.is_lock_enabled() and self.lock_mode == "full"
        self.pending_gesture: Optional[Tuple[int, int, int, int]] = None
        self.failed_attempts = 0
        self.lockout_until = 0.0
        self.lock_feedback_msg = ""
        self.clients_screen_active = False
        self.menu_screen_active = False
        self.menu_submenu = "main"
        self.profiles_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "ha_profiles.json")
        self.ip_filter_mode = self._normalize_ip_filter_mode(self.cfg.get("IP_FILTER_MODE", "blacklist"))
        self.allowed_ips = common.parse_ip_list(self.cfg.get("ALLOWED_IPS", ""))
        self.blocked_ips = common.parse_ip_list(self.cfg.get("BLOCKED_IPS", ""))
        self.ha_profiles = common.load_ha_profiles(self.profiles_path)
        self._seed_current_ha_profile()
        self._cmd_queue: "queue.Queue[Tuple[Dict[str, Any], threading.Event, Dict[str, Any]]]" = queue.Queue()
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None
        self._status_lock = threading.Lock()
        self._status_snapshot: Dict[str, Any] = {}
        self._api_server: Optional[device_server.KindleApiServer] = None
        self._mdns: Optional[device_server.MdnsAnnouncer] = None
        self._wlan_iface = common.detect_wlan_iface()
        ip, mac = device_server.get_wlan_info(self._wlan_iface)
        self._ip = ip
        self._mac = mac
        self._device_id = device_server.get_device_id(mac)
        # Modular on-device 3D Wi-Fi tracking (Router = 0,0,0)
        self.wifi_tracking_enabled = str(self.cfg.get("WIFI_TRACKING_ENABLED", "0")).strip() == "1"
        try:
            self.wifi_tracking_interval_sec = wifi_locator.validate_tracking_interval(
                self.cfg.get("WIFI_TRACKING_INTERVAL_SEC", "60")
            )
        except Exception:
            self.wifi_tracking_interval_sec = 60
        self.wifi_tracking_sleep = str(self.cfg.get("WIFI_TRACKING_SLEEP", "0")).strip() == "1"
        self.wifi_scanner = wifi_scanner.WifiScanner(iface=self._wlan_iface)
        wifi_pts_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "wifi_points.json")
        self.wifi_locator = wifi_locator.WifiLocator(points_file=wifi_pts_path)
        self._wifi_lock = threading.Lock()
        self._wifi_capture_role = "none"  # none | router | +x | -x | +y | -y
        self._wifi_points_page = 0
        self._wifi_capture: Dict[str, Any] = {"active": False}
        self._wifi_pad: Dict[str, Any] = {"active": False}
        self._wifi_capture_stop = threading.Event()
        self._wifi_redraw_pending = False
        self._wifi_tracker_stop = threading.Event()
        self._wifi_tracker_wake = threading.Event()
        self._wifi_tracker_thread: Optional[threading.Thread] = None
        self.logger.info(
            "Hardware detected: %s (%sx%s), fbink=%s, touch=%s bounds=%s, wlan=%s",
            self.model_name,
            self.width,
            self.height,
            self.fbink_bin,
            self.touch_device,
            self.touch_bounds,
            self._wlan_iface,
        )

    def _prune_history_cache(self, now: float) -> None:
        """Evict expired entries and enforce bounded RAM cache size."""
        expired = [k for k, (ts, _) in self.history_cache.items() if (now - ts) >= HISTORY_CACHE_TTL]
        for k in expired:
            del self.history_cache[k]

        if len(self.history_cache) > HISTORY_CACHE_MAX_ENTRIES:
            ordered = sorted(self.history_cache.items(), key=lambda item: item[1][0])
            excess = len(self.history_cache) - HISTORY_CACHE_MAX_ENTRIES
            for k, _ in ordered[:excess]:
                del self.history_cache[k]

    def load_data(
        self,
        force_config: bool = False,
        force_history: bool = False,
        dash_path: Optional[str] = None,
        cache_path: str = ha_client.LOVELACE_CACHE,
    ) -> None:
        """Fetch Lovelace views, entity states, and chart history for current view."""
        base_url = self.cfg["HA_URL"]
        token = self.cfg["HA_TOKEN"]
        target_dash = dash_path if dash_path is not None else self.cfg["HA_DASHBOARD_PATH"]

        if force_config or not self.views:
            try:
                lovelace = ha_client.fetch_lovelace_config(
                    base_url, token, url_path=target_dash, cache_path=cache_path
                )
                views = (lovelace or {}).get("views") or []
                if views:
                    self.views = views
            except Exception as exc:
                self.logger.warning("Dashboard load error: %s", exc)
                self.last_action = i18n.t(self.ui_lang, "load_error", err=type(exc).__name__)

        if not self.views:
            self.views = [{"title": "Offline", "cards": [{"type": "heading", "heading": i18n.t(self.ui_lang, "no_dashboard")}]}]

        self.view_idx = max(0, min(self.view_idx, len(self.views) - 1))

        try:
            self.states = ha_client.fetch_states(base_url, token)
            self.ha_sync_str = time.strftime("%H:%M:%S")
        except Exception as exc:
            self.logger.warning("HA states error: %s", exc)
            self.last_action = i18n.t(self.ui_lang, "states_error", err=type(exc).__name__)

        self.load_view_history(force=force_history)

    def load_view_history(self, force: bool = False) -> Dict[str, List[Tuple[float, float]]]:
        """Fetch or reuse TTL-cached history for all chart cards in the active view."""
        if not self.views:
            return {}
        view = self.views[self.view_idx]
        charts = eink_renderer.collect_view_chart_entities(view)
        if not charts:
            return {}

        merged: Dict[str, List[Tuple[float, float]]] = {}
        now = time.time()
        self._prune_history_cache(now)
        base_url = self.cfg["HA_URL"]
        token = self.cfg["HA_TOKEN"]

        by_hours: Dict[int, List[str]] = {}
        for key, def_h, eids in charts:
            h = int(self.chart_hours.get(key, def_h))
            by_hours.setdefault(h, []).extend(eids)

        for h, eids in by_hours.items():
            uniq = tuple(sorted(set(eids)))
            ckey = (self.view_idx, h, uniq)
            cached = self.history_cache.get(ckey)
            if not force and cached and (now - cached[0]) < HISTORY_CACHE_TTL:
                merged.update(cached[1])
                continue
            try:
                hist = ha_client.fetch_history(base_url, token, uniq, hours=h)
                self.history_cache[ckey] = (now, hist)
                self._prune_history_cache(now)
                merged.update(hist)
            except Exception as exc:
                self.logger.warning("History fetch failed (%sh, %d entities): %s", h, len(uniq), exc)
                if cached:
                    merged.update(cached[1])
        return merged

    def _normalize_ui_lang(self, lang: str) -> str:
        return i18n.normalize_lang(lang)

    def _normalize_lock_mode(self, mode: str) -> str:
        try:
            return common.validate_lock_mode(mode)
        except ValueError:
            return "off"

    def is_lock_enabled(self) -> bool:
        """Return True when a pattern hash is configured and lock_mode is not 'off'."""
        return bool(self.lock_hash) and self.lock_mode in ("control", "full")

    def is_unlocked(self, now: Optional[float] = None) -> bool:
        """Return True when lock is disabled or temporary unlock window is still valid."""
        if not self.is_lock_enabled():
            return True
        cur = time.time() if now is None else now
        return cur < self.unlocked_until

    @staticmethod
    def _normalize_ip_filter_mode(raw: Any) -> str:
        try:
            return common.validate_ip_filter_mode(str(raw or "blacklist"))
        except ValueError:
            return "blacklist"

    def _seed_current_ha_profile(self) -> None:
        """Ensure the currently active HA_URL/token is remembered in ha_profiles.json."""
        cur_url = str(self.cfg.get("HA_URL", "") or "").strip()
        if not cur_url:
            return
        host = common.extract_host_from_url(cur_url)
        if not host:
            return
        cur_token = str(self.cfg.get("HA_TOKEN", "") or "").strip()
        cur_dash = str(self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard") or "kindle-dashboard").strip()
        existing = self.ha_profiles.get(host)
        if existing and existing.get("url") == cur_url.rstrip("/") and (existing.get("token") == cur_token or not cur_token):
            return
        if existing and not cur_token:
            cur_token = existing.get("token", "")
        self.ha_profiles[host] = {
            "url": cur_url.rstrip("/"),
            "token": cur_token,
            "dashboard_path": cur_dash,
        }
        if cur_token:
            try:
                common.save_ha_profiles(self.ha_profiles, self.profiles_path)
            except Exception as exc:
                self.logger.warning("Failed to seed ha_profiles.json: %s", exc)

    def _is_ip_allowed(self, ip: str) -> bool:
        if ip in ("127.0.0.1", "::1"):
            return True
        if ip in self.blocked_ips:
            return False
        if self.ip_filter_mode == "allowlist":
            return ip in self.allowed_ips
        return True

    def _sync_ip_policy(self) -> None:
        if self._api_server is not None:
            self._api_server.set_ip_policy(
                mode=self.ip_filter_mode,
                allowed_ips=self.allowed_ips,
                blocked_ips=self.blocked_ips,
            )

    def _build_client_entries(self) -> List[Dict[str, Any]]:
        """Combine seen API clients, IP filter lists, and saved HA profiles for UI display."""
        self.ha_profiles = common.load_ha_profiles(self.profiles_path)
        self._seed_current_ha_profile()

        seen_map: Dict[str, Dict[str, Any]] = {}
        if self._api_server is not None:
            for ip_key, item in self._api_server.get_seen_clients().items():
                ip = str(item.get("ip") or ip_key or "").strip()
                if ip and ip not in ("127.0.0.1", "::1"):
                    seen_map[ip] = item

        active_url = str(self.cfg.get("HA_URL", "") or "").strip().rstrip("/")
        active_host = common.extract_host_from_url(active_url)

        all_hosts: List[str] = []
        for candidate in (
            ([active_host] if active_host else [])
            + list(seen_map.keys())
            + list(self.ha_profiles.keys())
            + list(self.allowed_ips)
            + list(self.blocked_ips)
        ):
            if candidate and candidate not in ("127.0.0.1", "::1") and candidate not in all_hosts:
                all_hosts.append(candidate)

        now = time.time()
        entries: List[Dict[str, Any]] = []
        for host in all_hosts:
            seen = seen_map.get(host)
            profile = self.ha_profiles.get(host) or {}
            is_active = bool(active_host and host == active_host)
            if profile.get("url"):
                ha_url = str(profile["url"])
            elif is_active and active_url:
                ha_url = active_url
            else:
                ha_url = f"http://{host}:8123"
            has_token = bool(profile.get("token")) or (is_active and bool(str(self.cfg.get("HA_TOKEN", "") or "").strip()))
            last_seen_ts = float(seen["last_seen"]) if seen and seen.get("last_seen") is not None else None
            age_sec = int(max(0.0, now - last_seen_ts)) if last_seen_ts is not None else None
            entries.append(
                {
                    "ip": host,
                    "allowed": self._is_ip_allowed(host),
                    "is_active_ha": is_active,
                    "has_token": has_token,
                    "last_seen_age_sec": age_sec,
                    "last_seen_ts": last_seen_ts or 0.0,
                    "ha_url": ha_url,
                }
            )

        entries.sort(key=lambda e: (not e["is_active_ha"], -e["last_seen_ts"], e["ip"]))
        return entries

    def _switch_ha_host(self, host: str) -> None:
        """Switch active HA_URL/HA_TOKEN to a known IP or saved HA profile."""
        self.ha_profiles = common.load_ha_profiles(self.profiles_path)
        self._seed_current_ha_profile()

        profile = self.ha_profiles.get(host)
        if profile:
            target_url = str(profile.get("url") or f"http://{host}:8123").rstrip("/")
            target_token = str(profile.get("token") or "").strip()
            target_dash = str(profile.get("dashboard_path") or self.cfg.get("HA_DASHBOARD_PATH") or "kindle-dashboard").strip()
        else:
            target_url = f"http://{host}:8123"
            target_token = ""
            target_dash = str(self.cfg.get("HA_DASHBOARD_PATH") or "kindle-dashboard").strip()

        target_url = common.validate_ha_url(target_url)

        # Ensure the selected HA host is permitted by the local IP filter
        try:
            ip_norm = common.validate_ip_address(host)
            if ip_norm in self.blocked_ips:
                self.blocked_ips = [x for x in self.blocked_ips if x != ip_norm]
            if self.ip_filter_mode == "allowlist" and ip_norm not in self.allowed_ips:
                self.allowed_ips.append(ip_norm)
        except ValueError:
            pass

        self.cfg["HA_URL"] = target_url
        self.cfg["HA_TOKEN"] = target_token
        self.cfg["HA_DASHBOARD_PATH"] = target_dash
        self.cfg["ALLOWED_IPS"] = ",".join(self.allowed_ips)
        self.cfg["BLOCKED_IPS"] = ",".join(self.blocked_ips)
        common.update_config_values(
            {
                "HA_URL": target_url,
                "HA_TOKEN": target_token,
                "HA_DASHBOARD_PATH": target_dash,
                "ALLOWED_IPS": self.cfg["ALLOWED_IPS"],
                "BLOCKED_IPS": self.cfg["BLOCKED_IPS"],
            },
            self.cfg_path,
        )
        self._sync_ip_policy()

        # Clear stale Lovelace cache from previous Home Assistant instance
        try:
            if os.path.exists(ha_client.LOVELACE_CACHE):
                os.remove(ha_client.LOVELACE_CACHE)
        except OSError:
            pass

        self.history_cache.clear()
        self.views = []
        self.states = {}
        self.view_idx = 0
        self.clients_screen_active = False
        self.menu_screen_active = False
        self.menu_submenu = "main"
        self.load_data(force_config=True, force_history=True)
        if target_token:
            self.last_action = i18n.t(self.ui_lang, "clients_switched_ha", host=target_url)
        else:
            self.last_action = i18n.t(self.ui_lang, "clients_switched_ha_notoken", host=target_url)

    def _sync_sleep_settings_from_ha(self, states: Dict[str, Dict[str, Any]]) -> bool:
        """Pull desired sleep mode/dashboard/interval from HA entity attributes on wakeup.

        Returns True if HA explicitly requested switching back to Interactive Dashboard.
        """
        sleep_started_ts = 0.0
        try:
            if os.path.exists(SLEEP_STARTED_FILE):
                with open(SLEEP_STARTED_FILE, "r", encoding="ascii", errors="ignore") as fh:
                    sleep_started_ts = float(fh.read().strip() or "0")
        except Exception:
            sleep_started_ts = 0.0

        my_id = (self._device_id or "").strip().upper()
        matched: Optional[Dict[str, Any]] = None
        for st in states.values():
            attrs = st.get("attributes") if isinstance(st, dict) else None
            if not isinstance(attrs, dict):
                continue
            dev_id = str(attrs.get("kindle_device_id") or "").strip().upper()
            if dev_id and my_id and dev_id == my_id:
                matched = st
                break
        if matched is None:
            return False

        attrs = matched.get("attributes") or {}
        updates: Dict[str, str] = {}
        try:
            settings_ts = float(attrs.get("kindle_sleep_settings_ts") or 0.0)
        except (TypeError, ValueError):
            settings_ts = 0.0

        if settings_ts > sleep_started_ts:
            raw_dash = str(attrs.get("kindle_sleep_dashboard") or "").strip()
            if raw_dash:
                try:
                    clean_dash = common.validate_dashboard_path(raw_dash)
                    if clean_dash != self.sleep_dashboard_path:
                        self.sleep_dashboard_path = clean_dash
                        self.cfg["SLEEP_DASHBOARD_PATH"] = clean_dash
                        updates["SLEEP_DASHBOARD_PATH"] = clean_dash
                except ValueError:
                    pass
            raw_iv = attrs.get("kindle_sleep_interval_sec")
            if raw_iv is not None:
                try:
                    iv = max(60, min(86400, int(raw_iv)))
                    if str(iv) != str(self.cfg.get("SLEEP_INTERVAL_SEC", "")):
                        self.cfg["SLEEP_INTERVAL_SEC"] = str(iv)
                        updates["SLEEP_INTERVAL_SEC"] = str(iv)
                except (TypeError, ValueError):
                    pass
            if updates:
                try:
                    common.update_config_values(updates, self.cfg_path)
                    self.logger.info("Applied HA wakeup sleep settings: %s", updates)
                except Exception as exc:
                    self.logger.warning("Failed saving HA wakeup settings: %s", exc)

        try:
            mode_ts = float(attrs.get("kindle_sleep_updated_ts") or 0.0)
        except (TypeError, ValueError):
            mode_ts = 0.0
        state_val = str(matched.get("state") or "").strip().lower()
        self.logger.info(
            "HA wakeup entity matched (id=%s state=%s mode_ts=%.0f started_ts=%.0f settings_ts=%.0f)",
            my_id,
            state_val,
            mode_ts,
            sleep_started_ts,
            settings_ts,
        )
        if state_val == "off" and mode_ts > sleep_started_ts:
            self.logger.info("HA sleep_mode turned off (ts=%.0f > %.0f) -> returning to Interactive", mode_ts, sleep_started_ts)
            return True
        return False

    def _wake_main_loop(self, wifi_redraw: bool = False) -> None:
        if wifi_redraw:
            self._wifi_redraw_pending = True
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"w")
            except OSError:
                pass

    def _push_wifi_event_to_ha(
        self,
        fix: Optional[Dict[str, Any]] = None,
        captured_point: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Push latest on-device 3D Wi-Fi fix and/or captured point summary to HA."""
        base_url = str(self.cfg.get("HA_URL") or "").strip()
        token = str(self.cfg.get("HA_TOKEN") or "").strip()
        if not base_url or not token or not self._device_id:
            return False
        payload: Dict[str, Any] = {
            "device_id": self._device_id,
            "wifi_tracking_enabled": bool(self.wifi_tracking_enabled),
            "wifi_tracking_interval_sec": int(self.wifi_tracking_interval_sec),
            "wifi_tracking_sleep": bool(self.wifi_tracking_sleep),
            "wifi_points": self.wifi_locator.list_points_summary(),
            "wifi_links": list(self.wifi_locator.links),
            "wifi_checklist": self.wifi_locator.calibration_checklist(),
            "wifi_device_char": dict(self.wifi_locator.device_char),
        }
        if fix is not None:
            payload["wifi_pos"] = dict(fix)
        if captured_point is not None:
            payload["wifi_point_captured"] = dict(captured_point)
        try:
            ha_client.fire_event(base_url, token, TELEMETRY_EVENT, payload, timeout=5.0)
            return True
        except Exception as exc:
            self.logger.debug("Failed pushing Wi-Fi 3D telemetry to HA: %s", exc)
            return False

    def _start_wifi_tracker(self) -> None:
        if self._wifi_tracker_thread is not None:
            return
        self._wifi_tracker_stop.clear()
        self._wifi_tracker_thread = threading.Thread(
            target=self._wifi_tracker_loop, name="wifi-3d-tracker", daemon=True
        )
        self._wifi_tracker_thread.start()

    def _stop_wifi_tracker(self) -> None:
        self._wifi_capture_stop.set()
        self._wifi_tracker_stop.set()
        self._wifi_tracker_wake.set()
        if self._wifi_tracker_thread is not None:
            self._wifi_tracker_thread.join(timeout=2.0)
            self._wifi_tracker_thread = None

    def _wifi_tracker_loop(self) -> None:
        """Periodic background burst5_tsf tracking thread (non-blocking for E-Ink UI)."""
        while not self._wifi_tracker_stop.is_set() and self.running:
            if not self.wifi_tracking_enabled or self._wifi_capture.get("active"):
                self._wifi_tracker_wake.wait(timeout=2.0)
                self._wifi_tracker_wake.clear()
                continue
            t0 = time.time()
            try:
                scan = self.wifi_scanner.scan_burst(stop_event=self._wifi_tracker_stop)
                if not self._wifi_tracker_stop.is_set() and scan.get("vec"):
                    with self._wifi_lock:
                        fix = self.wifi_locator.estimate_position(scan, log_raw=True)
                    self._push_wifi_event_to_ha(fix=fix)
                    if self.menu_screen_active and self.menu_submenu == "wifi":
                        self._wake_main_loop(wifi_redraw=True)
            except Exception as exc:
                self.logger.debug("Background Wi-Fi tracking scan failed: %s", exc)
            rem = max(1.0, float(self.wifi_tracking_interval_sec) - (time.time() - t0))
            self._wifi_tracker_wake.wait(timeout=rem)
            self._wifi_tracker_wake.clear()

    def _wifi_capture_role_params(self) -> Tuple[bool, str]:
        role = self._wifi_capture_role
        if role == "router":
            return True, "none"
        if role in ("+x", "-x", "+y", "-y"):
            return False, role
        return False, "none"

    def _start_wifi_simple_capture(self) -> None:
        if self._wifi_capture.get("active"):
            return
        self._wifi_capture_stop.clear()
        is_router, axis_lock = self._wifi_capture_role_params()
        self._wifi_capture = {
            "active": True,
            "kind": "simple",
            "phase": "scanning",
            "message": i18n.t(self.ui_lang, "wifi_step_countdown", rem=4),
        }

        def _worker() -> None:
            last_phase = ""

            def _prog(phase: str, rem: int, _total: int, done: int) -> None:
                nonlocal last_phase
                if phase == "countdown":
                    msg = i18n.t(self.ui_lang, "wifi_step_countdown", rem=rem)
                else:
                    msg = i18n.t(self.ui_lang, "wifi_step_scanning_simple", rem=rem, n=done)
                self._wifi_capture["message"] = msg
                # Redraw E-Ink on phase transitions and every ~3 bursts to avoid excessive flashing
                if phase != last_phase or (phase == "scanning" and done in (0, 3, 6, 9)):
                    last_phase = phase
                    self._wake_main_loop(wifi_redraw=True)

            cap = self.wifi_scanner.capture_simple_point(
                duration_sec=wifi_scanner.DEFAULT_SIMPLE_DURATION_SEC,
                progress_cb=_prog,
                stop_event=self._wifi_capture_stop,
            )
            if cap.get("cancelled"):
                self._wifi_capture = {"active": False}
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_cancelled")
            else:
                with self._wifi_lock:
                    pt = self.wifi_locator.add_point(cap, axis_lock=axis_lock, is_router=is_router)
                    fix = self.wifi_locator.estimate_position({"vec": cap["vec"], "connected_phys": cap.get("connected_phys"), "connected_rssi": cap.get("connected_rssi")}, log_raw=False)
                self._push_wifi_event_to_ha(fix=fix, captured_point=pt)
                self._wifi_capture = {"active": False}
                self._wifi_capture_role = "none"
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_saved", name=pt["name"])
                if not pt.get("is_router") and len(self.wifi_locator.points) >= 2:
                    self._open_wifi_numpad(str(pt["id"]))
            self._wake_main_loop(wifi_redraw=True)

        threading.Thread(target=_worker, name="wifi-cap-simple", daemon=True).start()

    def _start_wifi_rotation_capture(self) -> None:
        if self._wifi_capture.get("active"):
            return
        self._wifi_capture_stop.clear()
        is_router, axis_lock = self._wifi_capture_role_params()
        self._wifi_capture = {
            "active": True,
            "kind": "rotation_90",
            "phase": "waiting_step",
            "step_idx": 0,
            "steps": [],
            "is_router": is_router,
            "axis_lock": axis_lock,
            "message": i18n.t(self.ui_lang, "wifi_step_ready_rot", idx=1, lbl=wifi_scanner.ROTATION_STEPS_BASE[0]),
        }

    def _run_wifi_rotation_step(self, step_label: str, is_upright: bool = False) -> None:
        if not self._wifi_capture.get("active"):
            return
        self._wifi_capture["phase"] = "scanning"
        self._wifi_capture["message"] = i18n.t(self.ui_lang, "wifi_step_countdown", rem=4)

        def _worker() -> None:
            last_phase = ""

            def _prog(phase: str, rem: int, total: int, done: int) -> None:
                nonlocal last_phase
                if phase == "countdown":
                    msg = i18n.t(self.ui_lang, "wifi_step_countdown", rem=rem)
                else:
                    msg = i18n.t(self.ui_lang, "wifi_step_scanning_rot", lbl=step_label, done=done + 1, total=total)
                self._wifi_capture["message"] = msg
                if phase != last_phase:
                    last_phase = phase
                    self._wake_main_loop(wifi_redraw=True)

            res = self.wifi_scanner.capture_rotation_step(
                step_label=step_label,
                progress_cb=_prog,
                stop_event=self._wifi_capture_stop,
            )
            if res.get("cancelled") or not self._wifi_capture.get("active"):
                self._wifi_capture = {"active": False}
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_cancelled")
                self._wake_main_loop(wifi_redraw=True)
                return

            self._wifi_capture.setdefault("steps", []).append(res)
            if is_upright:
                self._finish_wifi_rotation_capture()
                return

            next_idx = int(self._wifi_capture.get("step_idx", 0)) + 1
            self._wifi_capture["step_idx"] = next_idx
            if next_idx < len(wifi_scanner.ROTATION_STEPS_BASE):
                lbl = wifi_scanner.ROTATION_STEPS_BASE[next_idx]
                self._wifi_capture["phase"] = "waiting_step"
                self._wifi_capture["message"] = i18n.t(self.ui_lang, "wifi_step_ready_rot", idx=next_idx + 1, lbl=lbl)
            else:
                self._wifi_capture["phase"] = "waiting_upright"
                self._wifi_capture["message"] = i18n.t(self.ui_lang, "wifi_step_done_rot")
            self._wake_main_loop(wifi_redraw=True)

        threading.Thread(target=_worker, name="wifi-cap-rot", daemon=True).start()

    def _finish_wifi_rotation_capture(self) -> None:
        steps = list(self._wifi_capture.get("steps") or [])
        is_router = bool(self._wifi_capture.get("is_router", False))
        axis_lock = str(self._wifi_capture.get("axis_lock") or "none")
        cap = self.wifi_scanner.finalize_rotation_steps(steps)
        if cap.get("cancelled"):
            self._wifi_capture = {"active": False}
            self.last_action = i18n.t(self.ui_lang, "wifi_toast_cancelled")
        else:
            with self._wifi_lock:
                pt = self.wifi_locator.add_point(cap, axis_lock=axis_lock, is_router=is_router)
                fix = self.wifi_locator.estimate_position({"vec": cap["vec"], "connected_phys": cap.get("connected_phys"), "connected_rssi": cap.get("connected_rssi")}, log_raw=False)
            self._push_wifi_event_to_ha(fix=fix, captured_point=pt)
            self._wifi_capture = {"active": False}
            self._wifi_capture_role = "none"
            self.last_action = i18n.t(self.ui_lang, "wifi_toast_saved", name=pt["name"])
            if not pt.get("is_router") and len(self.wifi_locator.points) >= 2:
                self._open_wifi_numpad(str(pt["id"]))
        self._wake_main_loop(wifi_redraw=True)

    def _open_wifi_numpad(self, point_id: str) -> None:
        """Open E-Ink numpad to enter distance (to previous/router point) and height Z."""
        with self._wifi_lock:
            pt = self.wifi_locator.points.get(point_id)
            if not pt:
                return
            others = [p for p in sorted(self.wifi_locator.points.keys()) if p != point_id]
            # Default reference: immediately preceding point (or router if only 1 other)
            ref_id = others[-1] if others else ""
            z_cur = "" if pt.get("z") is None else f"{float(pt['z']):g}"
            existing_dist = ""
            if ref_id:
                for l in self.wifi_locator.links:
                    if {l["a"], l["b"]} == {point_id, ref_id}:
                        existing_dist = f"{float(l['meters']):g}"
                        break
            self._wifi_pad = {
                "active": True,
                "point_id": point_id,
                "point_name": str(pt.get("name") or point_id),
                "ref_id": ref_id,
                "ref_name": str(self.wifi_locator.points.get(ref_id, {}).get("name") or ref_id) if ref_id else "—",
                "active_field": "dist" if ref_id else "z",
                "dist_str": existing_dist,
                "z_str": z_cur,
            }

    def _push_telemetry_to_ha(
        self,
        batt_info: Dict[str, Optional[int]],
        fl: int,
        wifi_sig: str,
        wifi_pos: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Push Kindle battery & connectivity telemetry to HA during brief Sleep wakeups."""
        base_url = str(self.cfg.get("HA_URL") or "").strip()
        token = str(self.cfg.get("HA_TOKEN") or "").strip()
        if not base_url or not token or not self._device_id:
            return False
        batt_ma = batt_info.get("ma")
        payload: Dict[str, Any] = {
            "device_id": self._device_id,
            "battery_pct": batt_info.get("pct"),
            "battery_mv": batt_info.get("mv"),
            "battery_ma": batt_ma,
            "charging": bool(batt_ma is not None and batt_ma > 0),
            "frontlight": int(fl),
            "frontlight_max": self.frontlight_max,
            "wifi_signal": wifi_sig,
            "ip": self._ip,
            "sw_version": SW_VERSION,
            "sleep_dashboard_path": self.sleep_dashboard_path
            or self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard"),
            "ha_sync_str": self.ha_sync_str,
            "dashboard_active": False,
        }
        if wifi_pos is not None:
            payload["wifi_pos"] = dict(wifi_pos)
            payload["wifi_points"] = self.wifi_locator.list_points_summary()
        try:
            ha_client.fire_event(base_url, token, TELEMETRY_EVENT, payload, timeout=5.0)
            self.logger.info(
                "Pushed sleep wakeup telemetry to HA (batt=%s%%, mv=%s, ma=%s)",
                payload["battery_pct"],
                payload["battery_mv"],
                payload["battery_ma"],
            )
            return True
        except Exception as exc:
            self.logger.warning("Failed pushing sleep telemetry to HA: %s", exc)
            return False

    def render_sleep_display(self, out_path: str = SLEEP_OUT_PNG, check_ha_wakeup: bool = True) -> int:
        """Fetch and render the 2nd (Sleep Display) dashboard full-screen without controls.

        Returns 0 on success, EXIT_SWITCH_TO_INTERACTIVE (10) if HA requested interactive mode,
        or 1 on render failure.
        """
        base_url = self.cfg["HA_URL"]
        token = self.cfg["HA_TOKEN"]
        batt_info = common.read_battery_info()
        fl = get_frontlight()
        wifi_sig = common.run_cmd(["lipc-get-prop", "com.lab126.wifid", "signalStrength"]) or ""
        ip, mac = device_server.get_wlan_info(self._wlan_iface)
        if ip:
            self._ip = ip
        if mac:
            self._mac = mac

        sleep_wifi_pos: Optional[Dict[str, Any]] = None
        if self.wifi_tracking_sleep:
            try:
                scan = self.wifi_scanner.scan_burst()
                if scan.get("vec"):
                    sleep_wifi_pos = self.wifi_locator.estimate_position(scan, log_raw=True)
            except Exception as exc:
                self.logger.warning("Sleep wakeup burst5_tsf scan failed: %s", exc)

        states_fetched = False
        telemetry_pushed = False
        for attempt in range(4):
            try:
                self.states = ha_client.fetch_states(base_url, token)
                self.ha_sync_str = time.strftime("%H:%M:%S")
                states_fetched = True
                telemetry_pushed = self._push_telemetry_to_ha(batt_info, fl, wifi_sig, wifi_pos=sleep_wifi_pos)
                if check_ha_wakeup and self._sync_sleep_settings_from_ha(self.states):
                    return EXIT_SWITCH_TO_INTERACTIVE
                break
            except Exception as exc:
                self.logger.warning(
                    "HA states error during sleep wakeup (attempt %d/4): %s", attempt + 1, exc
                )
                if attempt < 3:
                    time.sleep(2.0)

        target_dash = self.sleep_dashboard_path or self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard")
        try:
            grace_sec = max(0, int(self.cfg.get("SLEEP_GRACE_SEC", "20") or 20))
        except (TypeError, ValueError):
            grace_sec = 20

        self.views = []
        self.view_idx = 0
        self.history_cache.clear()
        is_first_cycle = os.environ.get("SLEEP_FIRST_CYCLE", "0") == "1"
        if is_first_cycle and grace_sec > 0:
            self.last_action = i18n.t(self.ui_lang, "sleep_display_toast", dash=target_dash, grace=grace_sec)
        else:
            self.last_action = i18n.t(
                self.ui_lang, "sleep_display_toast_fast", dash=target_dash, sync=self.ha_sync_str
            )
        self.load_data(
            force_config=True,
            force_history=True,
            dash_path=target_dash,
            cache_path=SLEEP_LOVELACE_CACHE,
        )
        if not telemetry_pushed and self.states:
            self._push_telemetry_to_ha(batt_info, fl, wifi_sig, wifi_pos=sleep_wifi_pos)
        if check_ha_wakeup and not states_fetched and self.states:
            if self._sync_sleep_settings_from_ha(self.states):
                return EXIT_SWITCH_TO_INTERACTIVE
        telemetry = {
            "batt": f"{batt_info['pct']}%" if batt_info["pct"] is not None else "?",
            "fl": fl,
            "fl_max": self.frontlight_max,
        }
        hist_map = self.load_view_history(force=False)
        self.renderer.render_view(
            out_path=out_path,
            views=self.views,
            view_idx=0,
            states=self.states,
            history_map=hist_map,
            chart_hours_overrides=self.chart_hours,
            telemetry=telemetry,
            last_action=self.last_action,
            ha_sync_str=self.ha_sync_str,
            show_controls=False,
        )
        cmd = [
            self.fbink_bin,
            "-q",
            "-c",
            "-f",
            "-g",
            f"file={out_path},halign=CENTER,valign=CENTER",
        ]
        rc = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if rc != 0:
            self.logger.warning("FBInk sleep display exited with rc=%s", rc)
            return 1
        self.logger.info("Rendered sleep display dashboard '%s' to %s", target_dash, out_path)
        return 0

    def render_current(self, out_path: str = OUT_PNG, flash: bool = False) -> None:
        """Render active view (or 3x3 pattern lock / clients screen) to PNG and display via FBInk."""
        batt_info = common.read_battery_info()
        telemetry = {
            "batt": f"{batt_info['pct']}%" if batt_info["pct"] is not None else "?",
            "fl": get_frontlight(),
            "fl_max": self.frontlight_max,
        }
        if self.lock_screen_active:
            subtitle = i18n.t(self.ui_lang, "lock_sub_control" if self.pending_gesture else "lock_sub_unlock")
            self.hit_boxes = pattern_lock.render_lock_screen(
                out_path=out_path,
                width=self.width,
                height=self.height,
                title=i18n.t(self.ui_lang, "lock_title"),
                subtitle=subtitle,
                drawn_nodes=(),
                show_lines=False,
                error_msg=self.lock_feedback_msg,
                telemetry=telemetry,
                allow_cancel=(self.lock_mode == "control"),
                lang=self.ui_lang,
            )
        elif self.clients_screen_active:
            self.hit_boxes = self.renderer.render_clients_screen(
                out_path=out_path,
                clients=self._build_client_entries(),
                filter_mode=self.ip_filter_mode,
                active_ha_url=str(self.cfg.get("HA_URL", "") or ""),
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.menu_screen_active and self.menu_submenu == "wifi" and self._wifi_pad.get("active"):
            self.hit_boxes = self.renderer.render_wifi_numpad_screen(
                out_path=out_path,
                pad_info=dict(self._wifi_pad),
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.menu_screen_active and self.menu_submenu == "wifi":
            with self._wifi_lock:
                wifi_info = {
                    "enabled": bool(self.wifi_tracking_enabled),
                    "interval_sec": int(self.wifi_tracking_interval_sec),
                    "sleep_enabled": bool(self.wifi_tracking_sleep),
                    "pos": dict(self.wifi_locator.last_fix) if self.wifi_locator.last_fix else {},
                    "points": self.wifi_locator.list_points_summary(),
                    "checklist": self.wifi_locator.calibration_checklist(),
                    "points_page": int(self._wifi_points_page),
                    "capture_role": self._wifi_capture_role,
                    "capture": dict(self._wifi_capture),
                }
            self.hit_boxes = self.renderer.render_wifi_tracking_screen(
                out_path=out_path,
                wifi_info=wifi_info,
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.menu_screen_active:
            autostart_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "autostart")
            self.hit_boxes = self.renderer.render_menu_screen(
                out_path=out_path,
                info={
                    "ha_url": str(self.cfg.get("HA_URL", "") or ""),
                    "dashboard": str(self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard") or "kindle-dashboard"),
                    "ip": self._ip or "-",
                    "autostart": os.path.exists(autostart_path),
                    "upstart_installed": os.path.exists("/etc/upstart/ha-dashboard.conf"),
                    "show_controls": bool(self.show_controls),
                    "lock_mode": self.lock_mode,
                    "remote_update_enabled": bool(self.allow_remote_update),
                },
                telemetry=telemetry,
                last_action=self.last_action,
                submenu=self.menu_submenu,
            )
        else:
            hist_map = self.load_view_history(force=False)
            self.hit_boxes = self.renderer.render_view(
                out_path=out_path,
                views=self.views,
                view_idx=self.view_idx,
                states=self.states,
                history_map=hist_map,
                chart_hours_overrides=self.chart_hours,
                telemetry=telemetry,
                last_action=self.last_action,
                ha_sync_str=self.ha_sync_str,
                show_controls=self.show_controls,
            )

        if not flash:
            self.partial_count += 1
            if self.partial_count >= 10:
                flash = True
                self.partial_count = 0
        else:
            self.partial_count = 0

        cmd = [self.fbink_bin, "-q"]
        if flash:
            cmd.extend(["-c", "-f"])
        cmd.extend(["-g", f"file={out_path},halign=CENTER,valign=CENTER"])
        rc = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if rc != 0:
            self.logger.warning("FBInk exited with rc=%s", rc)
        self._refresh_status_snapshot(telemetry=telemetry)

    def _refresh_status_snapshot(self, telemetry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Build thread-safe device status dictionary from live hardware + app state."""
        ip, mac = device_server.get_wlan_info(self._wlan_iface)
        if ip:
            self._ip = ip
        if mac:
            self._mac = mac

        batt_info = common.read_battery_info()
        batt_pct = batt_info["pct"]
        batt_mv = batt_info["mv"]
        batt_ma = batt_info["ma"]
        fl = telemetry["fl"] if telemetry and isinstance(telemetry.get("fl"), int) else get_frontlight()
        wifi_sig = common.run_cmd(["lipc-get-prop", "com.lab126.wifid", "signalStrength"]) or ""
        uptime = common.run_cmd(["uptime"])
        autostart_path = os.path.join(common.EXT_DIR, "autostart")
        page_word = i18n.t(self.ui_lang, "page")
        views_meta = [
            {
                "idx": idx,
                "title": str(v.get("title") or v.get("path") or f"{page_word} {idx + 1}"),
                "path": str(v.get("path") or f"view_{idx}"),
            }
            for idx, v in enumerate(self.views)
        ]
        active_view = views_meta[self.view_idx]["title"] if 0 <= self.view_idx < len(views_meta) else ""
        try:
            refresh_sec = max(30, int(self.cfg.get("REFRESH_INTERVAL_SEC", "300")))
        except Exception:
            refresh_sec = 300
        api_port = self._api_server.server_port if self._api_server is not None else int(self.cfg.get("API_PORT", "8099") or 8099)

        snap = {
            "device_id": self._device_id,
            "name": self.model_name,
            "model": self.model_name,
            "sw_version": SW_VERSION,
            "screen_width": self.width,
            "screen_height": self.height,
            "mac": self._mac,
            "ip": self._ip,
            "api_port": api_port,
            "battery_pct": batt_pct,
            "battery_mv": batt_mv,
            "battery_ma": batt_ma,
            "charging": bool(batt_ma is not None and batt_ma > 0),
            "frontlight": fl,
            "frontlight_max": self.frontlight_max,
            "wifi_signal": wifi_sig,
            "uptime": uptime,
            "autostart": os.path.exists(autostart_path),
            "dashboard_active": bool(self.running),
            "active_view_idx": self.view_idx,
            "active_view": active_view,
            "views": views_meta,
            "refresh_interval_sec": refresh_sec,
            "sleep_interval_sec": max(60, int(self.cfg.get("SLEEP_INTERVAL_SEC", str(refresh_sec)) or refresh_sec)),
            "ha_url": self.cfg.get("HA_URL", ""),
            "ha_dashboard_path": self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard"),
            "sleep_dashboard_path": self.sleep_dashboard_path or self.cfg.get("HA_DASHBOARD_PATH", "kindle-dashboard"),
            "ha_sync_str": self.ha_sync_str,
            "last_action": self.last_action,
            "lock_configured": bool(self.lock_hash),
            "lock_mode": self.lock_mode,
            "lock_timeout_sec": self.lock_timeout_sec,
            "unlocked": self.is_unlocked(),
            "ui_lang": self.ui_lang,
            "show_controls": bool(self.show_controls),
            "remote_update_enabled": bool(self.allow_remote_update),
            "ip_filter_mode": self.ip_filter_mode,
            "allowed_ips": list(self.allowed_ips),
            "blocked_ips": list(self.blocked_ips),
            "wifi_tracking_enabled": bool(self.wifi_tracking_enabled),
            "wifi_tracking_interval_sec": int(self.wifi_tracking_interval_sec),
            "wifi_tracking_sleep": bool(self.wifi_tracking_sleep),
            "wifi_pos": dict(self.wifi_locator.last_fix) if self.wifi_locator.last_fix else None,
            "wifi_points": self.wifi_locator.list_points_summary(),
            "wifi_links": list(self.wifi_locator.links),
            "wifi_checklist": self.wifi_locator.calibration_checklist(),
            "wifi_device_char": dict(self.wifi_locator.device_char),
        }
        with self._status_lock:
            self._status_snapshot = snap
        return snap

    def get_api_status(self) -> Dict[str, Any]:
        """Return live telemetry/status JSON for HTTP /api/status callers."""
        return self._refresh_status_snapshot()

    def dispatch_api_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Enqueue a control command onto main loop and await completion."""
        done = threading.Event()
        box: Dict[str, Any] = {}
        self._cmd_queue.put((cmd, done, box))
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        wait_sec = 30.0 if str(cmd.get("action") or "") == "apply_update" else 8.0
        if not done.wait(timeout=wait_sec):
            raise TimeoutError("Control command timed out")
        return box

    def _process_pending_commands(self) -> Tuple[bool, bool, bool]:
        """Execute queued API commands on the main loop. Returns (redraw, flash, refresh_timer)."""
        redraw = False
        flash = False
        reset_timer = False

        while True:
            try:
                cmd, done, box = self._cmd_queue.get_nowait()
            except queue.Empty:
                break

            try:
                action = str(cmd.get("action", "")).strip()
                if action == "set_frontlight":
                    lvl = set_frontlight(int(cmd["level"]), self.frontlight_max)
                    self.last_action = f"HA: Frontlight -> {lvl}/{self.frontlight_max}"
                    redraw = True
                elif action == "set_view":
                    target_idx: Optional[int] = None
                    if "idx" in cmd and cmd["idx"] is not None:
                        target_idx = int(cmd["idx"])
                    else:
                        target_name = str(cmd.get("title") or cmd.get("path") or "").strip().lower()
                        for idx, v in enumerate(self.views):
                            t = str(v.get("title") or "").strip().lower()
                            p = str(v.get("path") or "").strip().lower()
                            if target_name and target_name in (t, p):
                                target_idx = idx
                                break
                    if target_idx is None or not (0 <= target_idx < len(self.views)):
                        raise ValueError("Unknown view")
                    self.view_idx = target_idx
                    self.menu_screen_active = False
                    self.clients_screen_active = False
                    v_title = self.views[self.view_idx].get("title", f"{i18n.t(self.ui_lang, 'page')} {self.view_idx + 1}")
                    self.last_action = i18n.t(self.ui_lang, "ha_view", title=v_title)
                    redraw = True
                elif action in ("refresh", "full_refresh"):
                    self.menu_screen_active = False
                    self.clients_screen_active = False
                    if action == "refresh":
                        self.history_cache.clear()
                        self.load_data(force_config=True, force_history=True)
                        self.last_action = i18n.t(self.ui_lang, "ha_refreshed")
                        reset_timer = True
                    else:
                        self.last_action = "HA: Full E-Ink Refresh"
                    redraw = True
                    flash = True
                elif action == "set_autostart":
                    enabled = bool(cmd.get("enabled"))
                    flag_path = os.path.join(common.EXT_DIR, "autostart")
                    if enabled:
                        with open(flag_path, "a", encoding="utf-8"):
                            pass
                    elif os.path.exists(flag_path):
                        os.remove(flag_path)
                    st_lbl = i18n.t(self.ui_lang, "badge_on" if enabled else "badge_off")
                    self.last_action = i18n.t(self.ui_lang, "ha_autostart", state=st_lbl)
                    redraw = True
                elif action == "set_config":
                    updates: Dict[str, str] = {}
                    reload_dash = False
                    lang_changed = False
                    if "refresh_interval_sec" in cmd and cmd["refresh_interval_sec"] is not None:
                        iv = max(30, min(3600, int(cmd["refresh_interval_sec"])))
                        self.cfg["REFRESH_INTERVAL_SEC"] = str(iv)
                        updates["REFRESH_INTERVAL_SEC"] = str(iv)
                        reset_timer = True
                    if "ha_dashboard_path" in cmd and cmd["ha_dashboard_path"] is not None:
                        dpath = common.validate_dashboard_path(str(cmd["ha_dashboard_path"]))
                        if dpath != self.cfg.get("HA_DASHBOARD_PATH"):
                            reload_dash = True
                        self.cfg["HA_DASHBOARD_PATH"] = dpath
                        updates["HA_DASHBOARD_PATH"] = dpath
                    if "sleep_dashboard_path" in cmd and cmd["sleep_dashboard_path"] is not None:
                        raw_sp = str(cmd["sleep_dashboard_path"]).strip()
                        sp = common.validate_dashboard_path(raw_sp) if raw_sp else ""
                        self.sleep_dashboard_path = sp
                        self.cfg["SLEEP_DASHBOARD_PATH"] = sp
                        updates["SLEEP_DASHBOARD_PATH"] = sp
                    if "sleep_interval_sec" in cmd and cmd["sleep_interval_sec"] is not None:
                        siv = max(60, min(86400, int(cmd["sleep_interval_sec"])))
                        self.cfg["SLEEP_INTERVAL_SEC"] = str(siv)
                        updates["SLEEP_INTERVAL_SEC"] = str(siv)
                    if "lock_mode" in cmd and cmd["lock_mode"] is not None:
                        lm = common.validate_lock_mode(str(cmd["lock_mode"]))
                        self.lock_mode = lm
                        self.cfg["LOCK_MODE"] = lm
                        updates["LOCK_MODE"] = lm
                        if lm == "off" or not self.lock_hash:
                            self.lock_screen_active = False
                            self.pending_gesture = None
                        elif lm == "full" and not self.is_unlocked():
                            self.lock_screen_active = True
                    if "lock_timeout_sec" in cmd and cmd["lock_timeout_sec"] is not None:
                        lt = max(15, min(600, int(cmd["lock_timeout_sec"])))
                        self.lock_timeout_sec = lt
                        self.cfg["LOCK_TIMEOUT_SEC"] = str(lt)
                        updates["LOCK_TIMEOUT_SEC"] = str(lt)
                    if "ui_lang" in cmd and cmd["ui_lang"] is not None:
                        lang = common.validate_ui_lang(str(cmd["ui_lang"]))
                        if lang != self.ui_lang:
                            lang_changed = True
                        self.ui_lang = lang
                        self.cfg["UI_LANG"] = lang
                        updates["UI_LANG"] = lang
                        self.renderer.set_language(lang)
                    if updates:
                        common.update_config_values(updates, self.cfg_path)
                    if reload_dash:
                        self.history_cache.clear()
                        self.view_idx = 0
                        self.load_data(force_config=True, force_history=True)
                    self.last_action = i18n.t(self.ui_lang, "ha_config_saved")
                    redraw = True
                    flash = reload_dash or lang_changed
                elif action == "lock_now":
                    self.unlocked_until = 0.0
                    self.pending_gesture = None
                    if self.is_lock_enabled():
                        self.lock_screen_active = True
                        self.lock_feedback_msg = ""
                        self.last_action = i18n.t(self.ui_lang, "ha_locked")
                    else:
                        self.lock_screen_active = False
                        self.last_action = i18n.t(self.ui_lang, "lock_not_configured")
                    redraw = True
                    flash = True
                elif action == "start_sleep_display":
                    self._pending_sleep_handoff = True
                    self.running = False
                    self.last_action = i18n.t(self.ui_lang, "sleep_starting")
                    redraw = False
                    flash = False
                elif action == "reboot":
                    self._pending_reboot = True
                    self.running = False
                    self.last_action = i18n.t(self.ui_lang, "ha_rebooting")
                    redraw = False
                    flash = False
                elif action == "upsert_ha_profile":
                    ha_url = common.validate_ha_url(str(cmd.get("ha_url") or ""))
                    ha_token = str(cmd.get("ha_token") or "").strip()
                    dash_path = common.validate_dashboard_path(
                        str(cmd.get("ha_dashboard_path") or self.cfg.get("HA_DASHBOARD_PATH") or "kindle-dashboard")
                    )
                    host, profiles = common.upsert_ha_profile(
                        url=ha_url,
                        token=ha_token,
                        dashboard_path=dash_path,
                        path=self.profiles_path,
                    )
                    self.ha_profiles = profiles
                    if bool(cmd.get("activate", False)):
                        self._switch_ha_host(host)
                        redraw = True
                        flash = True
                        reset_timer = True
                    else:
                        self.last_action = i18n.t(self.ui_lang, "clients_profile_saved", host=host)
                        redraw = bool(self.clients_screen_active)
                        flash = False
                elif action == "apply_update":
                    if not self.allow_remote_update:
                        box.update(
                            {
                                "ok": False,
                                "status_code": 403,
                                "error": "Remote update is disabled on Kindle (enable in Menu -> Options -> Remote Update)",
                            }
                        )
                        continue
                    tar_bytes = cmd.get("tar_bytes")
                    if not isinstance(tar_bytes, (bytes, bytearray)):
                        raise ValueError("Missing update archive bytes")
                    ext_root = os.path.dirname(os.path.abspath(self.cfg_path))
                    installed_files = validate_and_apply_update_tar(
                        bytes(tar_bytes),
                        target_dir=ext_root,
                        expected_sha256=str(cmd.get("expected_sha256") or ""),
                    )
                    target_ver = str(cmd.get("target_version") or "new")
                    self._pending_restart = True
                    self.running = False
                    self.last_action = i18n.t(self.ui_lang, "ha_updating", ver=target_ver)
                    self.logger.info(
                        "Applied remote app update (%s, %d files); scheduling clean restart",
                        target_ver,
                        len(installed_files),
                    )
                    snap = self._refresh_status_snapshot()
                    box.update(
                        {
                            "ok": True,
                            "action": action,
                            "version": target_ver,
                            "files": len(installed_files),
                            "restarting": True,
                            "status": snap,
                        }
                    )
                    redraw = False
                    flash = False
                    continue
                elif action == "set_wifi_tracking":
                    updates: Dict[str, str] = {}
                    if "enabled" in cmd and cmd["enabled"] is not None:
                        self.wifi_tracking_enabled = bool(cmd["enabled"])
                        updates["WIFI_TRACKING_ENABLED"] = "1" if self.wifi_tracking_enabled else "0"
                    if "interval_sec" in cmd and cmd["interval_sec"] is not None:
                        self.wifi_tracking_interval_sec = wifi_locator.validate_tracking_interval(cmd["interval_sec"])
                        updates["WIFI_TRACKING_INTERVAL_SEC"] = str(self.wifi_tracking_interval_sec)
                    if "sleep_enabled" in cmd and cmd["sleep_enabled"] is not None:
                        self.wifi_tracking_sleep = bool(cmd["sleep_enabled"])
                        updates["WIFI_TRACKING_SLEEP"] = "1" if self.wifi_tracking_sleep else "0"
                    if updates:
                        self.cfg.update(updates)
                        common.update_config_values(updates, self.cfg_path)
                        self._wifi_tracker_wake.set()
                    redraw = bool(self.menu_screen_active and self.menu_submenu == "wifi")
                    flash = False
                elif action == "wifi_point_update":
                    with self._wifi_lock:
                        pt = self.wifi_locator.update_point(
                            point_id=str(cmd.get("point_id") or ""),
                            name=cmd.get("name"),
                            x=cmd.get("x"),
                            y=cmd.get("y"),
                            z=cmd.get("z"),
                            distance_m=cmd.get("distance_m"),
                            axis_lock=cmd.get("axis_lock"),
                            is_router=cmd.get("is_router"),
                        )
                    self.last_action = f"HA: {pt['name']}"
                    redraw = bool(self.menu_screen_active and self.menu_submenu == "wifi")
                    flash = False
                elif action == "wifi_point_delete":
                    pid = str(cmd.get("point_id") or "").strip()
                    with self._wifi_lock:
                        deleted = self.wifi_locator.delete_point(pid)
                    if not deleted:
                        raise ValueError(f"Unknown Wi-Fi point_id: {pid}")
                    self.last_action = i18n.t(self.ui_lang, "wifi_toast_deleted", name=pid)
                    redraw = bool(self.menu_screen_active and self.menu_submenu == "wifi")
                    flash = False
                elif action == "wifi_link_set":
                    with self._wifi_lock:
                        self.wifi_locator.set_link(
                            a_id=str(cmd.get("a") or ""),
                            b_id=str(cmd.get("b") or ""),
                            meters=float(cmd.get("meters") or 0.0),
                        )
                    redraw = bool(self.menu_screen_active and self.menu_submenu == "wifi")
                    flash = False
                elif action == "wifi_link_delete":
                    with self._wifi_lock:
                        self.wifi_locator.delete_link(str(cmd.get("a") or ""), str(cmd.get("b") or ""))
                    redraw = bool(self.menu_screen_active and self.menu_submenu == "wifi")
                    flash = False
                else:
                    raise ValueError(f"Unknown action: {action}")

                snap = self._refresh_status_snapshot()
                box.update({"ok": True, "action": action, "status": snap})
            except Exception as exc:
                safe_cmd = {
                    k: (
                        "***"
                        if "token" in str(k).lower()
                        else (f"<{len(v)} bytes>" if isinstance(v, (bytes, bytearray)) else v)
                    )
                    for k, v in cmd.items()
                }
                self.logger.warning("API command failed (%s): %s", safe_cmd, exc)
                box.update({"ok": False, "error": str(exc)})
            finally:
                done.set()

        return redraw, flash, reset_timer

    def hit_test(self, x: int, y: int) -> Optional[eink_renderer.HitBox]:
        """Return matching (action_type, rect, payload) for tap (x, y); last match wins."""
        for item in reversed(self.hit_boxes):
            _, (x0, y0, x1, y1), _ = item
            if x0 <= x <= x1 and y0 <= y <= y1:
                return item
        return None

    def _default_chart_hours(self, chart_key: str) -> int:
        """Look up configured default hours_to_show for chart_key in active view."""
        if not self.views:
            return 24
        for key, def_h, _ in eink_renderer.collect_view_chart_entities(self.views[self.view_idx]):
            if key == chart_key:
                return def_h
        return 24

    def handle_gesture(self, down_x: int, down_y: int, cur_x: int, cur_y: int) -> Tuple[bool, bool]:
        """Process swipe or tap. Returns (should_redraw, flash)."""
        kind = classify_gesture(down_x, down_y, cur_x, cur_y, swipe_px=self.swipe_px)

        if self.menu_screen_active:
            if kind != "tap":
                return (False, False)
            hit = self.hit_test(cur_x, cur_y)
            if not hit:
                return (False, False)
            action, _, _payload = hit
            if action == "menu_close":
                self.menu_screen_active = False
                self.menu_submenu = "main"
                self.last_action = i18n.t(self.ui_lang, "ready")
                return (True, True)
            if action == "menu_open_options":
                self.menu_submenu = "options"
                self.last_action = i18n.t(self.ui_lang, "menu_options_title")
                return (True, True)
            if action == "menu_open_wifi":
                self.menu_submenu = "wifi"
                self._wifi_points_page = 0
                self.last_action = i18n.t(self.ui_lang, "menu_wifi_title")
                return (True, True)
            if action == "menu_back_main":
                self.menu_submenu = "main"
                self.last_action = i18n.t(self.ui_lang, "menu_title")
                return (True, True)
            if action == "wifi_toggle_enabled":
                self.wifi_tracking_enabled = not self.wifi_tracking_enabled
                val = "1" if self.wifi_tracking_enabled else "0"
                self.cfg["WIFI_TRACKING_ENABLED"] = val
                try:
                    common.update_config_values({"WIFI_TRACKING_ENABLED": val}, self.cfg_path)
                except Exception:
                    pass
                self._wifi_tracker_wake.set()
                st_lbl = i18n.t(self.ui_lang, "badge_on" if self.wifi_tracking_enabled else "badge_off")
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_track", state=st_lbl)
                return (True, False)
            if action == "wifi_cycle_interval":
                iv_list = wifi_locator.TRACKING_INTERVALS_SEC
                nxt_i = iv_list[(iv_list.index(self.wifi_tracking_interval_sec) + 1) % len(iv_list)] if self.wifi_tracking_interval_sec in iv_list else 60
                self.wifi_tracking_interval_sec = nxt_i
                self.cfg["WIFI_TRACKING_INTERVAL_SEC"] = str(nxt_i)
                try:
                    common.update_config_values({"WIFI_TRACKING_INTERVAL_SEC": str(nxt_i)}, self.cfg_path)
                except Exception:
                    pass
                self._wifi_tracker_wake.set()
                lbl = f"{nxt_i}s" if nxt_i < 60 else f"{nxt_i // 60}m"
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_interval", lbl=lbl)
                return (True, False)
            if action == "wifi_toggle_sleep":
                self.wifi_tracking_sleep = not self.wifi_tracking_sleep
                val = "1" if self.wifi_tracking_sleep else "0"
                self.cfg["WIFI_TRACKING_SLEEP"] = val
                try:
                    common.update_config_values({"WIFI_TRACKING_SLEEP": val}, self.cfg_path)
                except Exception:
                    pass
                st_lbl = i18n.t(self.ui_lang, "badge_on" if self.wifi_tracking_sleep else "badge_off")
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_sleep", state=st_lbl)
                return (True, False)
            if action == "wifi_cycle_role":
                roles = ("none", "router", "+x", "-x", "+y", "-y")
                self._wifi_capture_role = roles[(roles.index(self._wifi_capture_role) + 1) % len(roles)] if self._wifi_capture_role in roles else "none"
                return (True, False)
            if action == "wifi_start_simple":
                self._start_wifi_simple_capture()
                return (True, False)
            if action == "wifi_start_rotation":
                self._start_wifi_rotation_capture()
                return (True, False)
            if action == "wifi_capture_next":
                idx = int(self._wifi_capture.get("step_idx", 0))
                if idx < len(wifi_scanner.ROTATION_STEPS_BASE):
                    self._run_wifi_rotation_step(wifi_scanner.ROTATION_STEPS_BASE[idx], is_upright=False)
                return (True, False)
            if action == "wifi_capture_upright":
                self._run_wifi_rotation_step(wifi_scanner.ROTATION_STEP_UPRIGHT, is_upright=True)
                return (True, False)
            if action == "wifi_capture_finish":
                self._finish_wifi_rotation_capture()
                return (True, False)
            if action == "wifi_capture_cancel":
                self._wifi_capture_stop.set()
                self._wifi_capture = {"active": False}
                self.last_action = i18n.t(self.ui_lang, "wifi_toast_cancelled")
                return (True, False)
            if action == "wifi_delete_point":
                pid = str(_payload or "").strip()
                with self._wifi_lock:
                    pt_name = self.wifi_locator.points.get(pid, {}).get("name", pid)
                    deleted = self.wifi_locator.delete_point(pid)
                if deleted:
                    self._push_wifi_event_to_ha(fix=self.wifi_locator.last_fix)
                    self.last_action = i18n.t(self.ui_lang, "wifi_toast_deleted", name=pt_name)
                return (True, False)
            if action == "wifi_edit_point":
                pid = str(_payload or "").strip()
                if pid:
                    self._open_wifi_numpad(pid)
                return (True, False)
            if action == "wifi_pad_cycle_ref":
                pid = str(self._wifi_pad.get("point_id") or "")
                with self._wifi_lock:
                    others = [p for p in sorted(self.wifi_locator.points.keys()) if p != pid]
                    if others:
                        cur_ref = str(self._wifi_pad.get("ref_id") or "")
                        nxt_ref = others[(others.index(cur_ref) + 1) % len(others)] if cur_ref in others else others[0]
                        self._wifi_pad["ref_id"] = nxt_ref
                        self._wifi_pad["ref_name"] = str(self.wifi_locator.points[nxt_ref].get("name") or nxt_ref)
                        ex_d = ""
                        for l in self.wifi_locator.links:
                            if {l["a"], l["b"]} == {pid, nxt_ref}:
                                ex_d = f"{float(l['meters']):g}"
                                break
                        self._wifi_pad["dist_str"] = ex_d
                return (True, False)
            if action == "wifi_pad_field_dist":
                self._wifi_pad["active_field"] = "dist"
                return (True, False)
            if action == "wifi_pad_field_z":
                self._wifi_pad["active_field"] = "z"
                return (True, False)
            if action == "wifi_pad_key":
                ch = str(_payload or "")
                fkey = "dist_str" if self._wifi_pad.get("active_field") == "dist" else "z_str"
                cur_s = str(self._wifi_pad.get(fkey) or "")
                if ch == "-":
                    if fkey == "z_str":
                        cur_s = cur_s[1:] if cur_s.startswith("-") else ("-" + cur_s)
                elif ch == ".":
                    if "." not in cur_s:
                        cur_s = (cur_s or "0") + "."
                elif ch.isdigit() and len(cur_s) < 7:
                    cur_s += ch
                self._wifi_pad[fkey] = cur_s
                return (True, False)
            if action == "wifi_pad_bksp":
                fkey = "dist_str" if self._wifi_pad.get("active_field") == "dist" else "z_str"
                self._wifi_pad[fkey] = str(self._wifi_pad.get(fkey) or "")[:-1]
                return (True, False)
            if action == "wifi_pad_clear":
                fkey = "dist_str" if self._wifi_pad.get("active_field") == "dist" else "z_str"
                self._wifi_pad[fkey] = ""
                return (True, False)
            if action == "wifi_pad_save":
                pid = str(self._wifi_pad.get("point_id") or "")
                ref_id = str(self._wifi_pad.get("ref_id") or "")
                dist_s = str(self._wifi_pad.get("dist_str") or "").strip()
                z_s = str(self._wifi_pad.get("z_str") or "").strip()
                pname = str(self._wifi_pad.get("point_name") or pid)
                with self._wifi_lock:
                    if z_s and z_s not in ("-", ".", "-."):
                        try:
                            self.wifi_locator.update_point(pid, z=float(z_s))
                        except Exception:
                            pass
                    if ref_id and dist_s and dist_s not in ("-", ".", "-."):
                        try:
                            dv = float(dist_s)
                            if dv > 0:
                                self.wifi_locator.set_link(ref_id, pid, dv)
                        except Exception:
                            pass
                self._wifi_pad = {"active": False}
                self._push_wifi_event_to_ha(fix=self.wifi_locator.last_fix)
                self.last_action = i18n.t(self.ui_lang, "wifi_pad_saved", name=pname)
                return (True, False)
            if action == "wifi_pad_skip":
                self._wifi_pad = {"active": False}
                return (True, False)
            if action == "wifi_pts_prev":
                self._wifi_points_page = max(0, self._wifi_points_page - 1)
                return (True, False)
            if action == "wifi_pts_next":
                self._wifi_points_page += 1
                return (True, False)
            if action == "menu_refresh":
                self.history_cache.clear()
                self.load_data(force_config=True, force_history=True)
                self.last_action = i18n.t(self.ui_lang, "refreshed")
                return (True, False)
            if action == "menu_sleep":
                self._pending_sleep_handoff = True
                self.running = False
                self.last_action = i18n.t(self.ui_lang, "sleep_starting")
                return (False, False)
            if action == "menu_sleep_once":
                orig_views = list(self.views)
                orig_idx = self.view_idx
                self.render_sleep_display(check_ha_wakeup=False)
                self.views = orig_views
                self.view_idx = orig_idx
                self.menu_screen_active = False
                self.menu_submenu = "main"
                self.hit_boxes = [("refresh", (0, 0, self.width, self.height), None)]
                return (False, False)
            if action == "menu_clients":
                self.menu_screen_active = False
                self.menu_submenu = "main"
                self.clients_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "clients_title")
                return (True, True)
            if action == "menu_toggle_lang":
                new_lang = "de" if self.ui_lang == "en" else "en"
                self.ui_lang = new_lang
                self.cfg["UI_LANG"] = new_lang
                self.renderer.set_language(new_lang)
                try:
                    common.update_config_values({"UI_LANG": new_lang}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save UI_LANG: %s", exc)
                self.last_action = f"UI_LANG={new_lang}"
                return (True, True)
            if action == "menu_toggle_autostart":
                flag = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "autostart")
                try:
                    if os.path.exists(flag):
                        os.remove(flag)
                        st_lbl = "OFF"
                    else:
                        with open(flag, "a", encoding="ascii"):
                            pass
                        st_lbl = "ON"
                    self.last_action = i18n.t(self.ui_lang, "ha_autostart", state=st_lbl)
                except OSError as exc:
                    self.logger.warning("Failed to toggle autostart flag: %s", exc)
                return (True, False)
            if action == "menu_toggle_upstart":
                installer = os.path.join(common.EXT_DIR, "bin", "install_autostart.sh")
                subcmd = "uninstall" if os.path.exists("/etc/upstart/ha-dashboard.conf") else "install"
                try:
                    rc = subprocess.call(
                        ["/bin/sh", installer, subcmd],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    if rc == 0:
                        st_lbl = i18n.t(self.ui_lang, "badge_on" if subcmd == "install" else "badge_off")
                        self.last_action = i18n.t(self.ui_lang, "menu_upstart_done", state=st_lbl)
                    else:
                        self.last_action = f"Boot service {subcmd}: rc={rc}"
                except Exception as exc:
                    self.logger.warning("Failed to %s upstart service: %s", subcmd, exc)
                    self.last_action = f"Error: {exc}"
                return (True, False)
            if action == "menu_toggle_remote_update":
                self.allow_remote_update = not self.allow_remote_update
                val = "1" if self.allow_remote_update else "0"
                self.cfg["ALLOW_REMOTE_UPDATE"] = val
                try:
                    common.update_config_values({"ALLOW_REMOTE_UPDATE": val}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save ALLOW_REMOTE_UPDATE: %s", exc)
                st_lbl = i18n.t(self.ui_lang, "badge_on" if self.allow_remote_update else "badge_off")
                self.last_action = i18n.t(self.ui_lang, "menu_remote_update_toast", state=st_lbl)
                return (True, False)
            if action == "menu_enroll_pattern":
                self._pending_pattern_enroll = True
                self.running = False
                self.last_action = i18n.t(self.ui_lang, "menu_set_pattern")
                return (False, False)
            if action == "menu_clear_pattern":
                self.lock_hash = ""
                self.lock_mode = "off"
                self.lock_screen_active = False
                self.pending_gesture = None
                self.cfg["LOCK_PATTERN_HASH"] = ""
                self.cfg["LOCK_MODE"] = "off"
                try:
                    common.update_config_values({"LOCK_PATTERN_HASH": "", "LOCK_MODE": "off"}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to clear pattern: %s", exc)
                self.last_action = i18n.t(self.ui_lang, "menu_pattern_cleared")
                return (True, False)
            if action == "menu_toggle_controls":
                self.show_controls = not self.show_controls
                val = "1" if self.show_controls else "0"
                self.cfg["SHOW_CONTROLS"] = val
                try:
                    common.update_config_values({"SHOW_CONTROLS": val}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save SHOW_CONTROLS: %s", exc)
                self.last_action = i18n.t(
                    self.ui_lang, "controls_shown" if self.show_controls else "controls_hidden"
                )
                return (True, False)
            if action == "menu_cycle_lock":
                if not self.lock_hash:
                    self.last_action = i18n.t(self.ui_lang, "lock_not_configured")
                    return (True, False)
                order = ("off", "control", "full")
                nxt = order[(order.index(self.lock_mode) + 1) % len(order)] if self.lock_mode in order else "control"
                self.lock_mode = nxt
                self.cfg["LOCK_MODE"] = nxt
                try:
                    common.update_config_values({"LOCK_MODE": nxt}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save LOCK_MODE: %s", exc)
                self.last_action = i18n.t(self.ui_lang, "menu_lock", mode=nxt)
                return (True, False)
            if action == "menu_reboot":
                self._pending_reboot = True
                self.running = False
                self.last_action = i18n.t(self.ui_lang, "ha_rebooting")
                return (False, False)
            if action == "menu_exit":
                self.last_action = i18n.t(self.ui_lang, "exiting")
                self.running = False
                return (False, False)
            return (False, False)

        if self.clients_screen_active:
            if kind != "tap":
                return (False, False)
            hit = self.hit_test(cur_x, cur_y)
            if not hit:
                return (False, False)
            action, _, payload = hit
            if action == "clients_close":
                self.clients_screen_active = False
                self.menu_screen_active = False
                self.last_action = i18n.t(self.ui_lang, "ready")
                return (True, True)
            if action == "clients_refresh":
                return (True, False)
            if action == "clients_toggle_mode":
                self.ip_filter_mode = "allowlist" if self.ip_filter_mode == "blacklist" else "blacklist"
                self.cfg["IP_FILTER_MODE"] = self.ip_filter_mode
                try:
                    common.update_config_values({"IP_FILTER_MODE": self.ip_filter_mode}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save IP_FILTER_MODE: %s", exc)
                self._sync_ip_policy()
                self.last_action = i18n.t(self.ui_lang, "clients_mode_set", mode=self.ip_filter_mode)
                return (True, False)
            if action == "client_toggle_allow":
                try:
                    ip = common.validate_ip_address(str(payload or ""))
                except ValueError:
                    return (False, False)
                if self._is_ip_allowed(ip):
                    self.allowed_ips = [x for x in self.allowed_ips if x != ip]
                    if ip not in self.blocked_ips:
                        self.blocked_ips.append(ip)
                    self.last_action = i18n.t(self.ui_lang, "clients_ip_blocked", ip=ip)
                else:
                    self.blocked_ips = [x for x in self.blocked_ips if x != ip]
                    if ip not in self.allowed_ips:
                        self.allowed_ips.append(ip)
                    self.last_action = i18n.t(self.ui_lang, "clients_ip_allowed", ip=ip)
                self.cfg["ALLOWED_IPS"] = ",".join(self.allowed_ips)
                self.cfg["BLOCKED_IPS"] = ",".join(self.blocked_ips)
                try:
                    common.update_config_values(
                        {"ALLOWED_IPS": self.cfg["ALLOWED_IPS"], "BLOCKED_IPS": self.cfg["BLOCKED_IPS"]},
                        self.cfg_path,
                    )
                except Exception as exc:
                    self.logger.warning("Failed to save IP filter lists: %s", exc)
                self._sync_ip_policy()
                return (True, False)
            if action == "client_use_ha":
                host = str(payload or "").strip()
                if not host:
                    return (False, False)
                try:
                    self._switch_ha_host(host)
                except Exception as exc:
                    self.logger.warning("Failed to switch HA host to %s: %s", host, exc)
                    self.last_action = f"Error: {exc}"
                return (True, True)
            return (False, False)

        num_views = max(1, len(self.views))

        page_word = i18n.t(self.ui_lang, "page")
        if kind == "swipe_left":
            self.view_idx = (self.view_idx + 1) % num_views
            v_title = self.views[self.view_idx].get("title", f"{page_word} {self.view_idx + 1}")
            self.last_action = i18n.t(self.ui_lang, "swipe_to", title=v_title)
            return (True, False)

        if kind == "swipe_right":
            self.view_idx = (self.view_idx - 1) % num_views
            v_title = self.views[self.view_idx].get("title", f"{page_word} {self.view_idx + 1}")
            self.last_action = i18n.t(self.ui_lang, "swipe_to", title=v_title)
            return (True, False)

        hit = self.hit_test(cur_x, cur_y)
        if not hit:
            return (False, False)

        action, _, payload = hit

        protected_actions = {"entity_toggle", "fl_minus", "fl_plus", "clients", "menu", "exit"}
        if action in protected_actions and self.is_lock_enabled() and not self.is_unlocked():
            self.pending_gesture = (down_x, down_y, cur_x, cur_y)
            self.lock_screen_active = True
            self.lock_feedback_msg = ""
            self.last_action = i18n.t(self.ui_lang, "lock_enter_prompt")
            return (True, False)

        if action == "menu":
            self.menu_screen_active = True
            self.menu_submenu = "main"
            self.last_action = i18n.t(self.ui_lang, "menu_title")
            return (True, True)

        if action == "clients":
            self.clients_screen_active = True
            self.last_action = i18n.t(self.ui_lang, "clients_title")
            return (True, True)

        if action == "toggle_controls":
            self.show_controls = not self.show_controls
            val = "1" if self.show_controls else "0"
            self.cfg["SHOW_CONTROLS"] = val
            try:
                common.update_config_values({"SHOW_CONTROLS": val}, self.cfg_path)
            except Exception as exc:
                self.logger.warning("Failed to save SHOW_CONTROLS: %s", exc)
            self.last_action = i18n.t(
                self.ui_lang, "controls_shown" if self.show_controls else "controls_hidden"
            )
            return (True, True)

        if action == "tab":
            self.view_idx = int(payload)
            v_title = self.views[self.view_idx].get("title", f"{page_word} {self.view_idx + 1}")
            self.last_action = i18n.t(self.ui_lang, "tab_to", title=v_title)
            return (True, False)

        if action == "prev":
            self.view_idx = (self.view_idx - 1) % num_views
            self.last_action = f"{page_word} {self.view_idx + 1}/{num_views}"
            return (True, False)

        if action == "next":
            self.view_idx = (self.view_idx + 1) % num_views
            self.last_action = f"{page_word} {self.view_idx + 1}/{num_views}"
            return (True, False)

        if action == "refresh":
            self.history_cache.clear()
            self.load_data(force_config=True, force_history=True)
            self.last_action = i18n.t(self.ui_lang, "refreshed")
            return (True, True)

        if action == "fl_minus":
            cur = get_frontlight()
            nv = set_frontlight(cur - 3, self.frontlight_max)
            self.last_action = f"Frontlight: {cur} -> {nv}/{self.frontlight_max}"
            return (True, False)

        if action == "fl_plus":
            cur = get_frontlight()
            nv = set_frontlight(cur + 3, self.frontlight_max)
            self.last_action = f"Frontlight: {cur} -> {nv}/{self.frontlight_max}"
            return (True, False)

        if action == "exit":
            self.last_action = i18n.t(self.ui_lang, "exiting")
            self.running = False
            return (False, False)

        if action == "chart_hours":
            chart_key = str(payload)
            cur_h = self.chart_hours.get(chart_key, self._default_chart_hours(chart_key))
            new_h = cycle_hours(cur_h)
            self.chart_hours[chart_key] = new_h
            self.load_view_history(force=True)
            self.last_action = i18n.t(self.ui_lang, "chart_range", key=chart_key, hours=new_h)
            return (True, False)

        if action == "entity_toggle":
            eid = str(payload)
            domain = eid.split(".", 1)[0]
            if domain == "climate":
                st = self.states.get(eid) or {}
                attrs = st.get("attributes") or {}
                self.last_action = i18n.t(
                    self.ui_lang,
                    "climate_toast",
                    cur=attrs.get("current_temperature", "?"),
                    tgt=attrs.get("temperature", "?"),
                )
                return (True, False)

            service = "turn_on" if domain in ("scene", "script", "automation") else "toggle"
            try:
                ha_client.call_service(self.cfg["HA_URL"], self.cfg["HA_TOKEN"], domain, service, eid)
                time.sleep(0.35)
                self.states = ha_client.fetch_states(self.cfg["HA_URL"], self.cfg["HA_TOKEN"])
                self.ha_sync_str = time.strftime("%H:%M:%S")
                new_st = eink_renderer.format_state(eid, self.states.get(eid), lang=self.ui_lang)
                friendly = ((self.states.get(eid) or {}).get("attributes") or {}).get("friendly_name") or eid
                self.last_action = f"{friendly}: {new_st}"
            except Exception as exc:
                self.logger.warning("Service call failed for %s: %s", eid, exc)
                self.last_action = i18n.t(self.ui_lang, "toggle_error", eid=eid, err=type(exc).__name__)
            return (True, False)

        return (False, False)

    def _handle_lock_release(
        self, cur_x: int, cur_y: int, drag_nodes: Sequence[int]
    ) -> Tuple[bool, bool]:
        """Evaluate drawn 3x3 pattern or cancel tap while lock_screen_active."""
        layout = pattern_lock.grid_layout(self.width, self.height)
        if self.lock_mode == "control" and len(drag_nodes) <= 1:
            bx0, by0, bx1, by1 = layout["cancel_rect"]
            if bx0 <= cur_x <= bx1 and by0 <= cur_y <= by1:
                self.lock_screen_active = False
                self.pending_gesture = None
                self.lock_feedback_msg = ""
                self.last_action = i18n.t(self.ui_lang, "lock_cancelled")
                return (True, False)

        now = time.time()
        if now < self.lockout_until:
            rem = max(1, int(math.ceil(self.lockout_until - now)))
            self.lock_feedback_msg = i18n.t(self.ui_lang, "lock_locked_wait", sec=rem)
            return (True, False)

        if len(drag_nodes) < pattern_lock.MIN_PATTERN_NODES:
            self.lock_feedback_msg = i18n.t(self.ui_lang, "lock_min_nodes", n=pattern_lock.MIN_PATTERN_NODES)
            return (True, False)

        if pattern_lock.verify_pattern(drag_nodes, self.lock_hash):
            self.failed_attempts = 0
            self.lockout_until = 0.0
            self.unlocked_until = now + float(self.lock_timeout_sec)
            self.lock_screen_active = False
            self.lock_feedback_msg = ""
            pending = self.pending_gesture
            self.pending_gesture = None
            if pending is not None:
                redraw, _flash = self.handle_gesture(*pending)
                return (redraw or True, True)
            self.last_action = i18n.t(self.ui_lang, "lock_unlocked", sec=self.lock_timeout_sec)
            return (True, True)

        self.failed_attempts += 1
        if self.failed_attempts >= 5:
            self.lockout_until = now + 30.0
            self.lock_feedback_msg = i18n.t(self.ui_lang, "lock_lockout")
        else:
            self.lock_feedback_msg = i18n.t(self.ui_lang, "lock_wrong", n=self.failed_attempts)
        return (True, False)

    def _draw_lock_fb(
        self,
        title: str,
        subtitle: str,
        drawn_nodes: Sequence[int] = (),
        show_lines: bool = False,
        error_msg: str = "",
        allow_cancel: bool = True,
        flash: bool = True,
    ) -> List[eink_renderer.HitBox]:
        """Render lock/enrollment PNG to OUT_PNG and push to framebuffer."""
        hits = pattern_lock.render_lock_screen(
            out_path=OUT_PNG,
            width=self.width,
            height=self.height,
            title=title,
            subtitle=subtitle,
            drawn_nodes=drawn_nodes,
            show_lines=show_lines,
            error_msg=error_msg,
            allow_cancel=allow_cancel,
            lang=self.ui_lang,
        )
        cmd = [self.fbink_bin, "-q"]
        if flash:
            cmd.extend(["-c", "-f"])
        cmd.extend(["-g", f"file={OUT_PNG},halign=CENTER,valign=CENTER"])
        subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return hits

    def run_pattern_enrollment(self) -> int:
        """Interactive 2-step 3x3 pattern setup directly on the Kindle touchscreen."""
        if libevdev is None:
            raise RuntimeError("libevdev is not available on this system")

        first_seq: Optional[List[int]] = None
        err_msg = ""
        fd = open(self.touch_device, "rb")
        try:
            os.set_blocking(fd.fileno(), False)
            dev = libevdev.Device(fd)
            self.acquire_ui(dev)
            layout = pattern_lock.grid_layout(self.width, self.height)

            cur_slot = 0
            slots: Dict[int, Dict[str, Any]] = {0: {"x": None, "y": None, "tid": -1}}
            btn_touch: Optional[int] = None
            drag_nodes: List[int] = []

            def redraw_enroll(flash: bool = True) -> None:
                step = "1/2" if first_seq is None else "2/2"
                sub = i18n.t(self.ui_lang, "enroll_sub_1" if first_seq is None else "enroll_sub_2")
                self._draw_lock_fb(
                    title=i18n.t(self.ui_lang, "enroll_title", step=step),
                    subtitle=sub,
                    drawn_nodes=(),
                    show_lines=False,
                    error_msg=err_msg,
                    allow_cancel=True,
                    flash=flash,
                )

            redraw_enroll(flash=True)
            bx0, by0, bx1, by1 = layout["cancel_rect"]

            while True:
                rlist, _, _ = select.select([fd], [], [], 120.0)
                if not rlist:
                    print("Enrollment timed out")
                    return 1
                try:
                    for ev in dev.events():
                        if ev.matches(libevdev.EV_ABS.ABS_MT_SLOT):
                            cur_slot = ev.value
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_TRACKING_ID):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["tid"] = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_POSITION_X):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["x"] = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_POSITION_Y):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["y"] = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_X):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            if slots[cur_slot]["x"] is None:
                                slots[cur_slot]["x"] = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_Y):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            if slots[cur_slot]["y"] is None:
                                slots[cur_slot]["y"] = ev.value
                        elif ev.matches(libevdev.EV_KEY.BTN_TOUCH):
                            btn_touch = ev.value
                        elif ev.matches(libevdev.EV_SYN.SYN_REPORT):
                            s0 = slots.get(0, {})
                            if s0.get("x") is None or s0.get("y") is None:
                                continue
                            px, py = common.scale_touch_point(
                                int(s0["x"]), int(s0["y"]), self.touch_bounds, self.width, self.height
                            )
                            released = (s0.get("tid") == -1) or (btn_touch == 0)
                            hit = pattern_lock.hit_node(px, py, layout)
                            if hit is not None:
                                drag_nodes = pattern_lock.append_node(drag_nodes, hit)

                            if released:
                                seq = list(drag_nodes)
                                drag_nodes.clear()
                                s0["x"] = None
                                s0["y"] = None
                                btn_touch = None

                                if len(seq) <= 1 and bx0 <= px <= bx1 and by0 <= py <= by1:
                                    print("Enrollment cancelled")
                                    return 1

                                if len(seq) < pattern_lock.MIN_PATTERN_NODES:
                                    err_msg = i18n.t(self.ui_lang, "lock_min_nodes", n=pattern_lock.MIN_PATTERN_NODES)
                                    redraw_enroll(flash=False)
                                    continue

                                if first_seq is None:
                                    first_seq = seq
                                    err_msg = ""
                                    self._draw_lock_fb(
                                        title=i18n.t(self.ui_lang, "enroll_title", step="1/2"),
                                        subtitle=i18n.t(self.ui_lang, "enroll_recorded", n=len(seq)),
                                        drawn_nodes=seq,
                                        show_lines=True,
                                        allow_cancel=False,
                                        flash=False,
                                    )
                                    time.sleep(0.9)
                                    redraw_enroll(flash=True)
                                elif seq != first_seq:
                                    first_seq = None
                                    err_msg = i18n.t(self.ui_lang, "enroll_mismatch")
                                    redraw_enroll(flash=True)
                                else:
                                    new_hash = pattern_lock.hash_pattern(seq)
                                    new_mode = self.lock_mode if self.lock_mode != "off" else "control"
                                    common.update_config_values(
                                        {"LOCK_PATTERN_HASH": new_hash, "LOCK_MODE": new_mode},
                                        self.cfg_path,
                                    )
                                    self._draw_lock_fb(
                                        title=i18n.t(self.ui_lang, "enroll_saved_title"),
                                        subtitle=i18n.t(self.ui_lang, "enroll_saved_sub", mode=new_mode),
                                        drawn_nodes=seq,
                                        show_lines=True,
                                        allow_cancel=False,
                                        flash=True,
                                    )
                                    time.sleep(1.1)
                                    print(f"Pattern saved (mode={new_mode})")
                                    return 0
                except BlockingIOError:
                    pass
                except libevdev.EventsDroppedException:
                    pass
        finally:
            self.release_ui()
            try:
                fd.close()
            except Exception:
                pass

    def _keep_awake(self) -> None:
        """Keep Kindle powerd awake and Wi-Fi reachable while Interactive Dashboard is open."""
        for prop, val in (
            ("preventScreenSaver", "1"),
            ("touchScreenSaverTimeout", "1"),
            ("deferSuspend", "300000"),
        ):
            subprocess.call(
                ["lipc-set-prop", "-i", "com.lab126.powerd", prop, val],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def acquire_ui(self, dev: Any) -> None:
        """Acquire preventScreenSaver, EVIOCGRAB, and pause awesome/pillow if grab succeeded."""
        subprocess.call(
            ["lipc-set-prop", "-i", "com.lab126.powerd", "wakeUp", "1"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._keep_awake()
        try:
            dev.grab()
            self.grabbed_dev = dev
            subprocess.call(
                ["lipc-set-prop", "com.lab126.pillow", "disableEnablePillow", "disable"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.call(["killall", "-STOP", "awesome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.paused_ui = True
        except Exception as exc:
            self.logger.warning("Failed to acquire EVIOCGRAB (running without awesome pause): %s", exc)
            self.grabbed_dev = None
            self.paused_ui = False

    def release_ui(self) -> None:
        """Always release EVIOCGRAB, restore preventScreenSaver=0 and resume awesome/pillow."""
        if self.grabbed_dev is not None:
            try:
                self.grabbed_dev.ungrab()
            except Exception as exc:
                self.logger.debug("ungrab failed: %s", exc)
            self.grabbed_dev = None

        if self.paused_ui:
            subprocess.call(["killall", "-CONT", "awesome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.call(
                ["lipc-set-prop", "com.lab126.pillow", "disableEnablePillow", "enable"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if (
                not self._pending_sleep_handoff
                and not self._pending_reboot
                and not self._pending_restart
                and not self._pending_pattern_enroll
            ):
                rc_kual = 1
                if os.path.exists("/opt/amazon/ebook/booklet/KUALBooklet.jar"):
                    rc_kual = subprocess.call(
                        ["lipc-set-prop", "com.lab126.appmgrd", "start", "app://com.mobileread.ixtab.kindlelauncher"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                if rc_kual != 0:
                    subprocess.call(
                        ["lipc-set-prop", "com.lab126.appmgrd", "start", "app://com.lab126.booklet.home"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            self.paused_ui = False

        subprocess.call(
            ["lipc-set-prop", "-i", "com.lab126.powerd", "preventScreenSaver", "0"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            if os.path.exists(PID_FILE):
                os.remove(PID_FILE)
        except Exception as exc:
            self.logger.debug("Failed to remove PID file: %s", exc)

    def run_self_test(self) -> int:
        """Verify live Lovelace sync, states, history, swipe gestures, and render all views."""
        results: List[Tuple[str, bool, str]] = []
        self.load_data(force_config=True, force_history=True)
        results.append(("lovelace_views", len(self.views) >= 4, f"views={len(self.views)}"))
        results.append(("ha_states", len(self.states) > 50, f"states={len(self.states)}"))

        g_left = classify_gesture(600, 500, 460, 510)
        g_right = classify_gesture(150, 500, 290, 495)
        g_tap = classify_gesture(200, 500, 205, 505)
        results.append(
            ("gestures", (g_left, g_right, g_tap) == ("swipe_left", "swipe_right", "tap"), f"{g_left}/{g_right}/{g_tap}")
        )

        c_seq = (cycle_hours(24), cycle_hours(48), cycle_hours(6))
        results.append(("chart_hours_cycle", c_seq == (48, 6, 24), f"seq={c_seq}"))

        hist_total = 0
        for idx in range(len(self.views)):
            self.view_idx = idx
            hmap = self.load_view_history(force=True)
            hist_total += sum(len(v) for v in hmap.values())
            page_path = f"/tmp/ha_page_{idx}.png"
            self.last_action = i18n.t(self.ui_lang, "selftest_view", idx=idx + 1, total=len(self.views))
            self.render_current(out_path=page_path, flash=(idx == 0))
            with Image.open(page_path) as im:
                ok = (im.size == (self.width, self.height)) and (im.mode == "L")
                results.append((f"render_view_{idx}", ok, f"{page_path} {im.size} {im.mode}"))

        results.append(("history_points", hist_total > 0, f"points={hist_total}"))

        self.view_idx = 0
        self.last_action = i18n.t(self.ui_lang, "ready")
        self.render_current(out_path=OUT_PNG, flash=True)

        for name, ok, detail in results:
            print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
        return 0 if all(r[1] for r in results) else 1

    def run_loop(self) -> None:
        """Main blocking event loop handling swipe, tap, HTTP API commands, and HA refresh."""
        if libevdev is None:
            raise RuntimeError("libevdev is not available on this system")

        def current_refresh_sec() -> int:
            try:
                return max(30, int(self.cfg.get("REFRESH_INTERVAL_SEC", "300")))
            except Exception:
                return 300

        with open(PID_FILE, "w", encoding="utf-8") as pf:
            pf.write(str(os.getpid()))

        def stop_handler(_signum: int, _frame: Any) -> None:
            self.running = False
            if self._wake_w is not None:
                try:
                    os.write(self._wake_w, b"q")
                except OSError:
                    pass

        signal.signal(signal.SIGTERM, stop_handler)
        signal.signal(signal.SIGINT, stop_handler)

        self.logger.info("Touch dashboard started (PID=%s, interval=%ss, lang=%s)", os.getpid(), current_refresh_sec(), self.ui_lang)
        self.load_data(force_config=True, force_history=True)
        self._refresh_status_snapshot()

        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        self._wake_r = wake_r
        self._wake_w = wake_w

        api_port = int(self.cfg.get("API_PORT", "8099") or 8099)
        api_token = self.cfg.get("API_TOKEN", "")
        self._api_server = device_server.KindleApiServer(
            port=api_port,
            get_status_cb=self.get_api_status,
            dispatch_cmd_cb=self.dispatch_api_command,
            api_token=api_token,
            ip_filter_mode=self.ip_filter_mode,
            allowed_ips=self.allowed_ips,
            blocked_ips=self.blocked_ips,
        )
        self._api_server.start()
        self._start_wifi_tracker()

        if self.cfg.get("MDNS_ENABLED", "1") == "1" and self._ip:
            try:
                self._mdns = device_server.MdnsAnnouncer(
                    ip=self._ip,
                    port=self._api_server.server_port,
                    device_id=self._device_id,
                    mac=self._mac,
                    model=self.model_name,
                )
                self._mdns.start()
            except Exception as exc:
                self.logger.warning("mDNS announcer start failed: %s", exc)
                self._mdns = None

        fd = open(self.touch_device, "rb")
        try:
            os.set_blocking(fd.fileno(), False)
            dev = libevdev.Device(fd)
            self.acquire_ui(dev)
            self.render_current(flash=True)

            cur_slot = 0
            slots: Dict[int, Dict[str, Any]] = {0: {"x": None, "y": None, "tid": -1}}
            down_x: Optional[int] = None
            down_y: Optional[int] = None
            btn_touch: Optional[int] = None
            drag_nodes: List[int] = []
            last_action_ts = 0.0
            last_refresh_ts = time.time()
            last_keepalive_ts = time.time()

            while self.running:
                now_loop = time.time()
                if (now_loop - last_keepalive_ts) >= 60.0:
                    self._keep_awake()
                    last_keepalive_ts = now_loop

                timeout = max(1.0, current_refresh_sec() - (now_loop - last_refresh_ts))
                timeout = min(timeout, max(1.0, 60.0 - (now_loop - last_keepalive_ts)))
                if self.lock_mode == "full" and self.is_lock_enabled() and self.is_unlocked() and not self.lock_screen_active:
                    timeout = min(timeout, max(1.0, self.unlocked_until - now_loop))

                rlist, _, _ = select.select([fd, wake_r], [], [], timeout)
                if not self.running:
                    break

                if wake_r in rlist:
                    try:
                        while os.read(wake_r, 64):
                            pass
                    except BlockingIOError:
                        pass
                    cmd_redraw, cmd_flash, cmd_reset_timer = self._process_pending_commands()
                    wifi_redraw = self._wifi_redraw_pending
                    self._wifi_redraw_pending = False
                    if (cmd_redraw or wifi_redraw) and self.running:
                        self.render_current(flash=cmd_flash)
                        if cmd_reset_timer:
                            last_refresh_ts = time.time()

                if not rlist:
                    if self.lock_mode == "full" and self.is_lock_enabled() and not self.is_unlocked() and not self.lock_screen_active:
                        self.lock_screen_active = True
                        self.lock_feedback_msg = ""
                        self.render_current(flash=True)
                    elif (time.time() - last_refresh_ts) >= current_refresh_sec():
                        self.load_data(force_config=False, force_history=True)
                        if not self.lock_screen_active:
                            self.render_current(flash=False)
                        last_refresh_ts = time.time()
                    continue

                if fd not in rlist:
                    continue

                lock_layout = pattern_lock.grid_layout(self.width, self.height) if self.lock_screen_active else None

                try:
                    for ev in dev.events():
                        if ev.matches(libevdev.EV_ABS.ABS_MT_SLOT):
                            cur_slot = ev.value
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_TRACKING_ID):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["tid"] = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_POSITION_X):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["x"] = ev.value
                            if cur_slot == 0 and down_x is None:
                                down_x = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_MT_POSITION_Y):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            slots[cur_slot]["y"] = ev.value
                            if cur_slot == 0 and down_y is None:
                                down_y = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_X):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            if slots[cur_slot]["x"] is None:
                                slots[cur_slot]["x"] = ev.value
                            if cur_slot == 0 and down_x is None:
                                down_x = ev.value
                        elif ev.matches(libevdev.EV_ABS.ABS_Y):
                            slots.setdefault(cur_slot, {"x": None, "y": None, "tid": -1})
                            if slots[cur_slot]["y"] is None:
                                slots[cur_slot]["y"] = ev.value
                            if cur_slot == 0 and down_y is None:
                                down_y = ev.value
                        elif ev.matches(libevdev.EV_KEY.BTN_TOUCH):
                            btn_touch = ev.value
                        elif ev.matches(libevdev.EV_SYN.SYN_REPORT):
                            s0 = slots.get(0, {})
                            if cur_slot == 0 and down_x is None and s0.get("x") is not None:
                                down_x = s0["x"]
                            if cur_slot == 0 and down_y is None and s0.get("y") is not None:
                                down_y = s0["y"]

                            released = (s0.get("tid") == -1) or (btn_touch == 0)
                            if s0.get("x") is not None and s0.get("y") is not None:
                                cx, cy = common.scale_touch_point(
                                    int(s0["x"]), int(s0["y"]), self.touch_bounds, self.width, self.height
                                )
                                if lock_layout is not None:
                                    hit = pattern_lock.hit_node(cx, cy, lock_layout)
                                    if hit is not None:
                                        drag_nodes = pattern_lock.append_node(drag_nodes, hit)

                                if released:
                                    now = time.time()
                                    dx0, dy0 = common.scale_touch_point(
                                        int(down_x if down_x is not None else s0["x"]),
                                        int(down_y if down_y is not None else s0["y"]),
                                        self.touch_bounds,
                                        self.width,
                                        self.height,
                                    )
                                    seq_copy = list(drag_nodes)
                                    drag_nodes.clear()

                                    if (now - last_action_ts) >= 0.30:
                                        last_action_ts = now
                                        try:
                                            if self.lock_screen_active:
                                                redraw, flash = self._handle_lock_release(cx, cy, seq_copy)
                                                lock_layout = pattern_lock.grid_layout(self.width, self.height) if self.lock_screen_active else None
                                            else:
                                                redraw, flash = self.handle_gesture(dx0, dy0, cx, cy)
                                                lock_layout = pattern_lock.grid_layout(self.width, self.height) if self.lock_screen_active else None
                                        except Exception as exc:
                                            self.logger.exception("Unhandled error while handling touch gesture: %s", exc)
                                            redraw, flash = False, False
                                        if redraw and self.running:
                                            self.render_current(flash=flash)
                                            last_refresh_ts = time.time()

                                    s0["x"] = None
                                    s0["y"] = None
                                    down_x = None
                                    down_y = None
                                    btn_touch = None
                except BlockingIOError:
                    pass
                except libevdev.EventsDroppedException:
                    self.logger.debug("Input events dropped (EventsDroppedException)")
        finally:
            self._stop_wifi_tracker()
            if self._mdns is not None:
                self._mdns.stop()
                self._mdns = None
            if self._api_server is not None:
                self._api_server.stop()
                self._api_server = None
            for wfd in (wake_r, wake_w):
                try:
                    os.close(wfd)
                except OSError:
                    pass
            self._wake_r = None
            self._wake_w = None
            self.release_ui()
            try:
                fd.close()
            except Exception:
                pass
            if self._pending_reboot:
                reboot_bin = "/sbin/reboot" if os.path.exists("/sbin/reboot") else "reboot"
                try:
                    subprocess.call(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    subprocess.Popen(
                        [reboot_bin],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    self.logger.info("Triggered system reboot (%s)", reboot_bin)
                except Exception as exc:
                    self.logger.warning("Failed to trigger reboot: %s", exc)
            elif self._pending_restart:
                dash_sh = os.path.join(common.EXT_DIR, "bin", "dashboard.sh")
                try:
                    subprocess.Popen(
                        ["/bin/sh", dash_sh, "touch"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    self.logger.info("Restarted updated touch dashboard")
                except Exception as exc:
                    self.logger.warning("Failed to restart updated dashboard: %s", exc)
            elif self._pending_pattern_enroll:
                dash_sh = os.path.join(common.EXT_DIR, "bin", "dashboard.sh")
                try:
                    enroll_env = dict(os.environ, RESTART_AFTER_ENROLL="1")
                    subprocess.Popen(
                        ["/bin/sh", dash_sh, "set_pattern"],
                        env=enroll_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    self.logger.info("Handed off to 3x3 pattern enrollment (will restart dashboard)")
                except Exception as exc:
                    self.logger.warning("Failed to start pattern enrollment: %s", exc)
            elif self._pending_sleep_handoff:
                dash_sh = os.path.join(common.EXT_DIR, "bin", "dashboard.sh")
                try:
                    subprocess.Popen(
                        ["/bin/sh", dash_sh, "sleep_start"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    self.logger.info("Handed off to Sleep Display mode")
                except Exception as exc:
                    self.logger.warning("Failed to start Sleep Display mode: %s", exc)
            self.logger.info("Touch dashboard exited")


def main() -> None:
    parser = argparse.ArgumentParser(description="Kindle Interactive HA Touch Dashboard")
    parser.add_argument("--render-only", action="store_true", help="Fetch HA data, render view 0, and exit")
    parser.add_argument("--render-sleep", action="store_true", help="Render Sleep Display (2nd dashboard, no controls) and exit")
    parser.add_argument("--self-test", action="store_true", help="Run automated HA sync, swipe, and render self-test")
    parser.add_argument("--set-pattern", action="store_true", help="Draw and save a new 3x3 lock pattern on screen")
    parser.add_argument("--set-pattern-seq", default="", help="Set 3x3 pattern non-interactively (e.g. 1-2-3-6-9)")
    parser.add_argument("--clear-pattern", action="store_true", help="Remove configured 3x3 lock pattern and disable lock")
    parser.add_argument("--set-lang", default="", help="Set display language (en, de, or toggle)")
    parser.add_argument("--add-ha", default="", help="Save a Home Assistant host profile (e.g. http://192.168.1.50:8123)")
    parser.add_argument("--ha-token", default="", help="Long-lived access token for --add-ha")
    parser.add_argument("--dashboard-path", default="kindle-dashboard", help="Dashboard URL path for --add-ha")
    parser.add_argument("--activate", action="store_true", help="Also set the saved --add-ha profile as active in config.sh")
    args = parser.parse_args()

    app = TouchDashboardApp()
    if args.add_ha:
        host, profiles = common.upsert_ha_profile(
            url=args.add_ha,
            token=args.ha_token,
            dashboard_path=args.dashboard_path,
            path=app.profiles_path,
        )
        entry = profiles[host]
        if args.activate:
            common.update_config_values(
                {
                    "HA_URL": entry["url"],
                    "HA_TOKEN": entry["token"],
                    "HA_DASHBOARD_PATH": entry["dashboard_path"],
                },
                app.cfg_path,
            )
            print(f"Saved and activated HA profile {host} ({entry['url']})")
        else:
            print(f"Saved HA profile {host} ({entry['url']})")
        sys.exit(0)
    if args.set_lang:
        req = args.set_lang.strip().lower()
        target_lang = ("de" if app.ui_lang == "en" else "en") if req == "toggle" else common.validate_ui_lang(req)
        common.update_config_values({"UI_LANG": target_lang}, app.cfg_path)
        print(f"UI_LANG={target_lang}")
        sys.exit(0)
    if args.clear_pattern:
        common.update_config_values({"LOCK_PATTERN_HASH": "", "LOCK_MODE": "off"}, app.cfg_path)
        print("Pattern removed (LOCK_MODE=off)")
        sys.exit(0)
    if args.set_pattern_seq:
        seq = pattern_lock.parse_pattern_str(args.set_pattern_seq)
        new_hash = pattern_lock.hash_pattern(seq)
        new_mode = app.lock_mode if app.lock_mode != "off" else "control"
        common.update_config_values({"LOCK_PATTERN_HASH": new_hash, "LOCK_MODE": new_mode}, app.cfg_path)
        print(f"Pattern saved ({len(seq)} nodes, LOCK_MODE={new_mode})")
        sys.exit(0)
    if args.set_pattern:
        sys.exit(app.run_pattern_enrollment())
    if args.self_test:
        sys.exit(app.run_self_test())
    if args.render_sleep:
        sys.exit(app.render_sleep_display())
    if args.render_only:
        app.load_data(force_config=True, force_history=True)
        app.render_current(flash=True)
        print(f"Rendered view 0 to {OUT_PNG}")
        sys.exit(0)
    app.run_loop()


if __name__ == "__main__":
    main()
