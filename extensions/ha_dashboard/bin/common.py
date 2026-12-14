#!/usr/bin/env python3
"""Shared configuration, hardware auto-detection, logging, font loading, and atomic helpers."""

from __future__ import annotations

import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.parse

from PIL import ImageFont

EXT_DIR = "/mnt/us/extensions/ha_dashboard"
CFG_FILE = os.path.join(EXT_DIR, "config.sh")
HA_PROFILES_FILE = os.path.join(EXT_DIR, "ha_profiles.json")
DEFAULT_LOG_FILE = "/tmp/ha_dashboard.log"
DEFAULT_LOG_MAX_BYTES = 262144
DEFAULT_HA_URL = "http://homeassistant.local:8123"
FONT_BOLD = "/mnt/us/koreader/fonts/noto/NotoSans-Bold.ttf"
FONT_REG = "/mnt/us/koreader/fonts/noto/NotoSans-Regular.ttf"
DASHBOARD_PATH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LOCK_MODES = ("off", "control", "full")
LOCK_HASH_RE = re.compile(r"^(|sha256\$[0-9a-f]{16}\$[0-9a-f]{64})$")
SUPPORTED_LANGS = ("en", "de")
IP_FILTER_MODES = ("blacklist", "allowlist")
AUTOSTART_MODES = ("interactive", "sleep")
ON_CHARGE_START_MODES = ("wake_interactive", "sync_only", "ignore")
ON_CHARGE_END_MODES = ("wake_interactive", "sync_only", "sleep", "ignore")

DEFAULT_CONFIG: Dict[str, str] = {
    "UI_LANG": "en",
    "SHOW_CONTROLS": "1",
    "HA_URL": DEFAULT_HA_URL,
    "HA_PROBE_URL": f"{DEFAULT_HA_URL}/",
    "HA_TOKEN": "",
    "HA_DASHBOARD_PATH": "kindle-dashboard",
    "SLEEP_DASHBOARD_PATH": "",
    "DASHBOARD_URL": "",
    "REFRESH_INTERVAL_SEC": "300",
    "SLEEP_MODE": "rtcwake",
    "SLEEP_INTERVAL_SEC": "300",
    "SLEEP_GRACE_SEC": "20",
    "SLEEP_FRONTLIGHT_LEVEL": "0",
    "SLEEP_RTC_DEVICE": "/dev/rtc1",
    "ON_CHARGE_START": "wake_interactive",
    "ON_CHARGE_END": "wake_interactive",
    "AUTOSTART_MODE": "interactive",
    "API_PORT": "8099",
    "API_TOKEN": "",
    "MDNS_ENABLED": "1",
    "ALLOW_REMOTE_UPDATE": "0",
    "IP_FILTER_MODE": "blacklist",
    "ALLOWED_IPS": "",
    "BLOCKED_IPS": "",
    "LOCK_MODE": "off",
    "LOCK_TIMEOUT_SEC": "60",
    "LOCK_PATTERN_HASH": "",
    "FBINK_BIN": "",
    "TOUCH_DEVICE": "",
    "SCREEN_WIDTH": "",
    "SCREEN_HEIGHT": "",
    "FRONTLIGHT_MAX": "24",
    "LOG_FILE": DEFAULT_LOG_FILE,
    "LOG_MAX_BYTES": str(DEFAULT_LOG_MAX_BYTES),
}


def setup_logging(
    name: str,
    log_file: Optional[str] = None,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
) -> logging.Logger:
    """Configure a rotating file logger with safe stderr fallback."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    handler: logging.Handler
    target_path = log_file or DEFAULT_LOG_FILE
    try:
        parent = os.path.dirname(target_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        handler = RotatingFileHandler(
            target_path,
            maxBytes=max(4096, int(max_bytes)),
            backupCount=1,
            encoding="utf-8",
        )
    except Exception:
        handler = logging.StreamHandler(sys.stderr)

    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


def parse_config(
    cfg_path: str = CFG_FILE,
    defaults: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Parse key=value settings from config.sh without executing shell code."""
    cfg: Dict[str, str] = dict(DEFAULT_CONFIG if defaults is None else defaults)
    if not cfg_path or not os.path.exists(cfg_path):
        return cfg

    try:
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key in cfg:
                    cfg[key] = val
    except Exception as exc:
        logging.getLogger("ha_dashboard.common").warning(
            "Failed to read configuration '%s': %s", cfg_path, exc
        )

    if not cfg.get("HA_URL") and cfg.get("HA_PROBE_URL"):
        cfg["HA_URL"] = cfg["HA_PROBE_URL"].rstrip("/")
    return cfg


