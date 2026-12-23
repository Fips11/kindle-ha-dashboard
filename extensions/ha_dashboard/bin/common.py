#!/usr/bin/env python3
"""Shared configuration, hardware auto-detection, logging, font loading, and atomic helpers."""

from __future__ import annotations

import ipaddress
import glob
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.parse

from PIL import ImageFont
import secret_store

SECRET_CONFIG_KEYS = frozenset({"HA_TOKEN", "API_TOKEN"})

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

    for secret_key in SECRET_CONFIG_KEYS:
        raw_secret = cfg.get(secret_key, "")
        if raw_secret and secret_store.is_encrypted(raw_secret):
            try:
                cfg[secret_key] = secret_store.decrypt_token(raw_secret)
            except secret_store.SecretDecryptError as exc:
                logging.getLogger("ha_dashboard.common").error(
                    "Cannot decrypt %s from '%s': %s (re-push token from Home Assistant)",
                    secret_key,
                    cfg_path,
                    exc,
                )
                cfg[secret_key] = ""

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


_HA_PROFILES_CACHE: Dict[
    str,
    Tuple[Tuple[Any, ...], Dict[str, Dict[str, str]]],
] = {}


def _file_stat_sig(path: str) -> Optional[Tuple[int, int, int]]:
    if not path:
        return None
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
    except OSError:
        return None


def load_ha_profiles(path: str = HA_PROFILES_FILE) -> Dict[str, Dict[str, str]]:
    """Load saved per-host Home Assistant profiles {host: {url, token, dashboard_path}}."""
    if not path:
        return {}
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        _HA_PROFILES_CACHE.pop(abs_path, None)
        return {}

    file_sig = _file_stat_sig(abs_path)
    cache_sig: Optional[Tuple[Any, ...]] = None
    if file_sig is not None:
        cache_sig = (
            file_sig,
            secret_store.USID_PATH,
            _file_stat_sig(secret_store.USID_PATH),
            secret_store.LOCAL_KEY_PATH,
            _file_stat_sig(secret_store.LOCAL_KEY_PATH),
        )
        cached = _HA_PROFILES_CACHE.get(abs_path)
        if cached is not None and cached[0] == cache_sig:
            return {host: dict(entry) for host, entry in cached[1].items()}
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Dict[str, str]] = {}
        for host, entry in data.items():
            if not isinstance(host, str) or not isinstance(entry, dict):
                continue
            norm_host = host.strip().lower()
            if not norm_host:
                continue
            url = str(entry.get("url") or "").strip().rstrip("/")
            raw_tok = str(entry.get("token") or "").strip()
            if raw_tok and secret_store.is_encrypted(raw_tok):
                try:
                    raw_tok = secret_store.decrypt_token(raw_tok)
                except secret_store.SecretDecryptError as exc:
                    logging.getLogger("ha_dashboard.common").error(
                        "Cannot decrypt HA profile token for '%s': %s", host, exc
                    )
                    raw_tok = ""
            raw_api_tok = str(entry.get("api_token") or "").strip()
            if raw_api_tok and secret_store.is_encrypted(raw_api_tok):
                try:
                    raw_api_tok = secret_store.decrypt_token(raw_api_tok)
                except secret_store.SecretDecryptError as exc:
                    logging.getLogger("ha_dashboard.common").error(
                        "Cannot decrypt paired API token for '%s': %s", host, exc
                    )
                    raw_api_tok = ""
            raw_state = str(entry.get("pairing_state") or "").strip().lower()
            if raw_api_tok:
                pairing_state = "paired"
            elif raw_state == "revoked":
                pairing_state = "revoked"
            else:
                pairing_state = "none"
            client_id = str(entry.get("client_id") or "").strip()
            if not url and not raw_tok and not raw_api_tok and pairing_state != "revoked":
                continue
            out[norm_host] = {
                "url": url,
                "token": raw_tok,
                "dashboard_path": str(entry.get("dashboard_path") or "kindle-dashboard").strip(),
                "api_token": raw_api_tok,
                "pairing_state": pairing_state,
                "client_id": client_id,
            }
        if cache_sig is not None:
            _HA_PROFILES_CACHE[abs_path] = (cache_sig, {h: dict(e) for h, e in out.items()})
        return out
    except Exception as exc:
        logging.getLogger("ha_dashboard.common").warning("Failed to read HA profiles '%s': %s", path, exc)
        return {}


