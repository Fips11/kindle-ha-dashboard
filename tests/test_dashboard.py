"""Offline unit tests for Kindle HA E-Ink Dashboard modules."""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import time
import unittest

from PIL import Image

BIN_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "extensions", "ha_dashboard", "bin")
)
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import eink_renderer  # noqa: E402
import ha_client  # noqa: E402
import touch_dashboard  # noqa: E402


class TestCommon(unittest.TestCase):
    """Tests for shared configuration parsing and atomic file helpers."""

    def test_parse_config_and_probe_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    '# comment line\n'
                    'HA_URL=""\n'
                    'HA_PROBE_URL="http://10.0.0.5:8123/"\n'
                    "REFRESH_INTERVAL_SEC=120\n"
                    "HA_DASHBOARD_PATH='my-kindle'\n"
                )
            cfg = common.parse_config(cfg_path)
            self.assertEqual(cfg["HA_PROBE_URL"], "http://10.0.0.5:8123/")
            self.assertEqual(cfg["HA_URL"], "http://10.0.0.5:8123")
            self.assertEqual(cfg["REFRESH_INTERVAL_SEC"], "120")
            self.assertEqual(cfg["HA_DASHBOARD_PATH"], "my-kindle")

    def test_atomic_write_text_and_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            txt_path = os.path.join(tmp, "data.json")
            bin_path = os.path.join(tmp, "img.png")

            common.atomic_write_text(txt_path, '{"ok": true}')
            common.atomic_write_bytes(bin_path, b"\x89PNG\r\n\x1a\n")

            with open(txt_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), '{"ok": true}')
            with open(bin_path, "rb") as fh:
                self.assertEqual(fh.read(), b"\x89PNG\r\n\x1a\n")

            leftovers = [f for f in os.listdir(tmp) if ".tmp." in f]
            self.assertEqual(leftovers, [])


class TestHaClient(unittest.TestCase):
    """Tests for HA client helpers and RFC-6455 frame roundtrip."""

    def test_downsample_keeps_endpoints(self) -> None:
        pts = [(float(i), float(i * 2)) for i in range(250)]
        reduced = ha_client._downsample(pts, max_points=50)
        self.assertEqual(len(reduced), 50)
        self.assertEqual(reduced[0], pts[0])
        self.assertEqual(reduced[-1], pts[-1])
        self.assertEqual(ha_client._downsample(pts[:10], max_points=50), pts[:10])

    def test_parse_iso_epoch(self) -> None:
        ep = ha_client._parse_iso_epoch("2026-12-11T12:00:00Z")
        self.assertIsNotNone(ep)
        self.assertAlmostEqual(ep or 0.0, 1796990400.0, places=1)
        self.assertIsNone(ha_client._parse_iso_epoch("not-a-timestamp"))
        self.assertIsNone(ha_client._parse_iso_epoch(""))

    def test_websocket_send_recv_roundtrip(self) -> None:
        s1, s2 = socket.socketpair()
        try:
            payload = '{"id": 1, "type": "lovelace/config", "msg": "äöü"}'
            ha_client._ws_send_text(s1, payload)
            recv_buf = bytearray()
            received = ha_client._ws_recv_message(s2, recv_buf)
            self.assertEqual(received, payload)
        finally:
            s1.close()
            s2.close()


