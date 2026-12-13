"""Unit tests for the experimental 3D Wi-Fi positioning & calibration workbench."""
import math
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIFI_TOOL_DIR = os.path.join(REPO_ROOT, "tools", "wifi_3d_test")
if WIFI_TOOL_DIR not in sys.path:
    sys.path.insert(0, WIFI_TOOL_DIR)

import wifi_3d_server as srv  # noqa: E402
import wifi_survey  # noqa: E402


def test_fix_rssi_wraparound():
    assert srv.fix_rssi(-62) == -62
    assert srv.fix_rssi(158) == -98  # unsigned-byte ath6kl wraparound (158 - 256)
    assert srv.fix_rssi(None) is None
    assert wifi_survey.fix_rssi(158) == -98
    assert wifi_survey.fix_rssi(-45) == -45


def test_dist_prec_symmetry_and_floor():
    v1 = {"a": -50.0, "b": -72.0}
    v2 = {"a": -54.0, "b": -72.0}
    assert srv.dist_prec(v1, v1) == 0.0
    d12 = srv.dist_prec(v1, v2)
    d21 = srv.dist_prec(v2, v1)
    assert math.isclose(d12, d21, rel_tol=1e-9)
    assert 1.0 < d12 < 5.0


def test_align_rf_to_real_meters_3d_exact_edges():
    rf_anchors = {
        "Spot 1": (0.0, 0.0, 0.0),
        "Spot 2": (5.0, 0.0, 1.0),
        "Spot 3": (5.0, 6.0, 1.0),
        "Spot 4": (0.0, 6.0, 2.0),
    }
    heights = {"Spot 1": 0.0, "Spot 2": 0.75, "Spot 3": 0.75, "Spot 4": 1.5}
    links = [
        {"a": "Spot 1", "b": "Spot 2", "meters": 3.2},
        {"a": "Spot 2", "b": "Spot 3", "meters": 4.0},
        {"a": "Spot 3", "b": "Spot 4", "meters": 3.5},
    ]
    coords_rf = [rf_anchors[f"Spot {i}"] for i in range(1, 5)]
    coords_m, anchor_m, cal_edges, cal_m, cal_h, _ = srv.align_rf_to_real_meters_3d(
        coords_rf, rf_anchors, heights, links
    )
    assert cal_m is True
    assert cal_h is True
    assert len(coords_m) == 4
    assert anchor_m["Spot 1"][2] == 0.0
    assert anchor_m["Spot 4"][2] == 1.5
    for edge in cal_edges:
        assert abs(edge["fit_m"] - edge["true_m"]) <= 0.08


def test_build_metric_planes_and_analyze_rows():
    srv.spot_heights.clear()
    srv.meter_links.clear()
    srv.spot_heights.update({"Spot 1": 0.0, "Spot 2": 1.5, "Spot 3": 0.0})
    srv.meter_links.extend([
        {"a": "Spot 1", "b": "Spot 2", "meters": 3.5},
        {"a": "Spot 2", "b": "Spot 3", "meters": 4.0},
    ])

    spot_profiles = [
        ("Spot 1", {"02:11:00:00:00:01": -48, "02:22:00:00:00:02": -74, "02:33:00:00:00:03": -82}),
        ("Spot 2", {"02:11:00:00:00:01": -68, "02:22:00:00:00:02": -50, "02:33:00:00:00:03": -70}),
        ("Spot 3", {"02:11:00:00:00:01": -80, "02:22:00:00:00:02": -72, "02:33:00:00:00:03": -46}),
    ]
    rows = []
    seq = 0
    for _, prof in spot_profiles:
        for _ in range(9):
            seq += 1
            rows.append({
                "seq": seq,
                "mode": "burst5_tsf",
                "iso": f"2026-12-13T18:00:{seq:02d}",
                "dur_s": 4.2,
                "battery": {"pct": 85},
                "aps": [
                    {"bssid": b, "freq": 2412, "rssi": r, "hits": 5, "ssid": f"AP_{b[-2:]}"}
                    for b, r in prof.items()
                ],
            })

    payload = srv.analyze_rows(rows)
    assert payload["status"] == "live"
    assert len(payload["spots"]) == 3
    assert payload["calibrated_m"] is True
    assert payload["calibrated_h"] is True
    assert any(p["is_floor"] for p in payload["planes"])
    assert len(payload["ap_positions"]) >= 1