def save_ha_profiles(profiles: Dict[str, Dict[str, str]], path: str = HA_PROFILES_FILE) -> None:
    """Atomically write HA profiles JSON with device-encrypted tokens."""
    to_disk: Dict[str, Dict[str, str]] = {}
    for host, entry in profiles.items():
        norm_host = str(host or "").strip().lower()
        if not norm_host or not isinstance(entry, dict):
            continue
        tok = str(entry.get("token") or "").strip()
        api_tok = str(entry.get("api_token") or "").strip()
        raw_state = str(entry.get("pairing_state") or "").strip().lower()
        if api_tok:
            pairing_state = "paired"
        elif raw_state == "revoked":
            pairing_state = "revoked"
        else:
            pairing_state = "none"
        rec: Dict[str, str] = {
            "url": str(entry.get("url") or "").strip(),
            "token": secret_store.encrypt_token(tok) if tok else "",
            "dashboard_path": str(entry.get("dashboard_path") or "kindle-dashboard").strip(),
            "api_token": secret_store.encrypt_token(api_tok) if api_tok else "",
            "pairing_state": pairing_state,
        }
        client_id = str(entry.get("client_id") or "").strip()
        if client_id:
            rec["client_id"] = client_id
        to_disk[norm_host] = rec
    atomic_write_text(path, json.dumps(to_disk, indent=2, ensure_ascii=False) + "\n")
    _HA_PROFILES_CACHE.pop(os.path.abspath(path), None)


def upsert_ha_profile(
    url: str,
    token: str = "",
    dashboard_path: str = "kindle-dashboard",
    path: str = HA_PROFILES_FILE,
) -> Tuple[str, Dict[str, Dict[str, str]]]:
    """Add or update a saved HA profile keyed by its host/IP (preserving pairing fields)."""
    clean_url = validate_ha_url(url)
    host = extract_host_from_url(clean_url)
    if not host:
        raise ValueError(f"Could not extract host from '{url}'")
    clean_dash = validate_dashboard_path(dashboard_path or "kindle-dashboard")
    profiles = load_ha_profiles(path)
    existing = profiles.get(host, {})
    api_tok = str(existing.get("api_token") or "").strip()
    pairing_state = "paired" if api_tok else str(existing.get("pairing_state") or "none")
    profiles[host] = {
        "url": clean_url,
        "token": token.strip() if token else str(existing.get("token") or ""),
        "dashboard_path": clean_dash,
        "api_token": api_tok,
        "pairing_state": pairing_state,
        "client_id": str(existing.get("client_id") or "").strip(),
    }
    save_ha_profiles(profiles, path)
    return host, profiles


def set_client_pairing_token(
    host: str,
    api_token: str,
    client_id: str = "",
    path: str = HA_PROFILES_FILE,
) -> Tuple[str, Dict[str, Dict[str, str]]]:
    """Store a per-instance paired API token (preserving any existing HA URL/token)."""
    norm_host = str(host or "").strip().lower()
    clean_tok = str(api_token or "").strip()
    clean_cid = str(client_id or "").strip()
    if not norm_host:
        raise ValueError("Host is required for pairing token storage")
    if not clean_tok:
        raise ValueError("Paired API token must not be empty")
    profiles = load_ha_profiles(path)
    existing = dict(profiles.get(norm_host) or {})

    # If the same HA instance (client_id) moved to a new IP via DHCP, migrate its HA settings
    if clean_cid:
        for old_host, old_entry in list(profiles.items()):
            if old_host != norm_host and str(old_entry.get("client_id") or "").strip() == clean_cid:
                if not existing.get("url") and old_entry.get("url"):
                    existing["url"] = old_entry["url"]
                if not existing.get("token") and old_entry.get("token"):
                    existing["token"] = old_entry["token"]
                if not existing.get("dashboard_path") and old_entry.get("dashboard_path"):
                    existing["dashboard_path"] = old_entry["dashboard_path"]
                # Clear stale pairing token on old IP so only the active pairing remains valid
                old_entry["api_token"] = ""
                old_entry["pairing_state"] = "none"

    profiles[norm_host] = {
        "url": str(existing.get("url") or "").strip(),
        "token": str(existing.get("token") or "").strip(),
        "dashboard_path": str(existing.get("dashboard_path") or "kindle-dashboard").strip(),
        "api_token": clean_tok,
        "pairing_state": "paired",
        "client_id": clean_cid or str(existing.get("client_id") or "").strip(),
    }
    save_ha_profiles(profiles, path)
    return norm_host, profiles