def run_cmd(cmd: Sequence[str], timeout: float = 3.0) -> str:
    """Run a command safely and return stripped UTF-8 stdout, or '' on error."""
    try:
        out = subprocess.check_output(list(cmd), stderr=subprocess.DEVNULL, timeout=timeout)
        return out.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def load_font(path: str, size: int) -> Any:
    """Load a TrueType font with fallback to Pillow's built-in bitmap font."""
    try:
        if path and os.path.exists(path):
            return ImageFont.truetype(path, size)
    except Exception:
        pass
    return ImageFont.load_default()


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write binary data atomically via a temporary file in the target directory."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def atomic_write_text(path: str, text: str) -> None:
    """Write UTF-8 text atomically via atomic_write_bytes."""
    atomic_write_bytes(path, text.encode("utf-8"))


def validate_dashboard_path(path: str) -> str:
    """Validate HA Lovelace dashboard url_path against safe identifier characters."""
    clean = str(path or "").strip()
    if not DASHBOARD_PATH_RE.fullmatch(clean):
        raise ValueError(
            "Invalid dashboard path (allowed: 1-64 characters A-Z, a-z, 0-9, _, -)"
        )
    return clean


def validate_lock_mode(mode: str) -> str:
    """Validate pattern lock mode (off | control | full)."""
    clean = str(mode or "").strip().lower()
    if clean not in LOCK_MODES:
        raise ValueError(f"Invalid lock mode '{mode}' (allowed: off, control, full)")
    return clean


def validate_ui_lang(lang: str) -> str:
    """Validate UI display language (en | de)."""
    clean = str(lang or "").strip().lower()
    if clean not in SUPPORTED_LANGS:
        raise ValueError(f"Invalid UI language '{lang}' (allowed: en, de)")
    return clean


def validate_ip_filter_mode(mode: str) -> str:
    """Validate client IP filter mode (blacklist | allowlist)."""
    clean = str(mode or "").strip().lower()
    if clean not in IP_FILTER_MODES:
        raise ValueError(f"Invalid IP filter mode '{mode}' (allowed: blacklist, allowlist)")
    return clean


def validate_on_charge_start(mode: str) -> str:
    """Validate behavior when charger is plugged in (wake_interactive | sync_only | ignore)."""
    clean = str(mode or "").strip().lower()
    if clean not in ON_CHARGE_START_MODES:
        raise ValueError(
            f"Invalid on_charge_start '{mode}' (allowed: wake_interactive, sync_only, ignore)"
        )
    return clean


def validate_on_charge_end(mode: str) -> str:
    """Validate behavior when charger is unplugged (wake_interactive | sync_only | sleep | ignore)."""
    clean = str(mode or "").strip().lower()
    if clean not in ON_CHARGE_END_MODES:
        raise ValueError(
            f"Invalid on_charge_end '{mode}' (allowed: wake_interactive, sync_only, sleep, ignore)"
        )
    return clean


def validate_ip_address(ip: str) -> str:
    """Validate and normalize a single IPv4/IPv6 address."""
    clean = str(ip or "").strip()
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError as exc:
        raise ValueError(f"Invalid IP address '{ip}'") from exc