def test_huber_softmiss_and_hybrid_rbf_warp():
    # Weak AP dropout (-89 dBm -> missing) should penalize far less than strong AP dropout (-52 dBm -> missing)
    base = {"ap1": -55.0, "ap2": -60.0, "weak": -89.0, "strong": -52.0}
    drop_weak = {"ap1": -55.0, "ap2": -60.0, "strong": -52.0}
    drop_strong = {"ap1": -55.0, "ap2": -60.0, "weak": -89.0}
    assert srv.dist_prec(base, drop_weak) < srv.dist_prec(base, drop_strong) * 0.4

    # Non-linear warp: 4 anchors with spot_vecs + query_vecs should land tightly near solved anchors
    rf_anchors = {
        "Spot 1": (0.0, 0.0, 0.0),
        "Spot 2": (4.0, 0.2, 0.5),
        "Spot 3": (4.2, 5.0, 0.5),
        "Spot 4": (0.1, 4.8, 1.8),
    }
    spot_vecs = {
        "Spot 1": {"a": -45.0, "b": -78.0, "c": -84.0},
        "Spot 2": {"a": -68.0, "b": -48.0, "c": -76.0},
        "Spot 3": {"a": -76.0, "b": -58.0, "c": -49.0},
        "Spot 4": {"a": -60.0, "b": -74.0, "c": -54.0},
    }
    heights = {"Spot 1": 0.0, "Spot 2": 0.75, "Spot 3": 0.75, "Spot 4": 2.0}
    links = [
        {"a": "Spot 1", "b": "Spot 2", "meters": 3.3},
        {"a": "Spot 2", "b": "Spot 3", "meters": 3.8},
        {"a": "Spot 3", "b": "Spot 4", "meters": 5.0},
    ]
    names = ["Spot 1", "Spot 2", "Spot 3", "Spot 4"]
    coords_m, anchor_m, cal_edges, cal_m, cal_h, _ = srv.align_rf_to_real_meters_3d(
        [rf_anchors[n] for n in names],
        rf_anchors,
        heights,
        links,
        spot_vecs=spot_vecs,
        query_vecs=[spot_vecs[n] for n in names],
        stable_aps={"a", "b", "c"},
    )
    assert cal_m and cal_h
    for i, n in enumerate(names):
        err = math.sqrt(sum((coords_m[i][c] - anchor_m[n][c]) ** 2 for c in range(3)))
        assert err < 0.25
    for e in cal_edges:
        assert abs(e["fit_m"] - e["true_m"]) <= 0.06


# ---------------------------------------------------------------------------
# Tests for PW2 production modules: wifi_scanner.py, wifi_locator.py, E-Ink UI
# ---------------------------------------------------------------------------

KINDLE_BIN_DIR = os.path.join(REPO_ROOT, "extensions", "ha_dashboard", "bin")
if KINDLE_BIN_DIR not in sys.path:
    sys.path.insert(0, KINDLE_BIN_DIR)

import eink_renderer  # noqa: E402
import wifi_locator  # noqa: E402
import wifi_scanner  # noqa: E402