class TestEinkRenderer(unittest.TestCase):
    """Tests for state formatting, chart keys, and E-Ink rendering."""

    def test_format_num_and_state(self) -> None:
        self.assertEqual(eink_renderer.format_num(21.4, "°C"), "21.4 °C")
        self.assertEqual(eink_renderer.format_num(2.5, "kW"), "2.5 kW")
        self.assertEqual(eink_renderer.format_state("light.flur", {"state": "on", "attributes": {}}), "AN")
        self.assertEqual(
            eink_renderer.format_state(
                "weather.home", {"state": "cloudy", "attributes": {"temperature": 7.42}}
            ),
            "Bewölkt · 7.4 °C",
        )
        self.assertEqual(
            eink_renderer.format_state(
                "climate.wohnzimmer",
                {"state": "heat", "attributes": {"current_temperature": 20.5, "temperature": 21.5}},
            ),
            "20.5 -> 21.5 °C",
        )

    def test_chart_key_and_end_to_end_render(self) -> None:
        now = time.time()
        view = {
            "title": "Testansicht",
            "cards": [
                {"type": "sensor", "graph": "line", "entity": "sensor.temp_a", "hours_to_show": 6},
                {
                    "type": "history-graph",
                    "hours_to_show": 48,
                    "entities": [{"entity": "sensor.temp_b", "name": "Büro"}],
                },
            ],
        }
        charts = eink_renderer.collect_view_chart_entities(view)
        self.assertEqual([c[0] for c in charts], ["sensor.temp_a", "chart_1"])
        self.assertEqual([c[1] for c in charts], [6, 48])

        renderer = eink_renderer.EinkDashboardRenderer()
        states = {
            "sensor.temp_a": {"state": "21.3", "attributes": {"unit_of_measurement": "°C", "friendly_name": "Wohnzimmer"}},
            "sensor.temp_b": {"state": "19.8", "attributes": {"unit_of_measurement": "°C", "friendly_name": "Büro"}},
        }
        history = {
            "sensor.temp_a": [(now - 3600, 20.8), (now, 21.3)],
            "sensor.temp_b": [(now - 7200, 19.2), (now, 19.8)],
        }

        with tempfile.TemporaryDirectory() as tmp:
            out_png = os.path.join(tmp, "out.png")
            hit_boxes = renderer.render_view(
                out_path=out_png,
                views=[view],
                view_idx=0,
                states=states,
                history_map=history,
                chart_hours_overrides={},
                telemetry={"batt": "80%", "fl": 4},
                last_action="Unit-Test",
                ha_sync_str="12:00:00",
            )
            self.assertTrue(os.path.exists(out_png))
            with Image.open(out_png) as im:
                self.assertEqual(im.size, (eink_renderer.WIDTH, eink_renderer.HEIGHT))
                self.assertEqual(im.mode, "L")

            chart_hits = [payload for kind, _rect, payload in hit_boxes if kind == "chart_hours"]
            self.assertEqual(chart_hits, [c[0] for c in charts])


class TestTouchDashboard(unittest.TestCase):
    """Tests for gesture classification, timeframe cycling, and cache pruning."""

    def test_gestures_and_cycle_hours(self) -> None:
        self.assertEqual(touch_dashboard.classify_gesture(600, 500, 460, 510), "swipe_left")
        self.assertEqual(touch_dashboard.classify_gesture(150, 500, 290, 495), "swipe_right")
        self.assertEqual(touch_dashboard.classify_gesture(300, 500, 315, 510), "tap")
        self.assertEqual(touch_dashboard.cycle_hours(6), 24)
        self.assertEqual(touch_dashboard.cycle_hours(24), 48)
        self.assertEqual(touch_dashboard.cycle_hours(48), 6)
        self.assertEqual(touch_dashboard.cycle_hours(12), 24)

    def test_history_cache_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.sh")
            log_path = os.path.join(tmp, "test.log")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(f'LOG_FILE="{log_path}"\n')

            app = touch_dashboard.TouchDashboardApp(cfg_path=cfg_path)
            now = 1000.0
            # Add expired entry + more than HISTORY_CACHE_MAX_ENTRIES fresh entries
            app.history_cache[(0, 24, ("sensor.expired",))] = (now - 120.0, {})
            total_fresh = touch_dashboard.HISTORY_CACHE_MAX_ENTRIES + 4
            for idx in range(total_fresh):
                app.history_cache[(0, 24, (f"sensor.s{idx}",))] = (now - 30.0 + idx, {})

            app._prune_history_cache(now)
            self.assertNotIn((0, 24, ("sensor.expired",)), app.history_cache)
            self.assertEqual(len(app.history_cache), touch_dashboard.HISTORY_CACHE_MAX_ENTRIES)
            # Oldest 4 fresh entries (idx 0..3) should be evicted; newest should remain
            self.assertNotIn((0, 24, ("sensor.s0",)), app.history_cache)
            self.assertIn((0, 24, (f"sensor.s{total_fresh - 1}",)), app.history_cache)
            for h in list(app.logger.handlers):
                h.close()
                app.logger.removeHandler(h)


if __name__ == "__main__":
    unittest.main()