def parse_ip_list(raw: str) -> List[str]:
    """Parse comma/whitespace-separated IPs, returning unique validated IP strings."""
    out: List[str] = []
    seen = set()
    for part in re.split(r"[\s,;]+", str(raw or "").strip()):
        if not part:
            continue
        try:
            norm = str(ipaddress.ip_address(part))
        except ValueError:
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def validate_ip_list(raw: str) -> str:
    """Validate comma-separated list of IP addresses into canonical CSV."""
    clean = str(raw or "").strip()
    if not clean:
        return ""
    out: List[str] = []
    seen = set()
    for part in re.split(r"[\s,;]+", clean):
        if not part:
            continue
        norm = validate_ip_address(part)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return ",".join(out)


def validate_ha_url(url: str) -> str:
    """Validate an http(s) Home Assistant base URL."""
    clean = str(url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid HA URL '{url}'")
    return clean


def extract_host_from_url(url: str) -> str:
    """Extract lowercase hostname/IP from a URL, or '' if invalid."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        return str(parsed.hostname or "").strip().lower()
    except Exception:
        return ""


def load_ha_profiles(path: str = HA_PROFILES_FILE) -> Dict[str, Dict[str, str]]:
    """Load saved per-host Home Assistant profiles {host: {url, token, dashboard_path}}."""
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Dict[str, str]] = {}
        for host, entry in data.items():
            if not isinstance(host, str) or not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "").strip().rstrip("/")
            if not url:
                continue
            out[host.strip().lower()] = {
                "url": url,
                "token": str(entry.get("token") or "").strip(),
                "dashboard_path": str(entry.get("dashboard_path") or "kindle-dashboard").strip(),
            }
        return out
    except Exception as exc:
        logging.getLogger("ha_dashboard.common").warning("Failed to read HA profiles '%s': %s", path, exc)
        return {}


def save_ha_profiles(profiles: Dict[str, Dict[str, str]], path: str = HA_PROFILES_FILE) -> None:
    """Atomically write HA profiles JSON."""
    atomic_write_text(path, json.dumps(profiles, indent=2, ensure_ascii=False) + "\n")


def upsert_ha_profile(
    url: str,
    token: str = "",
    dashboard_path: str = "kindle-dashboard",
    path: str = HA_PROFILES_FILE,
) -> Tuple[str, Dict[str, Dict[str, str]]]:
    """Add or update a saved HA profile keyed by its host/IP."""
    clean_url = validate_ha_url(url)
    host = extract_host_from_url(clean_url)
    if not host:
        raise ValueError(f"Could not extract host from '{url}'")
    clean_dash = validate_dashboard_path(dashboard_path or "kindle-dashboard")
    profiles = load_ha_profiles(path)
    existing = profiles.get(host, {})
    profiles[host] = {
        "url": clean_url,
        "token": token.strip() if token else str(existing.get("token") or ""),
        "dashboard_path": clean_dash,
    }
    save_ha_profiles(profiles, path)
    return host, profiles


def _format_shell_assignment(key: str, val: str, int_keys: set[str]) -> str:
    """Format a safe POSIX /bin/sh assignment using single quotes for non-integers."""
    val_str = str(val)
    if any(ch in val_str for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"Invalid control character in config value for {key}")
    if key == "HA_DASHBOARD_PATH":
        val_str = validate_dashboard_path(val_str)
    elif key == "SLEEP_DASHBOARD_PATH":
        val_str = validate_dashboard_path(val_str) if val_str.strip() else ""
    elif key == "AUTOSTART_MODE":
        clean_am = val_str.strip().lower()
        if clean_am not in AUTOSTART_MODES:
            raise ValueError(f"Invalid autostart mode '{val_str}' (allowed: {', '.join(AUTOSTART_MODES)})")
        val_str = clean_am
    elif key == "LOCK_MODE":
        val_str = validate_lock_mode(val_str)
    elif key == "UI_LANG":
        val_str = validate_ui_lang(val_str)
    elif key == "IP_FILTER_MODE":
        val_str = validate_ip_filter_mode(val_str)
    elif key in ("ALLOWED_IPS", "BLOCKED_IPS"):
        val_str = validate_ip_list(val_str)
    elif key == "HA_URL":
        val_str = validate_ha_url(val_str)
    elif key == "LOCK_PATTERN_HASH":
        if not LOCK_HASH_RE.fullmatch(val_str):
            raise ValueError("Invalid format for LOCK_PATTERN_HASH")
    if key in int_keys and val_str.isdigit():
        return f"{key}={val_str}"
    escaped = val_str.replace("'", "'\"'\"'")
    return f"{key}='{escaped}'"


def update_config_values(updates: Dict[str, str], cfg_path: str = CFG_FILE) -> None:
    """Update or append safe POSIX shell entries in config.sh atomically."""
    int_keys = {
        "REFRESH_INTERVAL_SEC",
        "SLEEP_INTERVAL_SEC",
        "SLEEP_GRACE_SEC",
        "API_PORT",
        "MDNS_ENABLED",
        "ALLOW_REMOTE_UPDATE",
        "LOCK_TIMEOUT_SEC",
        "LOG_MAX_BYTES",
        "FRONTLIGHT_MAX",
        "SHOW_CONTROLS",
    }
    formatted = {
        k: _format_shell_assignment(k, str(v), int_keys) for k, v in updates.items()
    }

    existing_lines = []
    if cfg_path and os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
            existing_lines = fh.read().splitlines()

    remaining = dict(formatted)
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        replaced = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(remaining.pop(key))
                replaced = True
        if not replaced:
            new_lines.append(line)

    for _key, assignment in remaining.items():
        new_lines.append(assignment)

    atomic_write_text(cfg_path, "\n".join(new_lines) + "\n")


def find_fbink(override: str = "") -> str:
    """Locate an FBInk binary, preferring one compiled with Image (-g) support."""
    candidates = []
    if override:
        candidates.append(override)
    candidates.extend(
        [
            "/mnt/us/usbnet/bin/fbink",
            "/usr/bin/fbink",
            "/mnt/us/bin/fbink",
            "/mnt/us/libkh/bin/fbink",
        ]
    )
    which_bin = shutil.which("fbink")
    if which_bin:
        candidates.append(which_bin)

    seen = set()
    existing = []
    for cand in candidates:
        if cand and cand not in seen and os.path.isfile(cand) and os.access(cand, os.X_OK):
            seen.add(cand)
            existing.append(cand)

    for cand in existing:
        try:
            proc = subprocess.run(
                [cand, "-v"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=2.0,
                check=False,
            )
            if "Image=No" not in (proc.stdout or ""):
                return cand
        except Exception:
            continue

    return existing[0] if existing else "/mnt/us/usbnet/bin/fbink"


def find_font_pair() -> Tuple[str, str]:
    """Locate suitable Bold and Regular TrueType fonts across Kindle models."""
    search_dirs = [
        os.path.join(EXT_DIR, "fonts"),
        "/mnt/us/koreader/fonts/noto",
        "/usr/java/lib/fonts",
        "/mnt/us/fonts",
    ]
    bold_names = (
        "NotoSans-Bold.ttf",
        "Amazon-Ember-Bold.ttf",
        "Bookerly-Bold.ttf",
        "AmazonEmberBold-Bold.ttf",
        "Baskerville-Bold.ttf",
    )
    reg_names = (
        "NotoSans-Regular.ttf",
        "Amazon-Ember-Regular.ttf",
        "Bookerly-Regular.ttf",
        "AmazonEmberBold-Regular.ttf",
        "Baskerville-Regular.ttf",
    )

    bold_path = FONT_BOLD
    reg_path = FONT_REG

    found_bold = False
    found_reg = False
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        if not found_bold:
            for name in bold_names:
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    bold_path = p
                    found_bold = True
                    break
        if not found_reg:
            for name in reg_names:
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    reg_path = p
                    found_reg = True
                    break
        if found_bold and found_reg:
            break

    return bold_path, reg_path


def parse_fbink_eval(output: str) -> Dict[str, str]:
    """Parse key=value pairs from `fbink -e` shell output."""
    parsed: Dict[str, str] = {}
    for m in re.finditer(r"([A-Za-z0-9_]+)=('([^']*)'|([^;\s]+))", output or ""):
        key = m.group(1)
        val = m.group(3) if m.group(3) is not None else (m.group(4) or "")
        parsed[key] = val
    return parsed


def detect_display_info(
    fbink_bin: Optional[str] = None,
    cfg: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Detect active Kindle display geometry and device metadata via fbink -e / sysfs."""
    info: Dict[str, Any] = {
        "width": 758,
        "height": 1024,
        "dpi": 212,
        "device_name": "Kindle",
        "device_codename": "",
        "device_platform": "",
    }
    fb_bin = fbink_bin or find_fbink((cfg or {}).get("FBINK_BIN", ""))
    if fb_bin and os.path.isfile(fb_bin):
        eval_out = run_cmd([fb_bin, "-e"], timeout=3.0)
        ev = parse_fbink_eval(eval_out)
        for w_key in ("viewWidth", "screenWidth"):
            if ev.get(w_key, "").isdigit() and int(ev[w_key]) >= 200:
                info["width"] = int(ev[w_key])
                break
        for h_key in ("viewHeight", "screenHeight"):
            if ev.get(h_key, "").isdigit() and int(ev[h_key]) >= 200:
                info["height"] = int(ev[h_key])
                break
        if ev.get("DPI", "").isdigit() and int(ev["DPI"]) > 0:
            info["dpi"] = int(ev["DPI"])
        if ev.get("deviceName"):
            info["device_name"] = ev["deviceName"]
        if ev.get("deviceCodename"):
            info["device_codename"] = ev["deviceCodename"]
        if ev.get("devicePlatform"):
            info["device_platform"] = ev["devicePlatform"]
    else:
        fb_vs = "/sys/class/graphics/fb0/virtual_size"
        if os.path.exists(fb_vs):
            try:
                with open(fb_vs, "r", encoding="ascii", errors="ignore") as fh:
                    parts = fh.read().strip().split(",")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    vw, vh = int(parts[0]), int(parts[1])
                    if vw >= 200 and 200 <= vh <= 4096:
                        info["width"] = vw
            except Exception:
                pass

    if cfg:
        if str(cfg.get("SCREEN_WIDTH", "")).isdigit():
            info["width"] = int(cfg["SCREEN_WIDTH"])
        if str(cfg.get("SCREEN_HEIGHT", "")).isdigit():
            info["height"] = int(cfg["SCREEN_HEIGHT"])
    return info


def detect_touch_device(
    override: str = "",
) -> Tuple[str, Optional[Tuple[int, int, int, int]]]:
    """Find multitouch/touch /dev/input/event* path and axis bounds via libevdev."""
    try:
        import glob
        import libevdev  # type: ignore[import-not-found]
    except ImportError:
        return (override or "/dev/input/event1", None)

    candidates = [override] if override else sorted(glob.glob("/dev/input/event*"))
    fallback_path: Optional[str] = None
    fallback_bounds: Optional[Tuple[int, int, int, int]] = None

    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as fh:
                dev = libevdev.Device(fh)
                if dev.has(libevdev.EV_ABS.ABS_MT_POSITION_X) and dev.has(libevdev.EV_ABS.ABS_MT_POSITION_Y):
                    ax = dev.absinfo[libevdev.EV_ABS.ABS_MT_POSITION_X]
                    ay = dev.absinfo[libevdev.EV_ABS.ABS_MT_POSITION_Y]
                    return (path, (int(ax.minimum), int(ax.maximum), int(ay.minimum), int(ay.maximum)))
                if fallback_path is None and dev.has(libevdev.EV_ABS.ABS_X) and dev.has(libevdev.EV_ABS.ABS_Y):
                    ax = dev.absinfo[libevdev.EV_ABS.ABS_X]
                    ay = dev.absinfo[libevdev.EV_ABS.ABS_Y]
                    fallback_path = path
                    fallback_bounds = (int(ax.minimum), int(ax.maximum), int(ay.minimum), int(ay.maximum))
        except Exception:
            continue

    if fallback_path is not None:
        return (fallback_path, fallback_bounds)
    return (override or "/dev/input/event1", None)


def scale_touch_point(
    raw_x: int,
    raw_y: int,
    bounds: Optional[Tuple[int, int, int, int]],
    width: int,
    height: int,
) -> Tuple[int, int]:
    """Scale raw evdev touch coordinates into display [0..width-1] x [0..height-1]."""
    if bounds is None:
        return (
            max(0, min(width - 1, int(raw_x))),
            max(0, min(height - 1, int(raw_y))),
        )
    min_x, max_x, min_y, max_y = bounds
    span_x = max_x - min_x
    span_y = max_y - min_y
    if span_x <= 0 or span_y <= 0:
        return (
            max(0, min(width - 1, int(raw_x))),
            max(0, min(height - 1, int(raw_y))),
        )
    if (min_x, max_x, min_y, max_y) == (0, width - 1, 0, height - 1):
        return (
            max(0, min(width - 1, int(raw_x))),
            max(0, min(height - 1, int(raw_y))),
        )
    sx = int(round((float(raw_x - min_x) / float(span_x)) * float(width - 1)))
    sy = int(round((float(raw_y - min_y) / float(span_y)) * float(height - 1)))
    return (max(0, min(width - 1, sx)), max(0, min(height - 1, sy)))


def _parse_first_int(text: str) -> Optional[int]:
    m = re.search(r"-?\d+", text or "")
    return int(m.group(0)) if m else None


def read_charger_present() -> Optional[bool]:
    """Return True if USB/AC charger is present, False if unplugged, or None if unavailable."""
    for path in (
        "/sys/class/power_supply/max77696-charger/present",
        "/sys/class/power_supply/mc13892_charger/present",
    ):
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="ascii", errors="ignore") as fh:
                    val = fh.read().strip()
                if val in ("0", "1"):
                    return val == "1"
        except Exception:
            pass
    try:
        ps_root = "/sys/class/power_supply"
        if os.path.isdir(ps_root):
            for entry in sorted(os.listdir(ps_root)):
                if "battery" in entry.lower():
                    continue
                for fname in ("present", "online"):
                    fpath = os.path.join(ps_root, entry, fname)
                    if os.path.exists(fpath):
                        with open(fpath, "r", encoding="ascii", errors="ignore") as fh:
                            val = fh.read().strip()
                        if val in ("0", "1"):
                            return val == "1"
    except Exception:
        pass
    return None