def test_pw2_wifi_scanner_burst_and_rotation_steps():
    scan_results = (
        "bssid / frequency / signal level / flags / ssid\n"
        "02:11:22:33:44:01\t2412\t-52\t[WPA2]\tHomeNet\n"
        "02:22:33:44:55:02\t2437\t-70\t[WPA2]\tNeighbor\n"
        "02:33:44:55:66:03\t2462\t158\t[WPA2]\tWeakWrap\n"
        "02:44:55:66:77:04\t2412\t-60\t[WPA2]\tStaleCache\n"
    )
    step_counter = {"n": 0}

    def fake_runner(args, stdin_text=None, timeout=4.0):
        if "scan_results" in args:
            return scan_results
        if stdin_text is not None:
            step_counter["n"] += 1
            n = step_counter["n"]
            return (
                f"id=0\nbssid=02:11:22:33:44:01\nfreq=2412\nlevel=-52\nage=1\ntsf={1000 + n}\n"
                f"id=1\nbssid=02:22:33:44:55:02\nfreq=2437\nlevel=-70\nage=0\ntsf={2000 + n}\n"
                f"id=2\nbssid=02:33:44:55:66:03\nfreq=2462\nlevel=158\nage=1\ntsf={3000 + n}\n"
                f"id=3\nbssid=02:44:55:66:77:04\nfreq=2412\nlevel=-60\nage=25\ntsf={4000 + n}\n"
            )
        if "signal_poll" in args:
            return "RSSI=-52\nLINKSPEED=65\n"
        if "status" in args:
            return "bssid=02:11:22:33:44:01\nfreq=2412\nssid=HomeNet\n"
        return "OK\n"

    scanner = wifi_scanner.WifiScanner(
        iface="wlan0",
        cmd_runner=fake_runner,
        sleep_fn=lambda _s: None,
        time_fn=lambda: 1000.0,
    )
    burst = scanner.scan_burst(burst_count=3)
    assert burst["connected_rssi"] == -52.0
    # StaleCache (age=25) must be dropped; WeakWrap (+158 -> -98) must be normalized
    assert len(burst["vec"]) == 3
    assert burst["vec"]["2462:33:44:55:66"] == -98.0

    # Simulate 4x 90-degree + upright capture
    steps = []
    for lbl, shift in [("0°", 0.0), ("90°", -6.0), ("180°", -10.0), ("270°", -4.0), ("upright", -8.0)]:
        st = scanner.capture_rotation_step(lbl, bursts_per_step=1, countdown_sec=0, burst_count=2)
        st["vec"]["2412:11:22:33:44"] += shift
        steps.append(st)
    combined = wifi_scanner.WifiScanner.finalize_rotation_steps(steps)
    assert combined["mode"] == "rotation_90_upright"
    assert len(combined["prototypes"]) == 5
    assert combined["counterphase_db"] >= 9.5


