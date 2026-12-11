#!/usr/bin/env python3
"""Shared configuration, logging, font loading, and atomic file helpers."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
from typing import Any, Dict, Optional, Sequence

from PIL import ImageFont

EXT_DIR = "/mnt/us/extensions/ha_dashboard"
CFG_FILE = os.path.join(EXT_DIR, "config.sh")
DEFAULT_LOG_FILE = "/tmp/ha_dashboard.log"
DEFAULT_LOG_MAX_BYTES = 262144
DEFAULT_HA_URL = "http://192.168.178.204"
FONT_BOLD = "/mnt/us/koreader/fonts/noto/NotoSans-Bold.ttf"
FONT_REG = "/mnt/us/koreader/fonts/noto/NotoSans-Regular.ttf"

DEFAULT_CONFIG: Dict[str, str] = {
    "HA_URL": DEFAULT_HA_URL,
    "HA_PROBE_URL": f"{DEFAULT_HA_URL}/",
    "HA_TOKEN": "",
    "HA_DASHBOARD_PATH": "kindle-dashboard",
    "DASHBOARD_URL": "",
    "REFRESH_INTERVAL_SEC": "300",
    "SLEEP_MODE": "active",
    "API_PORT": "8099",
    "API_TOKEN": "",
    "MDNS_ENABLED": "1",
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
            "Konnte Konfiguration '%s' nicht lesen: %s", cfg_path, exc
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


def update_config_values(updates: Dict[str, str], cfg_path: str = CFG_FILE) -> None:
    """Update or append KEY=\"VALUE\" entries in config.sh atomically, preserving comments."""
    existing_lines = []
    if cfg_path and os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
            existing_lines = fh.read().splitlines()

    remaining = dict(updates)
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        replaced = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                val_str = str(remaining.pop(key)).replace('"', "")
                if key in ("REFRESH_INTERVAL_SEC", "API_PORT", "MDNS_ENABLED", "LOG_MAX_BYTES", "FALLBACK_TO_DEMO") and val_str.isdigit():
                    new_lines.append(f"{key}={val_str}")
                else:
                    new_lines.append(f'{key}="{val_str}"')
                replaced = True
        if not replaced:
            new_lines.append(line)

    for key, val in remaining.items():
        val_str = str(val).replace('"', "")
        if key in ("REFRESH_INTERVAL_SEC", "API_PORT", "MDNS_ENABLED", "LOG_MAX_BYTES", "FALLBACK_TO_DEMO") and val_str.isdigit():
            new_lines.append(f"{key}={val_str}")
        else:
            new_lines.append(f'{key}="{val_str}"')

    atomic_write_text(cfg_path, "\n".join(new_lines) + "\n")