def revoke_client_pairing_token(
    host: str,
    path: str = HA_PROFILES_FILE,
) -> Tuple[bool, Dict[str, Dict[str, str]]]:
    """Revoke a host's paired API token while preserving its stored HA_TOKEN & URL."""
    norm_host = str(host or "").strip().lower()
    profiles = load_ha_profiles(path)
    existing = profiles.get(norm_host)
    if not existing:
        return False, profiles
    was_paired = bool(str(existing.get("api_token") or "").strip())
    profiles[norm_host] = {
        "url": str(existing.get("url") or "").strip(),
        "token": str(existing.get("token") or "").strip(),
        "dashboard_path": str(existing.get("dashboard_path") or "kindle-dashboard").strip(),
        "api_token": "",
        "pairing_state": "revoked",
        "client_id": str(existing.get("client_id") or "").strip(),
    }
    save_ha_profiles(profiles, path)
    return was_paired, profiles


def get_paired_api_tokens(profiles: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    """Extract {host: api_token} for all currently paired HA instances."""
    out: Dict[str, str] = {}
    for host, entry in (profiles or {}).items():
        if not isinstance(entry, dict):
            continue
        tok = str(entry.get("api_token") or "").strip()
        if tok:
            out[str(host).strip().lower()] = tok
    return out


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
    elif key == "HA_URL":
        val_str = validate_ha_url(val_str)
    elif key == "BLOCKED_IPS":
        val_str = validate_ip_list(val_str)
    elif key == "LOCK_PATTERN_HASH":
        if not LOCK_HASH_RE.fullmatch(val_str):
            raise ValueError("Invalid format for LOCK_PATTERN_HASH")
    if key in int_keys and val_str.isdigit():
        return f"{key}={val_str}"
    escaped = val_str.replace("'", "'\"'\"'")
    return f"{key}='{escaped}'"


def generate_api_token() -> str:
    """Generate a cryptographically secure random Bearer token for the local Kindle API."""
    return secrets.token_urlsafe(32)


def ensure_api_token(cfg: Dict[str, str], cfg_path: str = CFG_FILE) -> str:
    """Return existing API_TOKEN or generate and persist a fresh random token on first start."""
    existing = str(cfg.get("API_TOKEN") or "").strip()
    if existing:
        return existing
    token = generate_api_token()
    update_config_values({"API_TOKEN": token}, cfg_path)
    cfg["API_TOKEN"] = token
    return token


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
    prepared_updates: Dict[str, str] = {}
    for k, v in updates.items():
        val_str = str(v)
        if k in SECRET_CONFIG_KEYS and val_str.strip():
            val_str = secret_store.encrypt_token(val_str)
        prepared_updates[k] = val_str

    formatted = {
        k: _format_shell_assignment(k, v, int_keys) for k, v in prepared_updates.items()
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


def migrate_plaintext_secrets(
    cfg_path: str = CFG_FILE,
    profiles_path: str = HA_PROFILES_FILE,
) -> bool:
    """Re-save plaintext tokens in config.sh / ha_profiles.json as enc:v1 on the Kindle."""
    if not secret_store.read_full_usid():
        return False

    migrated = False
    if cfg_path and os.path.isfile(cfg_path):
        raw_cfg: Dict[str, str] = {}
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if k in SECRET_CONFIG_KEYS:
                        raw_cfg[k] = v.strip().strip('"').strip("'")
        except OSError:
            raw_cfg = {}

        plain_updates = {
            k: v for k, v in raw_cfg.items() if v and not secret_store.is_encrypted(v)
        }
        if plain_updates:
            update_config_values(plain_updates, cfg_path)
            migrated = True

    if profiles_path and os.path.isfile(profiles_path):
        try:
            with open(profiles_path, "r", encoding="utf-8", errors="replace") as fh:
                raw_profiles = json.load(fh)
        except Exception:
            raw_profiles = None
        if isinstance(raw_profiles, dict):
            has_plain = any(
                isinstance(e, dict)
                and (
                    (str(e.get("token") or "").strip() and not secret_store.is_encrypted(str(e.get("token") or "").strip()))
                    or (str(e.get("api_token") or "").strip() and not secret_store.is_encrypted(str(e.get("api_token") or "").strip()))
                )
                for e in raw_profiles.values()
            )
            if has_plain:
                save_ha_profiles(load_ha_profiles(profiles_path), profiles_path)
                migrated = True

    return migrated


def find_fbink(override: str = "") -> str:
    """Locate an FBInk binary, preferring one compiled with Image (-g) support."""
    candidates = []
    if override:
        candidates.append(override)
    candidates.extend(
        [
            "/var/run/eink-sdk/usr/bin/fbink",
            "/mnt/us/.eink-sdk/usr/bin/fbink",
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
        if not cand or cand in seen or not os.path.isfile(cand):
            continue
        is_exec = os.access(cand, os.X_OK)
        if not is_exec:
            # Kindle FUSE/vfat userstore can report access(X_OK)=False even when
            # mode has execute bits (0o100777) and the binary executes normally.
            try:
                is_exec = bool(os.stat(cand).st_mode & 0o111)
            except OSError:
                is_exec = False
        if is_exec:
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

    if not existing:
        diag = []
        for cand in candidates:
            if not cand:
                continue
            try:
                st_mode = oct(os.stat(cand).st_mode) if os.path.exists(cand) else "missing"
            except OSError as exc:
                st_mode = f"err:{exc.errno}"
            diag.append(
                f"{cand}(exists={os.path.exists(cand)},file={os.path.isfile(cand)},"
                f"link={os.path.islink(cand)},x={os.access(cand, os.X_OK)},mode={st_mode})"
            )
        logging.getLogger("ha_dashboard.common").warning(
            "No executable fbink found (uid=%s, py=%s, PATH=%s); checked: %s",
            os.getuid() if hasattr(os, "getuid") else "?",
            sys.executable,
            os.environ.get("PATH", ""),
            "; ".join(diag),
        )
        return "/mnt/us/usbnet/bin/fbink"

    return existing[0]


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


def read_battery_info(sysfs_glob: str = "/sys/class/power_supply/*") -> Dict[str, Optional[Any]]:
    """Read battery values via sysfs first, with gasgauge-info fallback for missing fields."""
    pct: Optional[int] = None
    mv: Optional[int] = None
    ma: Optional[int] = None
    mah: Optional[int] = None
    temp_f: Optional[int] = None
    cycles: Optional[int] = None

    if sysfs_glob:
        for base in sorted(glob.glob(sysfs_glob)):
            cap_p = os.path.join(base, "capacity")
            if not os.path.exists(cap_p):
                continue
            try:
                with open(cap_p, "r", encoding="ascii", errors="ignore") as fh:
                    pct = _parse_first_int(fh.read())
                v_p = os.path.join(base, "voltage_now")
                uses_micro = False
                if os.path.exists(v_p):
                    with open(v_p, "r", encoding="ascii", errors="ignore") as fh:
                        v_raw = _parse_first_int(fh.read())
                    if v_raw is not None:
                        uses_micro = v_raw > 10000
                        mv = v_raw // 1000 if uses_micro else v_raw
                c_p = os.path.join(base, "current_now")
                if os.path.exists(c_p):
                    with open(c_p, "r", encoding="ascii", errors="ignore") as fh:
                        c_raw = _parse_first_int(fh.read())
                    if c_raw is not None:
                        ma = c_raw // 1000 if (uses_micro or abs(c_raw) > 10000) else c_raw
                charge_p = os.path.join(base, "charge_now")
                if os.path.exists(charge_p):
                    with open(charge_p, "r", encoding="ascii", errors="ignore") as fh:
                        chg_raw = _parse_first_int(fh.read())
                    if chg_raw is not None:
                        mah = chg_raw // 1000 if (uses_micro or chg_raw > 20000) else chg_raw
                temp_p = os.path.join(base, "temp")
                if os.path.exists(temp_p):
                    with open(temp_p, "r", encoding="ascii", errors="ignore") as fh:
                        temp_f = _parse_first_int(fh.read())
                cycle_p = os.path.join(base, "cycle_count")
                if os.path.exists(cycle_p):
                    with open(cycle_p, "r", encoding="ascii", errors="ignore") as fh:
                        cycles = _parse_first_int(fh.read())
                break
            except Exception:
                continue

    if pct is None:
        pct = _parse_first_int(run_cmd(["gasgauge-info", "-c"]))
    if mv is None:
        mv = _parse_first_int(run_cmd(["gasgauge-info", "-v"]))
    if ma is None:
        ma = _parse_first_int(run_cmd(["gasgauge-info", "-l"]))
    if mah is None:
        mah = _parse_first_int(run_cmd(["gasgauge-info", "-m"]))
    if temp_f is None:
        temp_f = _parse_first_int(run_cmd(["gasgauge-info", "-k"]))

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
        statvfs_fn = getattr(os, "statvfs", None)
        if statvfs_fn is not None and os.path.exists("/mnt/us"):
            st = statvfs_fn("/mnt/us")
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