def test_pw2_wifi_locator_fresh_install_calibration_and_crud(tmp_path):
    pts_file = str(tmp_path / "wifi_points.json")
    log_file = str(tmp_path / "wifi_tracking.jsonl")
    loc = wifi_locator.WifiLocator(points_file=pts_file, raw_log_file=log_file)

    # 1. Fresh install fallback: uncalibrated defaults still output & log coordinates
    raw_scan = {
        "vec": {"2412:11:22:33:44": -54.0, "2437:22:33:44:55": -72.0, "2462:33:44:55:66": -80.0},
        "connected_phys": "2412:11:22:33:44",
        "connected_rssi": -54.0,
    }
    fix0 = loc.estimate_position(raw_scan)
    assert fix0["calibrated"] is False
    assert fix0["calibration_level"] == "uncalibrated"
    assert fix0["x"] > 0.0 and fix0["deviation_m"] >= 1.5
    assert os.path.exists(log_file)

    # 2. Record Router (0,0,0) + Floor-plan +X axis point + 2 more points (with 2nd height & rotation_90)
    p1 = loc.add_point(
        {"mode": "simple", "vec": {"2412:11:22:33:44": -38.0, "2437:22:33:44:55": -78.0, "2462:33:44:55:66": -84.0}, "connected_phys": "2412:11:22:33:44", "bursts": 10},
        is_router=True,
    )
    assert p1["is_router"] is True and (p1["x"], p1["y"], p1["z"]) == (0.0, 0.0, 0.0)

    p2 = loc.add_point(
        {"mode": "simple", "vec": {"2412:11:22:33:44": -56.0, "2437:22:33:44:55": -52.0, "2462:33:44:55:66": -78.0}, "bursts": 10},
        name="Flur Nord",
        axis_lock="+x",
        distance_m=4.0,
        z=0.0,
    )
    assert p2["x"] == 4.0 and p2["y"] == 0.0 and p2["axis_lock"] == "+x"

    p3 = loc.add_point(
        {
            "mode": "rotation_90",
            "vec": {"2412:11:22:33:44": -64.0, "2437:22:33:44:55": -60.0, "2462:33:44:55:66": -50.0},
            "prototypes": [
                {"2412:11:22:33:44": -60.0, "2437:22:33:44:55": -62.0, "2462:33:44:55:66": -52.0},
                {"2412:11:22:33:44": -68.0, "2437:22:33:44:55": -58.0, "2462:33:44:55:66": -48.0},
            ],
            "bursts": 8,
            "orientation_spread_db": 2.4,
            "counterphase_db": 8.0,
        },
        name="Schreibtisch",
        x=2.0,
        y=3.5,
        z=-0.8,
    )
    p4 = loc.add_point(
        {"mode": "rotation_90_upright", "vec": {"2412:11:22:33:44": -72.0, "2437:22:33:44:55": -66.0, "2462:33:44:55:66": -60.0}, "bursts": 10, "orientation_spread_db": 2.0, "counterphase_db": 10.0},
        name="OG",
        x=1.5,
        y=2.5,
        z=2.4,
    )

    assert loc.device_char["rotation_samples"] == 2
    fix_desk = loc.estimate_position({"vec": p3["x"] and {"2412:11:22:33:44": -68.0, "2437:22:33:44:55": -58.0, "2462:33:44:55:66": -48.0}})
    assert fix_desk["calibrated"] is True
    assert fix_desk["calibration_level"] == "full_3d"
    assert fix_desk["nearest_point"] == "Schreibtisch"
    assert abs(fix_desk["z"] - (-0.8)) < 1.2

    # 3. Update & Delete point (HA sync flow) + Reload persistence
    upd = loc.update_point(p2["id"], name="Wand +X", distance_m=4.5)
    assert upd["name"] == "Wand +X" and upd["x"] == 4.5 and upd["y"] == 0.0
    assert loc.delete_point(p4["id"]) is True
    assert len(loc.list_points_summary()) == 3

    reloaded = wifi_locator.WifiLocator(points_file=pts_file, raw_log_file=log_file)
    assert len(reloaded.points) == 3
    assert reloaded.points[p2["id"]]["name"] == "Wand +X"


def test_pw2_wifi_tracking_menu_renders_cleanly(tmp_path):
    renderer = eink_renderer.EinkDashboardRenderer(width=758, height=1024, lang="de")
    out_idle = str(tmp_path / "wifi_idle.png")
    hits_idle = renderer.render_wifi_tracking_screen(
        out_path=out_idle,
        wifi_info={
            "enabled": True,
            "interval_sec": 300,
            "sleep_enabled": True,
            "pos": {"x": 1.25, "y": -2.10, "z": -0.75, "deviation_m": 0.38, "calibration_level": "full_3d"},
            "points": [
                {"id": "pt_001", "name": "Router", "mode": "simple", "is_router": True, "axis_lock": "none", "x": 0.0, "y": 0.0, "z": 0.0, "bursts": 10},
                {"id": "pt_002", "name": "Sofa", "mode": "rotation_90_upright", "is_router": False, "axis_lock": "+x", "x": 3.5, "y": 0.0, "z": -0.8, "bursts": 10},
            ],
            "points_page": 0,
            "capture_role": "+x",
            "capture": {"active": False},
        },
        telemetry={"batt": "88%", "fl": 6, "fl_max": 24},
        last_action="Bereit",
    )
    assert os.path.exists(out_idle)
    actions = {h[0] for h in hits_idle}
    assert {"wifi_toggle_enabled", "wifi_cycle_interval", "wifi_toggle_sleep", "wifi_start_simple", "wifi_start_rotation", "wifi_delete_point"}.issubset(actions)

    out_cap = str(tmp_path / "wifi_cap.png")
    hits_cap = renderer.render_wifi_tracking_screen(
        out_path=out_cap,
        wifi_info={
            "enabled": True,
            "interval_sec": 60,
            "sleep_enabled": False,
            "pos": {},
            "points": [],
            "capture": {
                "active": True,
                "phase": "waiting_upright",
                "message": "4x90° fertig! Optional: hochkant stellen & '+ Hochkant' oder 'Fertig & Sichern'.",
            },
        },
        telemetry={"batt": "88%", "fl": 6, "fl_max": 24},
        last_action="Schritt 4/4 fertig",
    )
    assert os.path.exists(out_cap)
    cap_actions = {h[0] for h in hits_cap}
    assert {"wifi_capture_upright", "wifi_capture_finish", "wifi_capture_cancel"}.issubset(cap_actions)


