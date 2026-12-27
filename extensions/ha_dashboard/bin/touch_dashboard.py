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
import gesture_engine  # noqa: E402
import ha_client  # noqa: E402
import i18n  # noqa: E402
import pairing_crypto  # noqa: E402
import pattern_lock  # noqa: E402

WIDTH = eink_renderer.WIDTH
HEIGHT = eink_renderer.HEIGHT
PID_FILE = "/tmp/ha_dashboard_touch.pid"
OUT_PNG = "/tmp/ha_dashboard_touch.png"
SLEEP_OUT_PNG = "/tmp/ha_dashboard_sleep.png"
SLEEP_LOVELACE_CACHE = "/tmp/ha_dashboard_sleep_lovelace.json"
SLEEP_STARTED_FILE = "/tmp/ha_dashboard_sleep_started.ts"
EXIT_SWITCH_TO_INTERACTIVE = 10
TELEMETRY_EVENT = "kindle_ha_dashboard_telemetry"
COVER_EVENT = "kindle_ha_dashboard_cover"
GESTURE_EVENT = "kindle_ha_dashboard_gesture"
SW_VERSION = "1.14.0"

HISTORY_CACHE_TTL = 60.0
HISTORY_CACHE_MAX_ENTRIES = 16
IMAGE_CACHE_TTL = 60.0
IMAGE_CACHE_MAX_ENTRIES = 12
MARKDOWN_CACHE_TTL = 60.0
MARKDOWN_CACHE_MAX_ENTRIES = 24
STATUS_CACHE_TTL_SEC = 10.0
NET_REFRESH_INTERVAL_SEC = 30.0

