#!/usr/bin/env python3
"""Render all Kindle E-Ink screens offline on PC with realistic sample data."""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Dict, List

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BIN_DIR = os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin")
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import eink_renderer  # noqa: E402
import pattern_lock  # noqa: E402


def _ensure_pc_fonts() -> None:
    """Use crisp Windows/Linux TrueType fonts on PC when Kindle fonts are absent."""
    bold_p, reg_p = common.find_font_pair()
    if os.path.isfile(bold_p) and os.path.isfile(reg_p):
        return
    candidates = [
        (r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\segoeui.ttf"),
        (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf"),
        ("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf", "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    for cand_b, cand_r in candidates:
        if os.path.isfile(cand_b) and os.path.isfile(cand_r):
            common.find_font_pair = lambda _b=cand_b, _r=cand_r: (_b, _r)  # type: ignore[assignment]
            return


def _sample_views_and_states(now: float) -> tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    views: List[Dict[str, Any]] = [
        {
            "title": "Wohnzimmer",
            "path": "wohnzimmer",
            "cards": [
                {"type": "heading", "heading": "Wohnzimmer · Übersicht"},
                {
                    "type": "grid",
                    "columns": 2,
                    "cards": [
                        {"type": "tile", "entity": "light.wohnzimmer_decke", "name": "Deckenlicht"},
                        {"type": "tile", "entity": "switch.kaffeemaschine", "name": "Kaffeemaschine"},
                        {"type": "tile", "entity": "climate.wohnzimmer", "name": "Heizung"},
                        {"type": "tile", "entity": "sensor.wohnzimmer_temp", "name": "Temperatur"},
                    ],
                },
                {
                    "type": "entities",
                    "title": "Zuhause & Klima",
                    "entities": [
                        {"entity": "sensor.aussentemperatur", "name": "Außentemperatur"},
                        {"entity": "binary_sensor.haustuer", "name": "Haustür"},
                        {"entity": "sensor.stromverbrauch", "name": "Aktuelle Leistung"},
                    ],
                },
            ],
        },
        {
            "title": "Verlauf",
            "path": "verlauf",
            "cards": [
                {
                    "type": "history-graph",
                    "title": "Temperatur (24h)",
                    "hours_to_show": 24,
                    "entities": [
                        {"entity": "sensor.wohnzimmer_temp", "name": "Wohnzimmer"},
                        {"entity": "sensor.aussentemperatur", "name": "Außen"},
                    ],
                }
            ],
        },
    ]

    states: Dict[str, Dict[str, Any]] = {
        "light.wohnzimmer_decke": {"state": "on", "attributes": {"friendly_name": "Deckenlicht", "brightness": 190}},
        "switch.kaffeemaschine": {"state": "off", "attributes": {"friendly_name": "Kaffeemaschine"}},
        "climate.wohnzimmer": {
            "state": "heat",
            "attributes": {"friendly_name": "Heizung", "current_temperature": 21.4, "temperature": 21.5, "hvac_action": "heating"},
        },
        "sensor.wohnzimmer_temp": {"state": "21.4", "attributes": {"friendly_name": "Temperatur", "unit_of_measurement": "°C"}},
        "sensor.aussentemperatur": {"state": "6.2", "attributes": {"friendly_name": "Außentemperatur", "unit_of_measurement": "°C"}},
        "binary_sensor.haustuer": {"state": "off", "attributes": {"friendly_name": "Haustür", "device_class": "door"}},
        "sensor.stromverbrauch": {"state": "412", "attributes": {"friendly_name": "Aktuelle Leistung", "unit_of_measurement": "W"}},
    }

    hist_indoor = [(now - (24 - i) * 3600, 20.4 + 0.9 * ((i % 6) / 5.0)) for i in range(25)]
    hist_outdoor = [(now - (24 - i) * 3600, 4.1 + 3.2 * ((i % 12) / 11.0)) for i in range(25)]
    history_map = {
        "sensor.wohnzimmer_temp": hist_indoor,
        "sensor.aussentemperatur": hist_outdoor,
    }
    return views, states, history_map


def render_all_previews(out_dir: str, width: int = 758, height: int = 1024, lang: str = "de") -> List[str]:
    """Render all Kindle UI screens into out_dir and return the written file paths."""
    _ensure_pc_fonts()
    os.makedirs(out_dir, exist_ok=True)
    rend = eink_renderer.EinkDashboardRenderer(width=width, height=height, lang=lang)
    now = time.time()
    telemetry = {"batt": "84%", "fl": 8, "fl_max": 24}
    views, states, history_map = _sample_views_and_states(now)

    written: List[str] = []

    def _p(name: str) -> str:
        path = os.path.join(out_dir, name)
        written.append(path)
        return path

    # 1-2. Dashboard pages
    rend.render_view(
        out_path=_p("01_dashboard_tiles.png"),
        views=views,
        view_idx=0,
        states=states,
        history_map=history_map,
        chart_hours_overrides={},
        telemetry=telemetry,
        last_action="Bereit - Wischen oder Tippen",
        ha_sync_str="01:15:00",
        show_controls=True,
    )
    rend.render_view(
        out_path=_p("02_dashboard_chart.png"),
        views=views,
        view_idx=1,
        states=states,
        history_map=history_map,
        chart_hours_overrides={},
        telemetry=telemetry,
        last_action="Tab: Verlauf",
        ha_sync_str="01:15:00",
        show_controls=True,
    )

    # 3-7. Main Menu & Options Pages 1-4
    menu_info = {
        "ha_url": "http://192.0.2.10:8123",
        "dashboard": "kindle-dashboard",
        "ip": "192.0.2.50",
        "autostart": True,
        "upstart_installed": True,
        "show_controls": True,
        "lock_mode": "control",
        "remote_update_enabled": False,
        "paired_count": 1,
        "has_manual_token": False,
        "on_charge_start": "wake_interactive",
        "on_charge_end": "sleep",
    }
    rend.render_menu_screen(
        out_path=_p("03_menu_main.png"),
        info=menu_info,
        telemetry=telemetry,
        last_action="HA Dashboard Menü",
        submenu="main",
    )
    for page_idx, suffix in (
        (0, "04_menu_options_p1_ha.png"),
        (1, "05_menu_options_p2_display.png"),
        (2, "06_menu_options_p3_system.png"),
        (3, "07_menu_options_p4_security.png"),
    ):
        rend.render_menu_screen(
            out_path=_p(suffix),
            info=menu_info,
            telemetry=telemetry,
            last_action=f"Seite {page_idx + 1}/4",
            submenu="options",
            options_page=page_idx,
        )

    # 8. HA Instances screen
    sample_clients = [
        {
            "ip": "192.0.2.10",
            "allowed": True,
            "is_active_ha": True,
            "has_token": True,
            "pairing_state": "paired",
            "ha_token_status": "valid",
            "last_seen_age_sec": 6,
            "ha_url": "http://192.0.2.10:8123",
        },
        {
            "ip": "192.0.2.20",
            "allowed": True,
            "is_active_ha": False,
            "has_token": True,
            "pairing_state": "paired",
            "ha_token_status": "present",
            "last_seen_age_sec": 120,
            "ha_url": "http://192.0.2.20:8123",
        },
        {
            "ip": "192.0.2.99",
            "allowed": True,
            "is_active_ha": False,
            "has_token": False,
            "pairing_state": "revoked",
            "ha_token_status": "missing",
            "last_seen_age_sec": 45,
            "ha_url": "http://192.0.2.99:8123",
        },
        {
            "ip": "192.0.2.77",
            "allowed": False,
            "is_active_ha": False,
            "has_token": False,
            "pairing_state": "none",
            "ha_token_status": "missing",
            "last_seen_age_sec": 300,
            "ha_url": "http://192.0.2.77:8123",
        },
    ]
    rend.render_clients_screen(
        out_path=_p("08_ha_instances.png"),
        clients=sample_clients,
        active_ha_url="http://192.0.2.10:8123",
        telemetry=telemetry,
        last_action="HA-Instanzen",
    )

    # 9-10. Pairing PIN screens (active & locked)
    rend.render_pairing_screen(
        out_path=_p("09_pairing_active.png"),
        pairing_info={
            "active": True,
            "pin": "482917",
            "pin_display": "482 917",
            "target_ip": "192.0.2.10",
            "remaining_sec": 165,
            "attempts_used": 0,
            "max_attempts": 3,
            "closed_reason": "",
        },
        device_ip="192.0.2.50",
        api_port=8099,
        telemetry=telemetry,
        last_action="Home Assistant koppeln",
    )
    rend.render_pairing_screen(
        out_path=_p("10_pairing_locked.png"),
        pairing_info={
            "active": False,
            "pin": "",
            "pin_display": "",
            "target_ip": "",
            "remaining_sec": 0,
            "attempts_used": 3,
            "max_attempts": 3,
            "closed_reason": "max_attempts",
        },
        device_ip="192.0.2.50",
        api_port=8099,
        telemetry=telemetry,
        last_action="Kopplung beendet",
    )

    # 11-12. Gestures & Enrollment
    sample_store = {
        "templates": [
            {"id": "g1", "name": "Alle Lichter aus", "enabled": True, "action": "ha_service", "samples": [[], []]},
            {"id": "g2", "name": "Gute Nacht", "enabled": True, "action": "ha_event", "samples": [[], [], []]},
        ],
        "sliders": [
            {"id": "sl1", "name": "Frontlight Kreis", "enabled": True, "kind": "circle", "target": "frontlight"},
        ],
    }
    rend.render_gestures_screen(
        out_path=_p("11_gestures_list.png"),
        store=sample_store,
        telemetry=telemetry,
        last_action="Gesten & Regler",
    )
    rend.render_gesture_enroll_screen(
        out_path=_p("12_gesture_enroll.png"),
        name="Alle Lichter aus",
        samples_done=1,
        current_pts=[(180, 260, 0), (380, 520, 0), (560, 280, 0)],
        telemetry=telemetry,
        last_action="Sample 1/3 erfasst",
    )

    # 13. Pattern Lock screen
    pattern_lock.render_lock_screen(
        out_path=_p("13_pattern_lock.png"),
        width=width,
        height=height,
        title="Muster-Sperre",
        subtitle="Muster zum Entsperren zeichnen",
        drawn_nodes=(1, 2, 5, 8, 9),
        show_lines=True,
        error_msg="",
        telemetry=telemetry,
        allow_cancel=True,
        lang=lang,
    )

    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="Render all Kindle E-Ink screens offline as PNG previews.")
    parser.add_argument("--out", default=os.path.join(REPO_ROOT, "docs", "previews"), help="Output directory")
    parser.add_argument("--width", type=int, default=758, help="Screen width (default: 758)")
    parser.add_argument("--height", type=int, default=1024, help="Screen height (default: 1024)")
    parser.add_argument("--lang", choices=("de", "en"), default="de", help="UI language (default: de)")
    args = parser.parse_args()

    files = render_all_previews(args.out, width=args.width, height=args.height, lang=args.lang)
    print(f"Rendered {len(files)} PNG previews into {os.path.abspath(args.out)}:")
    for path in files:
        print(f"  - {os.path.basename(path)} ({os.path.getsize(path)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