def test_ha_3d_map_lovelace_card_present():
    card_path = os.path.join(REPO_ROOT, "custom_components", "kindle_ha_dashboard", "www", "kindle-3d-map-card.js")
    assert os.path.isfile(card_path)
    txt = open(card_path, "r", encoding="utf-8").read()
    assert "customElements.define(\"kindle-3d-map-card\"" in txt
    assert "Router (0,0,0)" in txt


def test_pw2_pairwise_links_checklist_and_numpad_render(tmp_path):
    pts_file = str(tmp_path / "wifi_points.json")
    loc = wifi_locator.WifiLocator(points_file=pts_file, raw_log_file="")
    p1 = loc.add_point({"mode": "simple", "vec": {"2412:11:00:00:01": -40.0, "2412:22:00:00:02": -80.0}}, is_router=True)
    p2 = loc.add_point({"mode": "simple", "vec": {"2412:11:00:00:01": -58.0, "2412:22:00:00:02": -62.0}}, axis_lock="+x", z=0.0)
    p3 = loc.add_point({"mode": "rotation_90", "vec": {"2412:11:00:00:01": -66.0, "2412:22:00:00:02": -50.0}}, z=-0.8)
    p4 = loc.add_point({"mode": "rotation_90", "vec": {"2412:11:00:00:01": -72.0, "2412:22:00:00:02": -56.0}}, z=-0.8)

    loc.set_link(p1["id"], p2["id"], 3.30)
    loc.set_link(p2["id"], p3["id"], 3.83)
    loc.set_link(p3["id"], p4["id"], 2.45)

    chk = loc.calibration_checklist()
    assert chk["has_router"] is True
    assert chk["has_axis"] is True
    assert chk["points_ok"] is True and chk["heights_ok"] is True
    assert chk["links_count"] == 3
    assert chk["ready_3d"] is True

    # Verify E-Ink numpad renders cleanly with all key hitboxes
    renderer = eink_renderer.EinkDashboardRenderer(width=758, height=1024, lang="de")
    out_pad = str(tmp_path / "numpad.png")
    hits = renderer.render_wifi_numpad_screen(
        out_path=out_pad,
        pad_info={
            "point_id": p3["id"],
            "point_name": "Punkt 3",
            "ref_id": p2["id"],
            "ref_name": "Punkt 2",
            "active_field": "dist",
            "dist_str": "3.83",
            "z_str": "-0.8",
        },
        telemetry={"batt": "82%", "fl": 4, "fl_max": 24},
        last_action="Bereit",
    )
    assert os.path.exists(out_pad)
    acts = {h[0] for h in hits}
    assert {"wifi_pad_cycle_ref", "wifi_pad_field_dist", "wifi_pad_field_z", "wifi_pad_key", "wifi_pad_bksp", "wifi_pad_save", "wifi_pad_skip"}.issubset(acts)
