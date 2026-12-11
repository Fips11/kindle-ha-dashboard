#!/usr/bin/env python3
"""Render a crisp adaptive 8-bit grayscale E-Ink demo dashboard PNG on any Kindle."""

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
import i18n  # noqa: E402


def get_wlan_ip(iface: str, lang: str = i18n.DEFAULT_LANG) -> str:
    """Parse IPv4 address for iface from ifconfig."""
    out = common.run_cmd(["/sbin/ifconfig", iface]) or common.run_cmd(["ifconfig", iface])
    m = re.search(r"inet addr:([0-9.]+)", out)
    return m.group(1) if m else i18n.t(lang, "disconnected")


def get_uptime_short(lang: str = i18n.DEFAULT_LANG) -> str:
    """Return short uptime string."""
    out = common.run_cmd(["uptime"])
    m = re.search(r"up\s+(.+?),\s+\d+\s+user", out)
    return m.group(1).strip() if m else (out or i18n.t(lang, "unknown_word"))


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
    sx: Any,
    sy: Any,
) -> None:
    """Draw a clean high-contrast E-Ink card with key-value rows."""
    draw.rectangle([x0, y0, x1, y1], fill=255, outline=0, width=2)
    draw.rectangle([x0, y0, x1, y0 + sy(44)], fill=232, outline=0, width=2)
    draw.text((x0 + sx(18), y0 + sy(10)), title, font=f_title, fill=0)

    y = y0 + sy(62)
    for label, value in rows:
        draw.text((x0 + sx(18), y), label, font=f_label, fill=70)
        draw.text((x0 + sx(228), y), value, font=f_val, fill=0)
        y += sy(38)


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ha_dashboard_demo.png"
    cfg = common.parse_config()
    lang = i18n.normalize_lang(cfg.get("UI_LANG", i18n.DEFAULT_LANG))
    disp = common.detect_display_info(cfg=cfg)
    width = int(disp["width"])
    height = int(disp["height"])
    scale = min(width / 758.0, height / 1024.0)

    def sx(v: float) -> int:
        return int(round(v * width / 758.0))

    def sy(v: float) -> int:
        return int(round(v * height / 1024.0))

    def sc(v: float) -> int:
        return max(1, int(round(v * scale)))

    batt = common.read_battery_info()
    batt_pct = f"{batt['pct']}%" if batt["pct"] is not None else "?"
    batt_mv = f"{batt['mv']} mV" if batt["mv"] is not None else "?"
    batt_ma = f"{batt['ma']} mA" if batt["ma"] is not None else "?"
    fl_val = common.run_cmd(["lipc-get-prop", "com.lab126.powerd", "flIntensity"]) or "?"
    fl_max = cfg.get("FRONTLIGHT_MAX", "24") or "24"
    wifi_sig = common.run_cmd(["lipc-get-prop", "com.lab126.wifid", "signalStrength"]) or "?"
    iface = common.detect_wlan_iface()
    wlan_ip = get_wlan_ip(iface, lang=lang)
    up_str = get_uptime_short(lang=lang)
    ha_status = ha_client.probe_http(cfg["HA_PROBE_URL"], timeout=2.0)

    now_time = time.strftime("%H:%M")
    now_date = time.strftime(i18n.t(lang, "date_fmt"))
    now_full = time.strftime(i18n.t(lang, "datetime_fmt"))

    img = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(img)

    bold_path, reg_path = common.find_font_pair()
    f_h1 = common.load_font(bold_path, sc(30))
    f_clock = common.load_font(bold_path, sc(46))
    f_sub = common.load_font(reg_path, sc(21))
    f_card = common.load_font(bold_path, sc(22))
    f_label = common.load_font(reg_path, sc(20))
    f_val = common.load_font(bold_path, sc(19))
    f_small = common.load_font(reg_path, sc(18))

    dev_label = disp.get("device_name") or "Kindle"
    # Header block
    draw.rectangle([sx(28), sy(28), width - sx(28), sy(152)], fill=0)
    draw.text((sx(48), sy(48)), f"{dev_label} · E-Ink Dashboard", font=f_h1, fill=255)
    draw.text((sx(48), sy(96)), i18n.t(lang, "demo_sub", width=width, height=height), font=f_sub, fill=220)
    draw.text((width - sx(178), sy(44)), now_time, font=f_clock, fill=255)
    draw.text((width - sx(170), sy(104)), now_date, font=f_sub, fill=220)

    # Card 1: System & Battery
    draw_card(
        draw,
        sx(28), sy(178), width - sx(28), sy(412),
        i18n.t(lang, "demo_card1_title"),
        [
            (i18n.t(lang, "demo_batt"), f"{batt_pct} ({batt_mv}, {batt_ma})"),
            ("Frontlight:", f"{fl_val} / {fl_max}"),
            (i18n.t(lang, "demo_uptime"), up_str),
            (i18n.t(lang, "demo_display"), f"{width}×{height} Y8 · FBInk + Python 3"),
        ],
        f_card, f_label, f_val, sx, sy,
    )

    # Card 2: Network & Home Assistant
    draw_card(
        draw,
        sx(28), sy(436), width - sx(28), sy(670),
        i18n.t(lang, "demo_card2_title"),
        [
            (i18n.t(lang, "demo_wifi_ip", iface=iface), f"{wlan_ip} (Signal {wifi_sig})"),
            (i18n.t(lang, "demo_probe"), cfg["HA_PROBE_URL"] or i18n.t(lang, "demo_not_set")),
            (i18n.t(lang, "demo_ha_status"), ha_status),
            (i18n.t(lang, "demo_etag"), i18n.t(lang, "demo_etag_val")),
        ],
        f_card, f_label, f_val, sx, sy,
    )

    # Card 3: Dashboard Configuration
    dash_url = cfg["DASHBOARD_URL"]
    url_label = dash_url if dash_url else i18n.t(lang, "demo_url_unset")
    if len(url_label) > 38:
        url_label = url_label[:35] + "..."
    draw_card(
        draw,
        sx(28), sy(694), width - sx(28), sy(928),
        i18n.t(lang, "demo_card3_title"),
        [
            ("DASHBOARD_URL:", url_label),
            (i18n.t(lang, "demo_interval_mode"), f"{cfg['REFRESH_INTERVAL_SEC']} s · SLEEP_MODE={cfg['SLEEP_MODE']}"),
            (i18n.t(lang, "demo_next_step"), i18n.t(lang, "demo_next_step_val")),
            (i18n.t(lang, "demo_kual"), "KUAL -> HA Dashboard -> Start / Stop"),
        ],
        f_card, f_label, f_val, sx, sy,
    )

    # Footer
    draw.line([(sx(28), sy(954)), (width - sx(28), sy(954))], fill=120, width=2)
    draw.text(
        (sx(32), sy(968)),
        i18n.t(lang, "demo_footer", now=now_full),
        font=f_small,
        fill=60,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    common.atomic_write_bytes(out_path, buf.getvalue())
    print(f"Rendered demo PNG to {out_path} ({img.width}x{img.height}, mode={img.mode})")


if __name__ == "__main__":
    main()