def read_battery_info() -> Dict[str, Optional[Any]]:
    """Read battery percentage, mV, mA, mAh, temp (°C), and cycle count (PW2)."""
    pct = _parse_first_int(run_cmd(["gasgauge-info", "-c"]))
    mv = _parse_first_int(run_cmd(["gasgauge-info", "-v"]))
    ma = _parse_first_int(run_cmd(["gasgauge-info", "-l"]))
    mah = _parse_first_int(run_cmd(["gasgauge-info", "-m"]))
    temp_f = _parse_first_int(run_cmd(["gasgauge-info", "-k"]))
    cycles: Optional[int] = None

    import glob

    for base in sorted(glob.glob("/sys/class/power_supply/*")):
        cap_p = os.path.join(base, "capacity")
        if os.path.exists(cap_p):
            try:
                if pct is None:
                    with open(cap_p, "r", encoding="ascii", errors="ignore") as fh:
                        pct = _parse_first_int(fh.read())
                v_p = os.path.join(base, "voltage_now")
                c_p = os.path.join(base, "current_now")
                if mv is None and os.path.exists(v_p):
                    with open(v_p, "r", encoding="ascii", errors="ignore") as fh:
                        v_raw = _parse_first_int(fh.read())
                    if v_raw is not None:
                        mv = v_raw // 1000 if v_raw > 10000 else v_raw
                if ma is None and os.path.exists(c_p):
                    with open(c_p, "r", encoding="ascii", errors="ignore") as fh:
                        c_raw = _parse_first_int(fh.read())
                    if c_raw is not None:
                        ma = c_raw // 1000 if abs(c_raw) > 10000 else c_raw
                if mah is None and os.path.exists(os.path.join(base, "charge_now")):
                    with open(os.path.join(base, "charge_now"), "r", encoding="ascii", errors="ignore") as fh:
                        mah = _parse_first_int(fh.read())
                if temp_f is None and os.path.exists(os.path.join(base, "temp")):
                    with open(os.path.join(base, "temp"), "r", encoding="ascii", errors="ignore") as fh:
                        temp_f = _parse_first_int(fh.read())
                if cycles is None and os.path.exists(os.path.join(base, "cycle_count")):
                    with open(os.path.join(base, "cycle_count"), "r", encoding="ascii", errors="ignore") as fh:
                        cycles = _parse_first_int(fh.read())
                break
            except Exception:
                continue

    temp_c: Optional[float] = None
    if temp_f is not None:
        # PW2 max77696-battery/temp & gasgauge-info -k report integer °F; >150 would indicate 0.1 °C
        temp_c = round(temp_f / 10.0, 1) if temp_f > 150 else round((temp_f - 32.0) * 5.0 / 9.0, 1)

    return {"pct": pct, "mv": mv, "ma": ma, "mah": mah, "temp_c": temp_c, "cycles": cycles}