UPDATE_MAX_FILES = 64
UPDATE_MAX_UNPACKED_BYTES = 8 * 1024 * 1024
UPDATE_PROTECTED_FILES = frozenset({"config.sh", "ha_profiles.json", "gestures.json", "autostart", ".env", ".env.example"})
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

    def __init__(self, cfg_path: str = common.CFG_FILE, auto_generate_api_token: bool = False) -> None:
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
        self.image_cache: Dict[str, Tuple[float, bytes]] = {}
        self.markdown_cache: Dict[str, Tuple[float, str]] = {}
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
        try:
            self.on_charge_start = common.validate_on_charge_start(
                self.cfg.get("ON_CHARGE_START", "wake_interactive")
            )
        except ValueError:
            self.on_charge_start = "wake_interactive"
        try:
            self.on_charge_end = common.validate_on_charge_end(
                self.cfg.get("ON_CHARGE_END", "wake_interactive")
            )
        except ValueError:
            self.on_charge_end = "wake_interactive"
        self._last_charger_present: Optional[bool] = common.read_charger_present()
        self.api_token = str(self.cfg.get("API_TOKEN") or "").strip()
        if not self.api_token and auto_generate_api_token:
            try:
                self.api_token = common.ensure_api_token(self.cfg, self.cfg_path)
                self.logger.info("Generated initial API_TOKEN and stored it encrypted in config.sh")
            except Exception as exc:
                self.logger.warning("Failed to generate/save API_TOKEN: %s", exc)
                self.api_token = ""
        self.profiles_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "ha_profiles.json")
        self.blocked_ips = common.parse_ip_list(self.cfg.get("BLOCKED_IPS", ""))
        self.ha_profiles = common.load_ha_profiles(self.profiles_path)
        self._seed_current_ha_profile()
        self._ha_token_status: Dict[str, str] = {}
        self.allow_remote_update = (
            str(self.cfg.get("ALLOW_REMOTE_UPDATE", "0")).strip() == "1" and self._has_any_api_token()
        )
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
        self.pairing_screen_active = False
        self._pairing_target_ip = ""
        self.menu_screen_active = False
        self.menu_submenu = "main"
        self.options_page = 0
        self.gestures_screen_active = False
        self.gesture_enroll_active = False
        self._enroll_target_id = ""
        self._enroll_target_name = ""
        self._enroll_samples: List[List[List[float]]] = []
        self._enroll_current_pts: List[gesture_engine.Point] = []
        self._enroll_stroke_id = 0
        self._last_gesture_info: Optional[Dict[str, Any]] = None
        self.gestures_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "gestures.json")
        self.gesture_store = gesture_engine.load_gesture_store(self.gestures_path)
        try:
            if common.migrate_plaintext_secrets(self.cfg_path, self.profiles_path):
                self.logger.info("Migrated plaintext tokens to device-encrypted storage")
        except Exception as exc:
            self.logger.warning("Token migration skipped: %s", exc)
        self._cmd_queue: "queue.Queue[Tuple[Dict[str, Any], threading.Event, Dict[str, Any]]]" = queue.Queue()
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None
        self._status_lock = threading.Lock()
        self._status_snapshot: Dict[str, Any] = {}
        self._status_snapshot_ts: float = 0.0
        self._wifi_signal: str = ""
        self._net_refresh_ts: float = 0.0
        self._api_server: Optional[device_server.KindleApiServer] = None
        self._mdns: Optional[device_server.MdnsAnnouncer] = None
        self._wlan_iface = common.detect_wlan_iface()
        ip, mac = device_server.get_wlan_info(self._wlan_iface)
        self._ip = ip
        self._mac = mac
        self._device_id = device_server.get_device_id(mac)
        self._pairing_session = pairing_crypto.PairingSession(self._device_id)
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

    def _prune_image_cache(self, now: float) -> None:
        """Evict expired entries and enforce bounded RAM cache size for picture cards."""
        expired = [k for k, (ts, _) in self.image_cache.items() if (now - ts) >= IMAGE_CACHE_TTL]
        for k in expired:
            del self.image_cache[k]

        if len(self.image_cache) > IMAGE_CACHE_MAX_ENTRIES:
            ordered = sorted(self.image_cache.items(), key=lambda item: item[1][0])
            excess = len(self.image_cache) - IMAGE_CACHE_MAX_ENTRIES
            for k, _ in ordered[:excess]:
                del self.image_cache[k]

    def _prune_markdown_cache(self, now: float) -> None:
        """Evict expired entries and enforce bounded RAM cache size for markdown templates."""
        expired = [k for k, (ts, _) in self.markdown_cache.items() if (now - ts) >= MARKDOWN_CACHE_TTL]
        for k in expired:
            del self.markdown_cache[k]

        if len(self.markdown_cache) > MARKDOWN_CACHE_MAX_ENTRIES:
            ordered = sorted(self.markdown_cache.items(), key=lambda item: item[1][0])
            excess = len(self.markdown_cache) - MARKDOWN_CACHE_MAX_ENTRIES
            for k, _ in ordered[:excess]:
                del self.markdown_cache[k]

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

        active_host = common.extract_host_from_url(base_url)
        if not str(token or "").strip():
            if active_host:
                self._ha_token_status[active_host] = "missing"
        else:
            try:
                self.states = ha_client.fetch_states(base_url, token)
                self.ha_sync_str = time.strftime("%H:%M:%S")
                if active_host:
                    self._ha_token_status[active_host] = "valid"
            except Exception as exc:
                self.logger.warning("HA states error: %s", exc)
                self.last_action = i18n.t(self.ui_lang, "states_error", err=type(exc).__name__)
                if active_host:
                    status_code = getattr(getattr(exc, "response", None), "status_code", None)
                    if status_code in (401, 403) or "401" in str(exc):
                        self._ha_token_status[active_host] = "invalid"
                    elif active_host not in self._ha_token_status:
                        self._ha_token_status[active_host] = "present"

        self.load_view_history(force=force_history)
        self.load_view_images(force=force_history)
        self.load_view_markdown(force=force_history)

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

    def load_view_images(self, force: bool = False) -> Dict[str, bytes]:
        """Fetch or reuse TTL-cached images for picture / picture-entity cards in active view."""
        if not self.views:
            return {}
        view = self.views[self.view_idx]
        urls = eink_renderer.collect_view_picture_urls(view, self.states)
        if not urls:
            return {}

        images: Dict[str, bytes] = {}
        now = time.time()
        self._prune_image_cache(now)
        base_url = self.cfg.get("HA_URL", "")
        token = self.cfg.get("HA_TOKEN", "")

        for url in urls:
            cached = self.image_cache.get(url)
            if not force and cached and (now - cached[0]) < IMAGE_CACHE_TTL:
                images[url] = cached[1]
                continue
            try:
                raw = ha_client.fetch_image(base_url, token, url)
                self.image_cache[url] = (now, raw)
                self._prune_image_cache(now)
                images[url] = raw
            except Exception as exc:
                self.logger.warning("Image fetch failed (%s): %s", url, exc)
                if cached:
                    images[url] = cached[1]
        return images

    def load_view_markdown(self, force: bool = False) -> Dict[str, str]:
        """Render or reuse TTL-cached Jinja2 templates for markdown cards in active view."""
        if not self.views:
            return {}
        view = self.views[self.view_idx]
        templates = eink_renderer.collect_view_markdown_templates(view)
        if not templates:
            return {}

        rendered: Dict[str, str] = {}
        now = time.time()
        self._prune_markdown_cache(now)
        base_url = self.cfg.get("HA_URL", "")
        token = self.cfg.get("HA_TOKEN", "")

        for tpl in templates:
            cached = self.markdown_cache.get(tpl)
            if not force and cached and (now - cached[0]) < MARKDOWN_CACHE_TTL:
                rendered[tpl] = cached[1]
                continue
            try:
                out = ha_client.render_template(base_url, token, tpl)
                self.markdown_cache[tpl] = (now, out)
                self._prune_markdown_cache(now)
                rendered[tpl] = out
            except Exception as exc:
                self.logger.warning("Markdown template render failed: %s", exc)
                if cached:
                    rendered[tpl] = cached[1]
        return rendered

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

    def _has_any_api_token(self) -> bool:
        """Return True when at least one paired HA instance token or manual API_TOKEN is active."""
        return bool(self.api_token) or bool(common.get_paired_api_tokens(self.ha_profiles))

    def _sync_api_tokens(self) -> None:
        """Push active per-instance paired tokens to the HTTP server and enforce Remote Update guard."""
        paired = common.get_paired_api_tokens(self.ha_profiles)
        if self._api_server is not None:
            self._api_server.set_client_tokens(paired)
            self._api_server.set_api_token(self.api_token)
        if not self._has_any_api_token() and self.allow_remote_update:
            self.allow_remote_update = False
            self.cfg["ALLOW_REMOTE_UPDATE"] = "0"
            try:
                common.update_config_values({"ALLOW_REMOTE_UPDATE": "0"}, self.cfg_path)
            except Exception as exc:
                self.logger.warning("Failed to disable ALLOW_REMOTE_UPDATE after last revoke: %s", exc)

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
        existing = self.ha_profiles.get(host) or {}
        if existing and existing.get("url") == cur_url.rstrip("/") and (existing.get("token") == cur_token or not cur_token):
            return
        if existing and not cur_token:
            cur_token = existing.get("token", "")
        api_tok = str(existing.get("api_token") or "").strip()
        pairing_state = "paired" if api_tok else str(existing.get("pairing_state") or "none")
        self.ha_profiles[host] = {
            "url": cur_url.rstrip("/"),
            "token": cur_token,
            "dashboard_path": cur_dash,
            "api_token": api_tok,
            "pairing_state": pairing_state,
            "client_id": str(existing.get("client_id") or "").strip(),
        }
        if cur_token:
            try:
                common.save_ha_profiles(self.ha_profiles, self.profiles_path)
            except Exception as exc:
                self.logger.warning("Failed to seed ha_profiles.json: %s", exc)

    def _is_ip_allowed(self, ip: str) -> bool:
        if ip in ("127.0.0.1", "::1"):
            return True
        return ip not in self.blocked_ips

    def _sync_ip_policy(self) -> None:
        if self._api_server is not None:
            self._api_server.set_blocked_ips(self.blocked_ips)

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
            api_tok = str(profile.get("api_token") or "").strip()
            pairing_state = (
                "paired"
                if api_tok
                else ("revoked" if str(profile.get("pairing_state") or "").lower() == "revoked" else "none")
            )
            if not has_token:
                ha_token_status = "missing"
            else:
                ha_token_status = self._ha_token_status.get(host, "present")
            last_seen_ts = float(seen["last_seen"]) if seen and seen.get("last_seen") is not None else None
            age_sec = int(max(0.0, now - last_seen_ts)) if last_seen_ts is not None else None
            entries.append(
                {
                    "ip": host,
                    "allowed": self._is_ip_allowed(host),
                    "is_active_ha": is_active,
                    "has_token": has_token,
                    "pairing_state": pairing_state,
                    "ha_token_status": ha_token_status,
                    "last_seen_age_sec": age_sec,
                    "last_seen_ts": last_seen_ts or 0.0,
                    "ha_url": ha_url,
                }
            )

        entries.sort(
            key=lambda e: (
                not e["is_active_ha"],
                e["pairing_state"] != "paired",
                -e["last_seen_ts"],
                e["ip"],
            )
        )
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

        # Ensure the selected HA host is not blocked
        try:
            ip_norm = common.validate_ip_address(host)
            if ip_norm in self.blocked_ips:
                self.blocked_ips = [x for x in self.blocked_ips if x != ip_norm]
        except ValueError:
            pass

        self.cfg["HA_URL"] = target_url
        self.cfg["HA_TOKEN"] = target_token
        self.cfg["HA_DASHBOARD_PATH"] = target_dash
        self.cfg["BLOCKED_IPS"] = ",".join(self.blocked_ips)
        common.update_config_values(
            {
                "HA_URL": target_url,
                "HA_TOKEN": target_token,
                "HA_DASHBOARD_PATH": target_dash,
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
        self.options_page = 0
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

    def _push_telemetry_to_ha(
        self,
        batt_info: Dict[str, Optional[int]],
        fl: int,
        wifi_sig: str,
    ) -> bool:
        """Push Kindle battery & connectivity telemetry to HA during brief Sleep wakeups."""
        base_url = str(self.cfg.get("HA_URL") or "").strip()
        token = str(self.cfg.get("HA_TOKEN") or "").strip()
        if not base_url or not token or not self._device_id:
            return False
        batt_ma = batt_info.get("ma")
        sys_sens = common.read_pw2_system_sensors()
        payload: Dict[str, Any] = {
            "device_id": self._device_id,
            "battery_pct": batt_info.get("pct"),
            "battery_mv": batt_info.get("mv"),
            "battery_ma": batt_ma,
            "battery_mah": batt_info.get("mah"),
            "battery_temp_c": batt_info.get("temp_c"),
            "battery_cycles": batt_info.get("cycles"),
            "cover_open": sys_sens.get("cover_open"),
            "storage_free_mb": sys_sens.get("storage_free_mb"),
            "memory_used_pct": sys_sens.get("memory_used_pct"),
            "uptime_sec": sys_sens.get("uptime_sec"),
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

    def _push_cover_event_to_ha(self, cover_open: bool) -> bool:
        """Push an immediate cover open/close event to HA."""
        base_url = str(self.cfg.get("HA_URL") or "").strip()
        token = str(self.cfg.get("HA_TOKEN") or "").strip()
        if not base_url or not token or not self._device_id:
            return False
        payload: Dict[str, Any] = {
            "device_id": self._device_id,
            "cover_open": bool(cover_open),
            "state": "open" if cover_open else "closed",
            "ts": int(time.time()),
        }
        try:
            ha_client.fire_event(base_url, token, COVER_EVENT, payload, timeout=5.0)
            self.logger.info("Pushed cover event to HA (cover_open=%s)", payload["cover_open"])
            return True
        except Exception as exc:
            self.logger.warning("Failed pushing cover event to HA: %s", exc)
            return False

    def _start_cover_watcher(self) -> None:
        """Start a lightweight background watcher for PW2 hall sensor changes."""
        initial = common.read_cover_open()
        if initial is None:
            return

        def _watch() -> None:
            last_state = initial
            while self.running:
                time.sleep(0.5)
                if not self.running:
                    break
                cur = common.read_cover_open()
                if cur is not None and cur != last_state:
                    last_state = cur
                    try:
                        with self._status_lock:
                            self._status_snapshot["cover_open"] = bool(cur)
                    except Exception:
                        pass
                    self._push_cover_event_to_ha(cur)

        t = threading.Thread(target=_watch, name="cover-watcher", daemon=True)
        t.start()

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

        states_fetched = False
        telemetry_pushed = False
        for attempt in range(4):
            try:
                self.states = ha_client.fetch_states(base_url, token)
                self.ha_sync_str = time.strftime("%H:%M:%S")
                states_fetched = True
                telemetry_pushed = self._push_telemetry_to_ha(batt_info, fl, wifi_sig)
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
            self._push_telemetry_to_ha(batt_info, fl, wifi_sig)
        if check_ha_wakeup and not states_fetched and self.states:
            if self._sync_sleep_settings_from_ha(self.states):
                return EXIT_SWITCH_TO_INTERACTIVE
        telemetry = {
            "batt": f"{batt_info['pct']}%" if batt_info["pct"] is not None else "?",
            "fl": fl,
            "fl_max": self.frontlight_max,
        }
        hist_map = self.load_view_history(force=False)
        img_map = self.load_view_images(force=False)
        md_map = self.load_view_markdown(force=False)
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
            images_map=img_map,
            markdown_map=md_map,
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
        elif self.gesture_enroll_active:
            self.hit_boxes = self.renderer.render_gesture_enroll_screen(
                out_path=out_path,
                name=self._enroll_target_name or self._enroll_target_id,
                samples_done=len(self._enroll_samples),
                current_pts=self._enroll_current_pts,
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.gestures_screen_active:
            self.hit_boxes = self.renderer.render_gestures_screen(
                out_path=out_path,
                store=self.gesture_store,
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.pairing_screen_active:
            api_port = self._api_server.server_port if self._api_server is not None else int(self.cfg.get("API_PORT", "8099") or 8099)
            self.hit_boxes = self.renderer.render_pairing_screen(
                out_path=out_path,
                pairing_info=self._pairing_session.status(),
                device_ip=self._ip or "-",
                api_port=api_port,
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.clients_screen_active:
            self.hit_boxes = self.renderer.render_clients_screen(
                out_path=out_path,
                clients=self._build_client_entries(),
                active_ha_url=str(self.cfg.get("HA_URL", "") or ""),
                telemetry=telemetry,
                last_action=self.last_action,
            )
        elif self.menu_screen_active:
            autostart_path = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "autostart")
            paired_cnt = len(common.get_paired_api_tokens(self.ha_profiles))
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
                    "paired_count": paired_cnt,
                    "has_manual_token": bool(self.api_token),
                    "on_charge_start": self.on_charge_start,
                    "on_charge_end": self.on_charge_end,
                },
                telemetry=telemetry,
                last_action=self.last_action,
                submenu=self.menu_submenu,
                options_page=self.options_page,
            )
        else:
            hist_map = self.load_view_history(force=False)
            img_map = self.load_view_images(force=False)
            md_map = self.load_view_markdown(force=False)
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
                images_map=img_map,
                markdown_map=md_map,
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
        self._refresh_status_snapshot(telemetry=telemetry, batt_info=batt_info, refresh_net=False)

    @staticmethod
    def _gesture_store_for_status(store: Dict[str, Any]) -> Dict[str, Any]:
        """Return a thread-safe shallow snapshot without internal recognizer caches."""
        templates = [
            {k: v for k, v in item.items() if not str(k).startswith("_")}
            for item in (store.get("templates") or [])
            if isinstance(item, dict)
        ]
        sliders = [dict(item) for item in (store.get("sliders") or []) if isinstance(item, dict)]
        return {
            "version": store.get("version", 1),
            "updated_ts": store.get("updated_ts", 0),
            "templates": templates,
            "sliders": sliders,
        }

    def _refresh_status_snapshot(
        self,
        telemetry: Optional[Dict[str, Any]] = None,
        batt_info: Optional[Dict[str, Optional[Any]]] = None,
        refresh_net: bool = True,
    ) -> Dict[str, Any]:
        """Build thread-safe device status dictionary from live hardware + app state."""
        now_mono = time.monotonic()
        if refresh_net or not self._ip or (now_mono - self._net_refresh_ts) >= NET_REFRESH_INTERVAL_SEC:
            ip, mac = device_server.get_wlan_info(self._wlan_iface)
            if ip:
                self._ip = ip
            if mac:
                self._mac = mac
            self._wifi_signal = common.run_cmd(["lipc-get-prop", "com.lab126.wifid", "signalStrength"]) or ""
            self._net_refresh_ts = now_mono

        if batt_info is None:
            batt_info = common.read_battery_info()
        sys_sens = common.read_pw2_system_sensors()
        batt_pct = batt_info["pct"]
        batt_mv = batt_info["mv"]
        batt_ma = batt_info["ma"]
        fl = telemetry["fl"] if telemetry and isinstance(telemetry.get("fl"), int) else get_frontlight()
        wifi_sig = self._wifi_signal
        up_sec = sys_sens.get("uptime_sec")
        uptime = f"up {up_sec // 3600}h {(up_sec % 3600) // 60}m" if isinstance(up_sec, int) else ""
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
            "battery_mah": batt_info.get("mah"),
            "battery_temp_c": batt_info.get("temp_c"),
            "battery_cycles": batt_info.get("cycles"),
            "cover_open": sys_sens.get("cover_open"),
            "storage_free_mb": sys_sens.get("storage_free_mb"),
            "memory_used_pct": sys_sens.get("memory_used_pct"),
            "uptime_sec": sys_sens.get("uptime_sec"),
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
            "api_token_configured": self._has_any_api_token(),
            "paired_clients_count": len(common.get_paired_api_tokens(self.ha_profiles)),
            "ha_token_configured": bool(str(self.cfg.get("HA_TOKEN") or "").strip()),
            "on_charge_start": self.on_charge_start,
            "on_charge_end": self.on_charge_end,
            "blocked_ips": list(self.blocked_ips),
            "gestures_updated_ts": self.gesture_store.get("updated_ts", 0),
            "gestures_count": len(self.gesture_store.get("templates") or []),
            "sliders_count": len(self.gesture_store.get("sliders") or []),
            "gestures_config": self._gesture_store_for_status(self.gesture_store),
            "last_gesture": dict(self._last_gesture_info) if isinstance(self._last_gesture_info, dict) else None,
        }
        with self._status_lock:
            self._status_snapshot = snap
            self._status_snapshot_ts = time.monotonic()
        return snap

    def _enqueue_main_command(self, cmd: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        """Enqueue a command onto the main loop and await completion."""
        done = threading.Event()
        box: Dict[str, Any] = {}
        self._cmd_queue.put((cmd, done, box))
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        if not done.wait(timeout=timeout):
            raise TimeoutError("Control command timed out")
        return box

    def get_api_status(self) -> Dict[str, Any]:
        """Return thread-safe telemetry/status JSON for HTTP /api/status callers."""
        now = time.monotonic()
        with self._status_lock:
            cached = dict(self._status_snapshot) if self._status_snapshot else None
            age = now - self._status_snapshot_ts
        if cached is not None and age < STATUS_CACHE_TTL_SEC:
            return cached
        if self._wake_w is not None:
            if not self.running:
                if cached is not None:
                    cached["dashboard_active"] = False
                    return cached
                return {}
            try:
                res = self._enqueue_main_command({"action": "_refresh_status"}, timeout=2.0)
                if isinstance(res.get("status"), dict):
                    return dict(res["status"])
            except Exception:
                if cached is not None:
                    return cached
        return dict(self._refresh_status_snapshot())

    def dispatch_api_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Enqueue an external HTTP /api/control or /api/update command onto main loop."""
        action = str(cmd.get("action") or "").strip()
        if action.startswith("_"):
            return {"ok": False, "error": f"Unknown action: {action}"}
        wait_sec = 30.0 if action == "apply_update" else 8.0
        return self._enqueue_main_command(cmd, timeout=wait_sec)

    def _execute_pairing_step(
        self,
        step: str,
        client_ip: str,
        body: Dict[str, Any],
    ) -> Tuple[int, Dict[str, Any], bool, bool]:
        """Run one SPEKE pairing step on the main thread. Returns (code, payload, redraw, flash)."""
        if step == "hello":
            code, payload = self._pairing_session.handle_hello(client_ip)
            return code, payload, False, False

        if step == "finish":
            code, payload, derived_token = self._pairing_session.handle_finish(
                client_ip=client_ip,
                nonce_hex=str(body.get("nonce") or ""),
                client_pub_hex=str(body.get("client_pub") or ""),
                confirm_ha=str(body.get("confirm") or ""),
            )
            if code == 200 and derived_token:
                client_id = str(body.get("client_id") or "").strip()
                host_key, profiles = common.set_client_pairing_token(
                    host=client_ip or "unknown",
                    api_token=derived_token,
                    client_id=client_id,
                    path=self.profiles_path,
                )
                self.ha_profiles = profiles
                self._sync_api_tokens()
                self.pairing_screen_active = False
                self.clients_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "clients_paired_toast", ip=host_key)
                self.logger.info("SPEKE pairing succeeded for HA instance %s", host_key)
                payload["status"] = self._refresh_status_snapshot()
                return 200, payload, True, True
            if code == 401:
                return 401, payload, bool(self.pairing_screen_active), False
            return code, payload, False, False

        return 400, {"ok": False, "error": "unknown_pairing_step"}, False, False

    def handle_pairing_request(
        self,
        step: str,
        client_ip: str,
        body: Dict[str, Any],
    ) -> Tuple[int, Dict[str, Any]]:
        """HTTP server callback for /api/pair/hello and /api/pair/finish."""
        if self._wake_w is not None and self.running:
            res = self._enqueue_main_command(
                {"action": "_pairing_step", "step": step, "client_ip": client_ip, "body": dict(body or {})},
                timeout=8.0,
            )
            return int(res.get("status_code") or 500), dict(res.get("payload") or {"ok": False, "error": "pairing_error"})
        code, payload, _redraw, _flash = self._execute_pairing_step(step, client_ip, body)
        return code, payload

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
                if action == "_refresh_status":
                    snap = self._refresh_status_snapshot()
                    box.update({"ok": True, "action": action, "status": snap})
                    done.set()
                    continue
                if action == "_pairing_step":
                    raw_body = cmd.get("body")
                    pair_body: Dict[str, Any] = raw_body if isinstance(raw_body, dict) else {}
                    p_code, p_payload, p_redraw, p_flash = self._execute_pairing_step(
                        step=str(cmd.get("step") or ""),
                        client_ip=str(cmd.get("client_ip") or ""),
                        body=pair_body,
                    )
                    if p_redraw:
                        redraw = True
                    if p_flash:
                        flash = True
                    box.update({"status_code": p_code, "payload": p_payload})
                    done.set()
                    continue
                elif action == "set_frontlight":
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
                    if "on_charge_start" in cmd and cmd["on_charge_start"] is not None:
                        ocs = common.validate_on_charge_start(str(cmd["on_charge_start"]))
                        self.on_charge_start = ocs
                        self.cfg["ON_CHARGE_START"] = ocs
                        updates["ON_CHARGE_START"] = ocs
                        self._last_charger_present = common.read_charger_present()
                    if "on_charge_end" in cmd and cmd["on_charge_end"] is not None:
                        oce = common.validate_on_charge_end(str(cmd["on_charge_end"]))
                        self.on_charge_end = oce
                        self.cfg["ON_CHARGE_END"] = oce
                        updates["ON_CHARGE_END"] = oce
                        self._last_charger_present = common.read_charger_present()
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
                    if ha_token:
                        self._ha_token_status[host] = "present"
                    if bool(cmd.get("activate", False)):
                        self._switch_ha_host(host)
                        redraw = True
                        flash = True
                        reset_timer = True
                    else:
                        self.last_action = i18n.t(self.ui_lang, "clients_profile_saved", host=host)
                        redraw = bool(self.clients_screen_active)
                        flash = False
                elif action == "upsert_gesture":
                    item_type = str(cmd.get("item_type") or "template").strip().lower()
                    item = cmd.get("item")
                    if not isinstance(item, dict):
                        raise ValueError("Missing gesture item dict")
                    updated = gesture_engine.upsert_gesture_item(self.gesture_store, item_type, item)
                    self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                    self.last_action = i18n.t(self.ui_lang, "gesture_saved", name=item.get("name") or item.get("id"))
                    redraw = bool(self.gestures_screen_active)
                    flash = False
                elif action == "delete_gesture":
                    gid = str(cmd.get("id") or "").strip()
                    if not gid:
                        raise ValueError("Missing gesture id")
                    updated = gesture_engine.delete_gesture_item(self.gesture_store, gid)
                    self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                    self.last_action = i18n.t(self.ui_lang, "gesture_deleted", name=gid)
                    redraw = bool(self.gestures_screen_active)
                    flash = False
                elif action == "import_gestures":
                    raw_store = cmd.get("store")
                    if not isinstance(raw_store, dict):
                        raise ValueError("Missing gestures store dict")
                    self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, raw_store)
                    self.last_action = i18n.t(self.ui_lang, "ha_config_saved")
                    redraw = bool(self.gestures_screen_active)
                    flash = False
                elif action == "verify_auth":
                    redraw = False
                    flash = False
                elif action == "export_gestures":
                    redraw = False
                    flash = False
                elif action == "apply_update":
                    if not self._has_any_api_token():
                        box.update(
                            {
                                "ok": False,
                                "status_code": 401,
                                "error": "An active paired HA instance or API_TOKEN is required before Remote Update can be used",
                            }
                        )
                        continue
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
            kind, (x0, y0, x1, y1), _ = item
            if kind == "tile_slider":
                continue
            if x0 <= x <= x1 and y0 <= y <= y1:
                return item
        return None

    def _find_tile_slider_hit(self, x: int, y: int) -> Optional[Tuple[str, Tuple[int, int, int, int]]]:
        """Return (entity_id, card_bounds) if (x, y) starts inside a controllable tile slider."""
        for kind, rect, payload in reversed(self.hit_boxes):
            if kind == "tile_slider" and payload:
                x0, y0, x1, y1 = rect
                if x0 <= x <= x1 and y0 <= y <= y1:
                    return (str(payload), rect)
        return None

    def _push_gesture_event_to_ha(self, payload: Dict[str, Any]) -> None:
        """Fire kindle_ha_dashboard_gesture event to HA (best effort)."""
        base_url = str(self.cfg.get("HA_URL") or "").strip()
        token = str(self.cfg.get("HA_TOKEN") or "").strip()
        if not base_url or not token or not self._device_id:
            return
        full_payload = dict(payload)
        full_payload["device_id"] = self._device_id
        full_payload["ts"] = int(time.time())
        self._last_gesture_info = full_payload
        try:
            ha_client.fire_event(base_url, token, GESTURE_EVENT, full_payload, timeout=5.0)
            self.logger.info("Pushed gesture event to HA: %s", full_payload)
        except Exception as exc:
            self.logger.warning("Failed pushing gesture event to HA: %s", exc)

    def _has_multistroke_template(self) -> bool:
        """Return True if any enabled template uses >= 2 strokes."""
        for tpl in self.gesture_store.get("templates") or []:
            if not tpl.get("enabled", True):
                continue
            for sample in tpl.get("samples") or []:
                if len({int(p[2]) if len(p) >= 3 else 0 for p in sample}) >= 2:
                    return True
        return False

    def _commit_enroll_current(self) -> bool:
        """Move current enrollment strokes into _enroll_samples; return True if added."""
        if len(self._enroll_current_pts) >= 2 and not gesture_engine.is_short_tap(self._enroll_current_pts):
            self._enroll_samples.append([[round(p[0], 1), round(p[1], 1), int(p[2])] for p in self._enroll_current_pts])
            self._enroll_current_pts = []
            self._enroll_stroke_id = 0
            return True
        return False

    def _default_chart_hours(self, chart_key: str) -> int:
        """Look up configured default hours_to_show for chart_key in active view."""
        if not self.views:
            return 24
        for key, def_h, _ in eink_renderer.collect_view_chart_entities(self.views[self.view_idx]):
            if key == chart_key:
                return def_h
        return 24

    def _call_ha_service_safe(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Invoke HA service without deadlocking if HA calls back into Kindle /api/control."""
        res_box: Dict[str, Any] = {}

        def _worker() -> None:
            try:
                res_box["status"] = ha_client.call_service(
                    self.cfg["HA_URL"], self.cfg["HA_TOKEN"], domain, service, entity_id, data=data
                )
            except Exception as exc:
                res_box["error"] = exc

        t = threading.Thread(target=_worker, name="ha-svc-call", daemon=True)
        t.start()
        while t.is_alive():
            self._process_pending_commands()
            t.join(0.05)
        self._process_pending_commands()
        if "error" in res_box:
            raise res_box["error"]
        return int(res_box.get("status", 200))

    def _refresh_entity_after_action(self, entity_id: str, service_domain: str = "") -> None:
        """Refresh one entity state, falling back to full fetch for multi-entity triggers."""
        base_url = self.cfg["HA_URL"]
        token = self.cfg["HA_TOKEN"]
        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        full_domains = ("scene", "script", "automation", "group", "button", "input_button")
        if (
            not entity_id
            or domain in full_domains
            or service_domain in ("scene", "script", "automation", "homeassistant")
        ):
            self.states = ha_client.fetch_states(base_url, token)
            self.ha_sync_str = time.strftime("%H:%M:%S")
            return
        state = ha_client.fetch_entity_state(base_url, token, entity_id)
        if state is not None:
            self.states[entity_id] = state
        else:
            self.states = ha_client.fetch_states(base_url, token)
        self.ha_sync_str = time.strftime("%H:%M:%S")

    def _handle_custom_stroke(
        self,
        down_x: int,
        down_y: int,
        cur_x: int,
        cur_y: int,
        pts: Sequence[gesture_engine.Point],
    ) -> Optional[Tuple[bool, bool]]:
        """Evaluate tile slider, continuous circle slider, and $P discrete templates."""
        if gesture_engine.is_short_tap(pts) or gesture_engine.is_straight_horizontal_swipe(pts, swipe_px=float(self.swipe_px)):
            return None

        if self.is_lock_enabled() and not self.is_unlocked():
            self.pending_gesture = (down_x, down_y, cur_x, cur_y)
            self.lock_screen_active = True
            self.lock_feedback_msg = ""
            self.last_action = i18n.t(self.ui_lang, "lock_enter_prompt")
            return (True, False)

        # 1. Vertical tile slider inside controllable card bounds
        tile_hit = self._find_tile_slider_hit(down_x, down_y)
        if tile_hit is not None:
            eid, card_bounds = tile_hit
            v_res = gesture_engine.analyze_vertical_tile_slider(pts, card_bounds)
            if v_res is not None:
                call_info = gesture_engine.compute_entity_slider_call(eid, self.states.get(eid), v_res["delta_pct"])
                if call_info is not None:
                    domain, service, srv_data, new_val, disp = call_info
                    try:
                        extra = {k: v for k, v in srv_data.items() if k != "entity_id"}
                        self._call_ha_service_safe(domain, service, eid, data=extra or None)
                        time.sleep(0.25)
                        self._refresh_entity_after_action(eid, domain)
                        friendly = ((self.states.get(eid) or {}).get("attributes") or {}).get("friendly_name") or eid
                        self.last_action = i18n.t(self.ui_lang, "slider_updated", name=friendly, val=disp)
                        self._push_gesture_event_to_ha(
                            {
                                "kind": "slider",
                                "gesture_id": f"tile_{domain}",
                                "name": friendly,
                                "entity_id": eid,
                                "value": new_val,
                                "delta": v_res["delta_pct"],
                            }
                        )
                    except Exception as exc:
                        self.logger.warning("Tile slider call failed (%s): %s", eid, exc)
                        self.last_action = i18n.t(self.ui_lang, "toggle_error", eid=eid, err=type(exc).__name__)
                    return (True, False)

        # 2. Continuous circle sliders (e.g. Frontlight live circle or bound HA entity)
        circ = gesture_engine.analyze_circle_gesture(pts)
        if circ is not None:
            for sl in self.gesture_store.get("sliders") or []:
                if not sl.get("enabled", True) or str(sl.get("kind") or "circle") != "circle":
                    continue
                target = str(sl.get("target") or "frontlight")
                sname = str(sl.get("name") or sl.get("id") or "slider")
                if target == "frontlight":
                    cur_fl = get_frontlight()
                    step_delta = int(round((circ["delta_pct"] / 100.0) * float(self.frontlight_max)))
                    if step_delta == 0:
                        step_delta = 1 if circ["delta_pct"] > 0 else -1
                    nv = set_frontlight(cur_fl + step_delta, self.frontlight_max)
                    self.last_action = i18n.t(self.ui_lang, "slider_updated", name=sname, val=f"{nv}/{self.frontlight_max}")
                    self._push_gesture_event_to_ha(
                        {
                            "kind": "slider",
                            "gesture_id": str(sl.get("id") or "frontlight_circle"),
                            "name": sname,
                            "value": nv,
                            "delta": circ["delta_pct"],
                        }
                    )
                    return (True, False)
                eid = str(sl.get("entity_id") or "").strip()
                if eid:
                    call_info = gesture_engine.compute_entity_slider_call(eid, self.states.get(eid), circ["delta_pct"])
                    if call_info is not None:
                        domain, service, srv_data, new_val, disp = call_info
                        try:
                            extra = {k: v for k, v in srv_data.items() if k != "entity_id"}
                            self._call_ha_service_safe(domain, service, eid, data=extra or None)
                            time.sleep(0.25)
                            self._refresh_entity_after_action(eid, domain)
                            self.last_action = i18n.t(self.ui_lang, "slider_updated", name=sname, val=disp)
                            self._push_gesture_event_to_ha(
                                {
                                    "kind": "slider",
                                    "gesture_id": str(sl.get("id") or ""),
                                    "name": sname,
                                    "entity_id": eid,
                                    "value": new_val,
                                    "delta": circ["delta_pct"],
                                }
                            )
                        except Exception as exc:
                            self.logger.warning("Circle slider call failed (%s): %s", eid, exc)
                            self.last_action = i18n.t(self.ui_lang, "toggle_error", eid=eid, err=type(exc).__name__)
                        return (True, False)

        # 3. Discrete $P templates
        match = gesture_engine.recognize_gesture(pts, self.gesture_store.get("templates") or [])
        if match is not None:
            pct_score = int(round(float(match["score"]) * 100.0))
            self.last_action = i18n.t(self.ui_lang, "gesture_triggered", name=match["name"], score=pct_score)
            act = match.get("action") or "ha_event"
            eid = str(match.get("entity_id") or "").strip()
            if act == "refresh":
                self.history_cache.clear()
                self.load_data(force_config=True, force_history=True)
            elif act == "sleep":
                self._pending_sleep_handoff = True
                self.running = False
            elif act == "ha_service" and eid and match.get("service"):
                srv = str(match["service"])
                dom, srv_name = srv.split(".", 1) if "." in srv else (eid.split(".", 1)[0], srv)
                try:
                    self._call_ha_service_safe(
                        dom,
                        srv_name,
                        eid,
                        data=match.get("service_data") or None,
                    )
                    time.sleep(0.25)
                    self._refresh_entity_after_action(eid, dom)
                except Exception as exc:
                    self.logger.warning("Gesture service failed (%s): %s", eid, exc)
            self._push_gesture_event_to_ha(
                {
                    "kind": "gesture",
                    "gesture_id": match["id"],
                    "name": match["name"],
                    "score": match["score"],
                    "entity_id": eid,
                    "event_name": match.get("event_name") or match["id"],
                }
            )
            return (True, False)

        return None

    def handle_gesture(
        self,
        down_x: int,
        down_y: int,
        cur_x: int,
        cur_y: int,
        stroke_pts: Optional[Sequence[gesture_engine.Point]] = None,
    ) -> Tuple[bool, bool]:
        """Process swipe, tap, custom $P gesture, or continuous slider. Returns (should_redraw, flash)."""
        kind = classify_gesture(down_x, down_y, cur_x, cur_y, swipe_px=self.swipe_px)

        if self.gesture_enroll_active:
            hit = self.hit_test(cur_x, cur_y) if kind == "tap" else None
            if hit is not None:
                action, _, _ = hit
                if action == "enroll_cancel":
                    self.gesture_enroll_active = False
                    self.gestures_screen_active = True
                    self._enroll_current_pts = []
                    self._enroll_samples = []
                    self._enroll_stroke_id = 0
                    self.last_action = i18n.t(self.ui_lang, "gestures_title")
                    return (True, True)
                if action == "enroll_clear":
                    self._enroll_current_pts = []
                    self._enroll_stroke_id = 0
                    return (True, False)
                if action == "enroll_accept":
                    self._commit_enroll_current()
                    return (True, False)
                if action == "enroll_save":
                    self._commit_enroll_current()
                    if len(self._enroll_samples) >= 2:
                        updated = gesture_engine.upsert_gesture_item(
                            self.gesture_store,
                            "template",
                            {
                                "id": self._enroll_target_id,
                                "name": self._enroll_target_name or self._enroll_target_id,
                                "samples": list(self._enroll_samples),
                            },
                        )
                        self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                        self.last_action = i18n.t(
                            self.ui_lang,
                            "gesture_saved",
                            name=self._enroll_target_name or self._enroll_target_id,
                        )
                        self.gesture_enroll_active = False
                        self.gestures_screen_active = True
                        self._enroll_current_pts = []
                        self._enroll_samples = []
                        self._enroll_stroke_id = 0
                        return (True, True)
                    return (True, False)

            # Collect drawn points inside enrollment canvas box
            pts_in = list(stroke_pts or [])
            if len(pts_in) >= 2 and not gesture_engine.is_short_tap(pts_in):
                sid = self._enroll_stroke_id
                for px, py, _ in pts_in:
                    self._enroll_current_pts.append((float(px), float(py), sid))
                self._enroll_stroke_id += 1
                return (True, False)
            return (False, False)

        if self.gestures_screen_active:
            if kind != "tap":
                return (False, False)
            hit = self.hit_test(cur_x, cur_y)
            if not hit:
                return (False, False)
            action, _, payload = hit
            if action == "gesture_back_options":
                self.gestures_screen_active = False
                self.menu_screen_active = True
                self.menu_submenu = "options"
                self.last_action = i18n.t(self.ui_lang, "menu_options_title")
                return (True, True)
            if action == "gesture_add_new":
                existing_ids = {str(t.get("id") or "") for t in (self.gesture_store.get("templates") or [])}
                idx_n = len(existing_ids) + 1
                while f"gesture_{idx_n}" in existing_ids:
                    idx_n += 1
                new_id = f"gesture_{idx_n}"
                new_name = f"Geste {idx_n}" if self.ui_lang == "de" else f"Gesture {idx_n}"
                updated = gesture_engine.upsert_gesture_item(
                    self.gesture_store,
                    "template",
                    {"id": new_id, "name": new_name, "action": "ha_event", "enabled": True, "samples": []},
                )
                self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                self._enroll_target_id = new_id
                self._enroll_target_name = new_name
                self._enroll_samples = []
                self._enroll_current_pts = []
                self._enroll_stroke_id = 0
                self.gestures_screen_active = False
                self.gesture_enroll_active = True
                return (True, True)
            if action == "gesture_train":
                gid = str(payload or "")
                tpl = next((t for t in (self.gesture_store.get("templates") or []) if t.get("id") == gid), None)
                if tpl is not None:
                    self._enroll_target_id = gid
                    self._enroll_target_name = str(tpl.get("name") or gid)
                    self._enroll_samples = []
                    self._enroll_current_pts = []
                    self._enroll_stroke_id = 0
                    self.gestures_screen_active = False
                    self.gesture_enroll_active = True
                    return (True, True)
            if action == "gesture_toggle":
                gid = str(payload or "")
                updated = gesture_engine.toggle_gesture_item(self.gesture_store, gid)
                self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                return (True, False)
            if action == "gesture_delete":
                gid = str(payload or "")
                updated = gesture_engine.delete_gesture_item(self.gesture_store, gid)
                self.gesture_store = gesture_engine.save_gesture_store(self.gestures_path, updated)
                self.last_action = i18n.t(self.ui_lang, "gesture_deleted", name=gid)
                return (True, False)
            return (False, False)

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
                self.options_page = 0
                self.last_action = i18n.t(self.ui_lang, "menu_options_title")
                return (True, True)
            if action == "menu_options_prev":
                self.options_page = (self.options_page - 1) % 4
                self.last_action = i18n.t(self.ui_lang, f"menu_options_page_{self.options_page}")
                return (True, False)
            if action == "menu_options_next":
                self.options_page = (self.options_page + 1) % 4
                self.last_action = i18n.t(self.ui_lang, f"menu_options_page_{self.options_page}")
                return (True, False)
            if action == "menu_back_main":
                self.menu_submenu = "main"
                self.last_action = i18n.t(self.ui_lang, "menu_title")
                return (True, True)
            if action == "menu_sleep":
                self._pending_sleep_handoff = True
                self.running = False
                self.last_action = i18n.t(self.ui_lang, "sleep_starting")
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
                        if subcmd == "install":
                            flag = os.path.join(os.path.dirname(os.path.abspath(self.cfg_path)), "autostart")
                            with open(flag, "a", encoding="ascii"):
                                pass
                        st_lbl = i18n.t(self.ui_lang, "badge_on" if subcmd == "install" else "badge_off")
                        self.last_action = i18n.t(self.ui_lang, "menu_upstart_done", state=st_lbl)
                    else:
                        self.last_action = f"Boot service {subcmd}: rc={rc}"
                except Exception as exc:
                    self.logger.warning("Failed to %s upstart service: %s", subcmd, exc)
                    self.last_action = f"Error: {exc}"
                return (True, False)
            if action == "menu_toggle_remote_update":
                if not self.allow_remote_update and not self._has_any_api_token():
                    self.last_action = i18n.t(self.ui_lang, "menu_remote_update_needs_token")
                    return (True, False)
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
            if action == "menu_cycle_charge_start":
                start_order = common.ON_CHARGE_START_MODES
                nxt = start_order[(start_order.index(self.on_charge_start) + 1) % len(start_order)] if self.on_charge_start in start_order else "wake_interactive"
                self.on_charge_start = nxt
                self.cfg["ON_CHARGE_START"] = nxt
                try:
                    common.update_config_values({"ON_CHARGE_START": nxt}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save ON_CHARGE_START: %s", exc)
                self._last_charger_present = common.read_charger_present()
                self.last_action = i18n.t(
                    self.ui_lang, "menu_charge_start_toast", mode=i18n.t(self.ui_lang, f"charge_mode_{nxt}")
                )
                return (True, False)
            if action == "menu_cycle_charge_end":
                end_order = common.ON_CHARGE_END_MODES
                nxt = end_order[(end_order.index(self.on_charge_end) + 1) % len(end_order)] if self.on_charge_end in end_order else "wake_interactive"
                self.on_charge_end = nxt
                self.cfg["ON_CHARGE_END"] = nxt
                try:
                    common.update_config_values({"ON_CHARGE_END": nxt}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save ON_CHARGE_END: %s", exc)
                self._last_charger_present = common.read_charger_present()
                self.last_action = i18n.t(
                    self.ui_lang, "menu_charge_end_toast", mode=i18n.t(self.ui_lang, f"charge_mode_{nxt}")
                )
                return (True, False)
            if action == "menu_open_gestures":
                self.menu_screen_active = False
                self.menu_submenu = "main"
                self.gestures_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "gestures_title")
                return (True, True)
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

        if self.pairing_screen_active:
            if kind != "tap":
                return (False, False)
            hit = self.hit_test(cur_x, cur_y)
            if not hit:
                return (False, False)
            action, _, _payload = hit
            if action == "pairing_new_code":
                self._pairing_session.start(target_ip=self._pairing_target_ip)
                self.last_action = i18n.t(self.ui_lang, "pairing_title")
                return (True, False)
            if action == "pairing_cancel":
                self._pairing_session.cancel("cancelled")
                self.pairing_screen_active = False
                self.clients_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "pairing_cancelled_toast")
                return (True, True)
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
                self.menu_screen_active = True
                self.menu_submenu = "options"
                self.last_action = i18n.t(self.ui_lang, "menu_options_title")
                return (True, True)
            if action == "clients_refresh":
                return (True, False)
            if action == "clients_pair_new":
                self._pairing_target_ip = ""
                self._pairing_session.start(target_ip="")
                self.clients_screen_active = False
                self.pairing_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "pairing_title")
                return (True, True)
            if action == "client_pair":
                target_ip = str(payload or "").strip()
                self._pairing_target_ip = target_ip
                self._pairing_session.start(target_ip=target_ip)
                self.clients_screen_active = False
                self.pairing_screen_active = True
                self.last_action = i18n.t(self.ui_lang, "pairing_title")
                return (True, True)
            if action == "client_revoke":
                host = str(payload or "").strip()
                if not host:
                    return (False, False)
                try:
                    _was_paired, profiles = common.revoke_client_pairing_token(host, self.profiles_path)
                    self.ha_profiles = profiles
                    self._sync_api_tokens()
                    self.last_action = i18n.t(self.ui_lang, "clients_revoked_toast", ip=host)
                    self.logger.info("Revoked pairing for HA instance %s (HA token preserved)", host)
                except Exception as exc:
                    self.logger.warning("Failed to revoke pairing for %s: %s", host, exc)
                    self.last_action = f"Error: {exc}"
                return (True, False)
            if action == "client_toggle_allow":
                try:
                    ip = common.validate_ip_address(str(payload or ""))
                except ValueError:
                    return (False, False)
                if self._is_ip_allowed(ip):
                    if ip not in self.blocked_ips:
                        self.blocked_ips.append(ip)
                    self.last_action = i18n.t(self.ui_lang, "clients_ip_blocked", ip=ip)
                else:
                    self.blocked_ips = [x for x in self.blocked_ips if x != ip]
                    self.last_action = i18n.t(self.ui_lang, "clients_ip_allowed", ip=ip)
                self.cfg["BLOCKED_IPS"] = ",".join(self.blocked_ips)
                try:
                    common.update_config_values({"BLOCKED_IPS": self.cfg["BLOCKED_IPS"]}, self.cfg_path)
                except Exception as exc:
                    self.logger.warning("Failed to save BLOCKED_IPS: %s", exc)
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

        if stroke_pts is not None:
            custom_res = self._handle_custom_stroke(down_x, down_y, cur_x, cur_y, stroke_pts)
            if custom_res is not None:
                return custom_res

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
                self._call_ha_service_safe(domain, service, eid)
                time.sleep(0.20)
                self._refresh_entity_after_action(eid, domain)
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
        self._start_cover_watcher()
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
        self._api_server = device_server.KindleApiServer(
            port=api_port,
            get_status_cb=self.get_api_status,
            dispatch_cmd_cb=self.dispatch_api_command,
            api_token=self.api_token,
            client_tokens=common.get_paired_api_tokens(self.ha_profiles),
            pairing_cb=self.handle_pairing_request,
            blocked_ips=self.blocked_ips,
        )
        self._api_server.start()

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

        self._start_cover_watcher()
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
            stroke_pts: List[gesture_engine.Point] = []
            pending_strokes: List[gesture_engine.Point] = []
            pending_stroke_id = 0
            pending_stroke_ts = 0.0
            pending_down: Tuple[int, int] = (0, 0)
            live_fl_active = False
            live_fl_base = 0
            live_fl_last_ts = 0.0
            last_action_ts = 0.0
            last_refresh_ts = time.time()
            last_keepalive_ts = time.time()

            while self.running:
                now_loop = time.time()
                if (now_loop - last_keepalive_ts) >= 60.0:
                    self._keep_awake()
                    last_keepalive_ts = now_loop

                cur_chg = common.read_charger_present()
                if (
                    self.on_charge_end == "sleep"
                    and self._last_charger_present is True
                    and cur_chg is False
                ):
                    self.logger.info("Charger unplugged under ON_CHARGE_END=sleep -> handing off to Sleep Display")
                    self._last_charger_present = cur_chg
                    self._pending_sleep_handoff = True
                    self.running = False
                    break
                if cur_chg is not None:
                    self._last_charger_present = cur_chg

                timeout = max(1.0, current_refresh_sec() - (now_loop - last_refresh_ts))
                timeout = min(timeout, max(1.0, 60.0 - (now_loop - last_keepalive_ts)))
                if self.on_charge_end == "sleep":
                    timeout = min(timeout, 1.0)
                if self.lock_mode == "full" and self.is_lock_enabled() and self.is_unlocked() and not self.lock_screen_active:
                    timeout = min(timeout, max(1.0, self.unlocked_until - now_loop))
                if self.pairing_screen_active:
                    timeout = min(timeout, 15.0)
                if pending_strokes:
                    timeout = min(timeout, 0.25)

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
                    if cmd_redraw and self.running:
                        self.render_current(flash=cmd_flash)
                        if cmd_reset_timer:
                            last_refresh_ts = time.time()

                if not rlist:
                    if pending_strokes and (time.time() - pending_stroke_ts) >= 0.75:
                        pts_eval = list(pending_strokes)
                        pdx, pdy = pending_down
                        pending_strokes.clear()
                        pending_stroke_id = 0
                        redraw, flash = self.handle_gesture(pdx, pdy, int(pts_eval[-1][0]), int(pts_eval[-1][1]), stroke_pts=pts_eval)
                        if redraw and self.running:
                            self.render_current(flash=flash)
                            last_refresh_ts = time.time()
                    elif self.lock_mode == "full" and self.is_lock_enabled() and not self.is_unlocked() and not self.lock_screen_active:
                        self.lock_screen_active = True
                        self.lock_feedback_msg = ""
                        self.render_current(flash=True)
                    elif self.pairing_screen_active:
                        # Refresh remaining PIN countdown / transition to EXPIRED automatically
                        self.render_current(flash=False)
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
                                elif not released:
                                    if not stroke_pts or math.hypot(cx - stroke_pts[-1][0], cy - stroke_pts[-1][1]) >= 6.0:
                                        if len(stroke_pts) < 256:
                                            stroke_pts.append((float(cx), float(cy), 0))
                                    # Live frontlight circle preview without redrawing E-Ink during drag
                                    if (
                                        not self.menu_screen_active
                                        and not self.clients_screen_active
                                        and not self.gestures_screen_active
                                        and not self.gesture_enroll_active
                                        and len(stroke_pts) >= 8
                                        and any(
                                            s.get("enabled", True) and s.get("kind") == "circle" and s.get("target") == "frontlight"
                                            for s in (self.gesture_store.get("sliders") or [])
                                        )
                                        and (not self.is_lock_enabled() or self.is_unlocked())
                                    ):
                                        now_fl = time.time()
                                        if (now_fl - live_fl_last_ts) >= 0.12:
                                            circ_live = gesture_engine.analyze_circle_gesture(stroke_pts, min_sweep_deg=25.0)
                                            if circ_live is not None:
                                                if not live_fl_active:
                                                    live_fl_active = True
                                                    live_fl_base = get_frontlight()
                                                delta_fl = int(round((circ_live["delta_pct"] / 100.0) * float(self.frontlight_max)))
                                                set_frontlight(live_fl_base + delta_fl, self.frontlight_max)
                                                live_fl_last_ts = now_fl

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
                                    stroke_copy = list(stroke_pts)
                                    stroke_pts.clear()
                                    if not stroke_copy:
                                        stroke_copy = [(float(dx0), float(dy0), 0), (float(cx), float(cy), 0)]
                                    was_live_fl = live_fl_active
                                    live_fl_active = False

                                    if (now - last_action_ts) >= 0.30:
                                        last_action_ts = now
                                        try:
                                            if self.lock_screen_active:
                                                redraw, flash = self._handle_lock_release(cx, cy, seq_copy)
                                                lock_layout = pattern_lock.grid_layout(self.width, self.height) if self.lock_screen_active else None
                                            elif was_live_fl:
                                                cur_fl_v = get_frontlight()
                                                self.last_action = i18n.t(self.ui_lang, "slider_updated", name="Frontlight", val=f"{cur_fl_v}/{self.frontlight_max}")
                                                self._push_gesture_event_to_ha(
                                                    {"kind": "slider", "gesture_id": "frontlight_circle", "name": "Frontlight", "value": cur_fl_v, "delta": cur_fl_v - live_fl_base}
                                                )
                                                redraw, flash = True, False
                                            elif (
                                                not self.menu_screen_active
                                                and not self.clients_screen_active
                                                and not self.gestures_screen_active
                                                and not self.gesture_enroll_active
                                                and self._has_multistroke_template()
                                                and not gesture_engine.is_short_tap(stroke_copy)
                                                and not gesture_engine.is_straight_horizontal_swipe(stroke_copy, swipe_px=float(self.swipe_px))
                                                and self._find_tile_slider_hit(dx0, dy0) is None
                                                and gesture_engine.analyze_circle_gesture(stroke_copy) is None
                                            ):
                                                if not pending_strokes:
                                                    pending_down = (dx0, dy0)
                                                sid_p = pending_stroke_id
                                                for px, py, _ in stroke_copy:
                                                    pending_strokes.append((px, py, sid_p))
                                                pending_stroke_id += 1
                                                pending_stroke_ts = now
                                                redraw, flash = False, False
                                                if gesture_engine.recognize_gesture(pending_strokes, self.gesture_store.get("templates") or []) is not None:
                                                    pts_eval = list(pending_strokes)
                                                    pending_strokes.clear()
                                                    pending_stroke_id = 0
                                                    redraw, flash = self.handle_gesture(pending_down[0], pending_down[1], cx, cy, stroke_pts=pts_eval)
                                            else:
                                                redraw, flash = self.handle_gesture(dx0, dy0, cx, cy, stroke_pts=stroke_copy)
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
