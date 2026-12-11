#!/usr/bin/env python3
"""Render a crisp 758x1024 8-bit grayscale E-Ink demo dashboard PNG on the Kindle PW2."""

from __future__ import annotations

import io
import os
import re
import sys
import time
from typing import Any, List, Tuple

from PIL import Image, ImageDraw

BIN_DIR = os.path.dirname(os.path.abspath(__file__))
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import ha_client  # noqa: E402

WIDTH = 758
HEIGHT = 1024


def get_wlan_ip() -> str:
    """Parse wlan0 IPv4 address from ifconfig."""
    out = common.run_cmd(["/sbin/ifconfig", "wlan0"])
    if not out:
        out = common.run_cmd(["ifconfig", "wlan0"])
    m = re.search(r"inet addr:([0-9.]+)", out)
    return m.group(1) if m else "getrennt"


def get_uptime_short() -> str:
    """Return short uptime string."""
    out = common.run_cmd(["uptime"])
    m = re.search(r"up\s+(.+?),\s+\d+\s+user", out)
    return m.group(1).strip() if m else (out or "unbekannt")


def draw_card(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    title: str,
    rows: List[Tuple[str, str]],
    f_title: Any,
    f_label: Any,
    f_val: Any,
) -> None:
    """Draw a clean high-contrast E-Ink card with key-value rows."""
    draw.rectangle([x0, y0, x1, y1], fill=255, outline=0, width=2)
    draw.rectangle([x0, y0, x1, y0 + 44], fill=232, outline=0, width=2)
    draw.text((x0 + 18, y0 + 10), title, font=f_title, fill=0)

    y = y0 + 62
    for label, value in rows:
        draw.text((x0 + 18, y), label, font=f_label, fill=70)
        draw.text((x0 + 228, y), value, font=f_val, fill=0)
        y += 38


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ha_dashboard_demo.png"
    cfg = common.parse_config()

    batt_pct = common.run_cmd(["gasgauge-info", "-c"]) or "?"
    batt_mv = common.run_cmd(["gasgauge-info", "-v"]) or "?"
    batt_ma = common.run_cmd(["gasgauge-info", "-l"]) or "?"
    fl_val = common.run_cmd(["lipc-get-prop", "com.lab126.powerd", "flIntensity"]) or "?"
    wifi_sig = common.run_cmd(["lipc-get-prop", "com.lab126.wifid", "signalStrength"]) or "?"
    wlan_ip = get_wlan_ip()
    up_str = get_uptime_short()
    ha_status = ha_client.probe_http(cfg["HA_PROBE_URL"], timeout=2.0)

    now_time = time.strftime("%H:%M")
    now_date = time.strftime("%d.%m.%Y")
    now_full = time.strftime("%d.%m.%Y %H:%M:%S")

    img = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(img)

    f_h1 = common.load_font(common.FONT_BOLD, 30)
    f_clock = common.load_font(common.FONT_BOLD, 46)
    f_sub = common.load_font(common.FONT_REG, 21)
    f_card = common.load_font(common.FONT_BOLD, 22)
    f_label = common.load_font(common.FONT_REG, 20)
    f_val = common.load_font(common.FONT_BOLD, 19)
    f_small = common.load_font(common.FONT_REG, 18)

    # Header block
    draw.rectangle([28, 28, WIDTH - 28, 152], fill=0)
    draw.text((48, 48), "Kindle PW2 · E-Ink Dashboard", font=f_h1, fill=255)
    draw.text((48, 96), "KUAL Client-Testmodus (758×1024 Graustufen)", font=f_sub, fill=220)
    draw.text((WIDTH - 178, 44), now_time, font=f_clock, fill=255)
    draw.text((WIDTH - 170, 104), now_date, font=f_sub, fill=220)

    # Card 1: System & Akku
    draw_card(
        draw,
        28, 178, WIDTH - 28, 412,
        "1. System & Akku (Live-Telemetrie)",
        [
            ("Akkustand:", f"{batt_pct} ({batt_mv}, {batt_ma})"),
            ("Frontlight:", f"{fl_val} / 24"),
            ("Laufzeit (Uptime):", up_str),
            ("Display / Client:", "758×1024 Y8 · USBNet FBInk + Python 3.9"),
        ],
        f_card, f_label, f_val,
    )

    # Card 2: Netzwerk & Home Assistant
    draw_card(
        draw,
        28, 436, WIDTH - 28, 670,
        "2. Netzwerk & Home Assistant",
        [
            ("WLAN-IP (wlan0):", f"{wlan_ip} (Signal {wifi_sig})"),
            ("HA-Probe-Ziel:", cfg["HA_PROBE_URL"] or "nicht gesetzt"),
            ("HA-Status:", ha_status),
            ("ETag / 304-Cache:", "Aktiv (vermeidet unnötigen E-Ink-Flash)"),
        ],
        f_card, f_label, f_val,
    )

    # Card 3: Dashboard-Konfiguration
    dash_url = cfg["DASHBOARD_URL"]
    url_label = dash_url if dash_url else "Noch nicht gesetzt (Demo aktiv)"
    if len(url_label) > 38:
        url_label = url_label[:35] + "..."
    draw_card(
        draw,
        28, 694, WIDTH - 28, 928,
        "3. Client-Konfiguration (config.sh)",
        [
            ("DASHBOARD_URL:", url_label),
            ("Intervall / Modus:", f"{cfg['REFRESH_INTERVAL_SEC']} s · SLEEP_MODE={cfg['SLEEP_MODE']}"),
            ("Nächster Schritt:", "Touch-Dashboard in KUAL starten"),
            ("Bedienung (KUAL):", "KUAL -> HA Dashboard -> Start / Stop"),
        ],
        f_card, f_label, f_val,
    )

    # Footer
    draw.line([(28, 954), (WIDTH - 28, 954)], fill=120, width=2)
    draw.text(
        (32, 968),
        f"Aktualisiert: {now_full}   ·   Zurück zu KOReader/Kindle: Tippen oder KUAL",
        font=f_small,
        fill=60,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    common.atomic_write_bytes(out_path, buf.getvalue())
    print(f"Rendered demo PNG to {out_path} ({img.width}x{img.height}, mode={img.mode})")


if __name__ == "__main__":
    main()