def read_cover_open() -> Optional[bool]:
    """Read PW2 magnetic cover hall sensor (True=open, False=closed, None=unavailable)."""
    for hall_p in (
        "/sys/devices/system/wario_hall/wario_hall0/hall_detect",
        "/sys/devices/platform/wario_hall/hall_detect",
    ):
        try:
            if os.path.exists(hall_p):
                with open(hall_p, "r", encoding="ascii", errors="ignore") as fh:
                    hv = fh.read().strip()
                if hv in ("0", "1"):
                    return hv == "0"
        except Exception:
            pass
    return None


def read_pw2_system_sensors() -> Dict[str, Optional[Any]]:
    """Read PW2 cover hall sensor, /mnt/us free MB, RAM usage %, and uptime seconds."""
    cover_open = read_cover_open()

    storage_free_mb: Optional[int] = None
    try:
        if os.path.exists("/mnt/us"):
            st = os.statvfs("/mnt/us")
            storage_free_mb = int((st.f_bavail * st.f_frsize) // (1024 * 1024))
    except Exception:
        pass

    memory_used_pct: Optional[float] = None
    try:
        if os.path.exists("/proc/meminfo"):
            mem: Dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="ascii", errors="ignore") as fh:
                for line in fh:
                    if ":" in line:
                        k, rest = line.split(":", 1)
                        val = _parse_first_int(rest)
                        if val is not None:
                            mem[k.strip()] = val
            total = mem.get("MemTotal")
            if total and total > 0:
                avail = mem.get("MemAvailable")
                if avail is None:
                    avail = mem.get("MemFree", 0) + mem.get("Buffers", 0) + mem.get("Cached", 0)
                memory_used_pct = round(max(0.0, min(100.0, (total - avail) * 100.0 / total)), 1)
    except Exception:
        pass

    uptime_sec: Optional[int] = None
    try:
        if os.path.exists("/proc/uptime"):
            with open("/proc/uptime", "r", encoding="ascii", errors="ignore") as fh:
                first = (fh.read().strip().split() or [""])[0]
            if first:
                uptime_sec = int(float(first))
    except Exception:
        pass

    return {
        "cover_open": cover_open,
        "storage_free_mb": storage_free_mb,
        "memory_used_pct": memory_used_pct,
        "uptime_sec": uptime_sec,
    }


def detect_wlan_iface() -> str:
    """Detect active Wi-Fi interface from routing table or sysfs, defaulting to wlan0."""
    rt = run_cmd(["/sbin/route", "-n"]) or run_cmd(["route", "-n"])
    for line in rt.splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[0] == "0.0.0.0":
            return parts[7]
    for cand in ("wlan0", "mlan0", "eth0"):
        if os.path.exists(f"/sys/class/net/{cand}"):
            return cand
    return "wlan0"
