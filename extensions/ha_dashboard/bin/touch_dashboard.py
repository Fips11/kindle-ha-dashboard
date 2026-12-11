#!/usr/bin/env python3
"""Interactive Multi-Page Home Assistant Touch-Dashboard for Kindle PW2."""

from __future__ import annotations

import argparse
import os
import select
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import libevdev  # type: ignore[import-not-found]
except ImportError:  # Allows importing logic in offline unit tests on non-Linux hosts
    libevdev = None

from PIL import Image

BIN_DIR = os.path.dirname(os.path.abspath(__file__))
if BIN_DIR not in sys.path:
    sys.path.insert(0, BIN_DIR)

import common  # noqa: E402
import eink_renderer  # noqa: E402
import ha_client  # noqa: E402

WIDTH = eink_renderer.WIDTH
HEIGHT = eink_renderer.HEIGHT
FBINK = "/mnt/us/usbnet/bin/fbink"
INPUT_DEV = "/dev/input/event1"
PID_FILE = "/tmp/ha_dashboard_touch.pid"
OUT_PNG = "/tmp/ha_dashboard_touch.png"

HISTORY_CACHE_TTL = 60.0
HISTORY_CACHE_MAX_ENTRIES = 16


def get_frontlight() -> int:
    """Read current frontlight intensity (0..24)."""
    val = common.run_cmd(["lipc-get-prop", "com.lab126.powerd", "flIntensity"])
    try:
        return int(val)
    except Exception:
        return 0


def set_frontlight(level: int) -> int:
    """Set Kindle frontlight intensity clamped to 0..24."""
    clamped = max(0, min(24, int(level)))
    subprocess.call(
        ["lipc-set-prop", "-i", "com.lab126.powerd", "flIntensity", str(clamped)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return clamped


def classify_gesture(down_x: int, down_y: int, cur_x: int, cur_y: int) -> str:
    """Classify a finger press-release into swipe_left, swipe_right, or tap."""
    dx = cur_x - down_x
    dy = cur_y - down_y
    if dx <= -90 and abs(dx) > abs(dy) * 1.3:
        return "swipe_left"
    if dx >= 90 and abs(dx) > abs(dy) * 1.3:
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
        self.cfg = common.parse_config(cfg_path)
        max_bytes = int(self.cfg.get("LOG_MAX_BYTES", common.DEFAULT_LOG_MAX_BYTES) or common.DEFAULT_LOG_MAX_BYTES)
        self.logger = common.setup_logging(
            "ha_dashboard",
            log_file=self.cfg.get("LOG_FILE") or common.DEFAULT_LOG_FILE,
            max_bytes=max_bytes,
        )
        self.renderer = eink_renderer.EinkDashboardRenderer()
        self.views: List[Dict[str, Any]] = []
        self.view_idx = 0
        self.states: Dict[str, Dict[str, Any]] = {}
        self.history_cache: Dict[Tuple[int, int, Tuple[str, ...]], Tuple[float, Dict[str, List[Tuple[float, float]]]]] = {}
        self.chart_hours: Dict[str, int] = {}
        self.hit_boxes: List[eink_renderer.HitBox] = []
        self.last_action = "Bereit — Wischen oder Tippen"
        self.ha_sync_str = "--:--:--"
        self.partial_count = 0
        self.running = True
        self.paused_ui = False
        self.grabbed_dev: Any = None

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

    def load_data(self, force_config: bool = False, force_history: bool = False) -> None:
        """Fetch Lovelace views, entity states, and chart history for current view."""
        base_url = self.cfg["HA_URL"]
        token = self.cfg["HA_TOKEN"]
        dash_path = self.cfg["HA_DASHBOARD_PATH"]

        if force_config or not self.views:
            try:
                lovelace = ha_client.fetch_lovelace_config(base_url, token, url_path=dash_path)
                views = (lovelace or {}).get("views") or []
                if views:
                    self.views = views
            except Exception as exc:
                self.logger.warning("Dashboard-Ladefehler: %s", exc)
                self.last_action = f"Dashboard-Ladefehler: {type(exc).__name__}"

        if not self.views:
            self.views = [{"title": "Offline", "cards": [{"type": "heading", "heading": "Kein HA-Dashboard geladen"}]}]

        self.view_idx = max(0, min(self.view_idx, len(self.views) - 1))

        try:
            self.states = ha_client.fetch_states(base_url, token)
            self.ha_sync_str = time.strftime("%H:%M:%S")
        except Exception as exc:
            self.logger.warning("HA-States Fehler: %s", exc)
            self.last_action = f"HA-States Fehler: {type(exc).__name__}"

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
                self.logger.warning("History-Abruf fehlgeschlagen (%sh, %d Entitäten): %s", h, len(uniq), exc)
                if cached:
                    merged.update(cached[1])
        return merged

    def render_current(self, out_path: str = OUT_PNG, flash: bool = False) -> None:
        """Render active view to PNG and display on /dev/fb0 via USBNet FBInk."""
        hist_map = self.load_view_history(force=False)
        telemetry = {
            "batt": common.run_cmd(["gasgauge-info", "-c"]) or "?",
            "fl": get_frontlight(),
        }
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
        )

        if not flash:
            self.partial_count += 1
            if self.partial_count >= 10:
                flash = True
                self.partial_count = 0
        else:
            self.partial_count = 0

        cmd = [FBINK, "-q"]
        if flash:
            cmd.extend(["-c", "-f"])
        cmd.extend(["-g", f"file={out_path},halign=CENTER,valign=CENTER"])
        rc = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if rc != 0:
            self.logger.warning("FBInk-Aufruf beendete mit rc=%s", rc)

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
        kind = classify_gesture(down_x, down_y, cur_x, cur_y)
        num_views = max(1, len(self.views))

        if kind == "swipe_left":
            self.view_idx = (self.view_idx + 1) % num_views
            v_title = self.views[self.view_idx].get("title", f"Seite {self.view_idx + 1}")
            self.last_action = f"Wisch -> {v_title}"
            return (True, False)

        if kind == "swipe_right":
            self.view_idx = (self.view_idx - 1) % num_views
            v_title = self.views[self.view_idx].get("title", f"Seite {self.view_idx + 1}")
            self.last_action = f"Wisch -> {v_title}"
            return (True, False)

        hit = self.hit_test(cur_x, cur_y)
        if not hit:
            return (False, False)

        action, _, payload = hit

        if action == "tab":
            self.view_idx = int(payload)
            v_title = self.views[self.view_idx].get("title", f"Seite {self.view_idx + 1}")
            self.last_action = f"Tab: {v_title}"
            return (True, False)

        if action == "prev":
            self.view_idx = (self.view_idx - 1) % num_views
            self.last_action = f"Seite {self.view_idx + 1}/{num_views}"
            return (True, False)

        if action == "next":
            self.view_idx = (self.view_idx + 1) % num_views
            self.last_action = f"Seite {self.view_idx + 1}/{num_views}"
            return (True, False)

        if action == "refresh":
            self.history_cache.clear()
            self.load_data(force_config=True, force_history=True)
            self.last_action = "Dashboard, Zustände & Verlauf aktualisiert"
            return (True, True)

        if action == "fl_minus":
            cur = get_frontlight()
            nv = set_frontlight(cur - 3)
            self.last_action = f"Frontlight: {cur} -> {nv}/24"
            return (True, False)

        if action == "fl_plus":
            cur = get_frontlight()
            nv = set_frontlight(cur + 3)
            self.last_action = f"Frontlight: {cur} -> {nv}/24"
            return (True, False)

        if action == "exit":
            self.last_action = "Beende Dashboard..."
            self.running = False
            return (False, False)

        if action == "chart_hours":
            chart_key = str(payload)
            cur_h = self.chart_hours.get(chart_key, self._default_chart_hours(chart_key))
            new_h = cycle_hours(cur_h)
            self.chart_hours[chart_key] = new_h
            self.load_view_history(force=True)
            self.last_action = f"Diagramm '{chart_key}': Zeitraum {new_h}h"
            return (True, False)

        if action == "entity_toggle":
            eid = str(payload)
            domain = eid.split(".", 1)[0]
            if domain == "climate":
                st = self.states.get(eid) or {}
                attrs = st.get("attributes") or {}
                self.last_action = (
                    f"Heizung: Ist {attrs.get('current_temperature', '?')} °C / "
                    f"Soll {attrs.get('temperature', '?')} °C"
                )
                return (True, False)

            service = "turn_on" if domain in ("scene", "script", "automation") else "toggle"
            try:
                ha_client.call_service(self.cfg["HA_URL"], self.cfg["HA_TOKEN"], domain, service, eid)
                time.sleep(0.35)
                self.states = ha_client.fetch_states(self.cfg["HA_URL"], self.cfg["HA_TOKEN"])
                self.ha_sync_str = time.strftime("%H:%M:%S")
                new_st = eink_renderer.format_state(eid, self.states.get(eid))
                friendly = ((self.states.get(eid) or {}).get("attributes") or {}).get("friendly_name") or eid
                self.last_action = f"{friendly}: {new_st}"
            except Exception as exc:
                self.logger.warning("Schaltfehler bei %s: %s", eid, exc)
                self.last_action = f"Schaltfehler ({eid}): {type(exc).__name__}"
            return (True, False)

        return (False, False)

    def acquire_ui(self, dev: Any) -> None:
        """Acquire preventScreenSaver, EVIOCGRAB, and pause awesome/pillow if grab succeeded."""
        subprocess.call(
            ["lipc-set-prop", "-i", "com.lab126.powerd", "preventScreenSaver", "1"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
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
            self.logger.warning("EVIOCGRAB nicht erhalten (laeuft ohne Pause von awesome): %s", exc)
            self.grabbed_dev = None
            self.paused_ui = False

    def release_ui(self) -> None:
        """Always release EVIOCGRAB, restore preventScreenSaver=0 and resume awesome/pillow."""
        if self.grabbed_dev is not None:
            try:
                self.grabbed_dev.ungrab()
            except Exception as exc:
                self.logger.debug("ungrab fehlgeschlagen: %s", exc)
            self.grabbed_dev = None

        if self.paused_ui:
            subprocess.call(["killall", "-CONT", "awesome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.call(
                ["lipc-set-prop", "com.lab126.pillow", "disableEnablePillow", "enable"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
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
            self.logger.debug("Konnte PID-Datei nicht entfernen: %s", exc)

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
            self.last_action = f"Self-Test Ansicht {idx + 1}/{len(self.views)}"
            self.render_current(out_path=page_path, flash=(idx == 0))
            with Image.open(page_path) as im:
                ok = (im.size == (WIDTH, HEIGHT)) and (im.mode == "L")
                results.append((f"render_view_{idx}", ok, f"{page_path} {im.size} {im.mode}"))

        results.append(("history_points", hist_total > 0, f"points={hist_total}"))

        self.view_idx = 0
        self.last_action = "Bereit — Wischen oder Tippen"
        self.render_current(out_path=OUT_PNG, flash=True)

        for name, ok, detail in results:
            print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
        return 0 if all(r[1] for r in results) else 1

    def run_loop(self) -> None:
        """Main blocking event loop handling swipe, tap, and periodic HA refresh."""
        if libevdev is None:
            raise RuntimeError("libevdev ist auf diesem System nicht verfügbar")

        try:
            refresh_sec = max(30, int(self.cfg.get("REFRESH_INTERVAL_SEC", "300")))
        except Exception:
            refresh_sec = 300

        with open(PID_FILE, "w", encoding="utf-8") as pf:
            pf.write(str(os.getpid()))

        def stop_handler(_signum: int, _frame: Any) -> None:
            self.running = False

        signal.signal(signal.SIGTERM, stop_handler)
        signal.signal(signal.SIGINT, stop_handler)

        self.logger.info("Touch-Dashboard gestartet (PID=%s, Intervall=%ss)", os.getpid(), refresh_sec)
        self.load_data(force_config=True, force_history=True)

        fd = open(INPUT_DEV, "rb")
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
            last_action_ts = 0.0
            last_refresh_ts = time.time()

            while self.running:
                timeout = max(1.0, refresh_sec - (time.time() - last_refresh_ts))
                rlist, _, _ = select.select([fd], [], [], timeout)
                if not self.running:
                    break

                if not rlist:
                    self.load_data(force_config=False, force_history=True)
                    self.render_current(flash=False)
                    last_refresh_ts = time.time()
                    continue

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
                        elif ev.matches(libevdev.EV_KEY.BTN_TOUCH):
                            btn_touch = ev.value
                        elif ev.matches(libevdev.EV_SYN.SYN_REPORT):
                            s0 = slots.get(0, {})
                            if cur_slot == 0 and down_x is None and s0.get("x") is not None:
                                down_x = s0["x"]
                            if cur_slot == 0 and down_y is None and s0.get("y") is not None:
                                down_y = s0["y"]

                            released = (s0.get("tid") == -1) or (btn_touch == 0)
                            if released and s0.get("x") is not None and s0.get("y") is not None:
                                now = time.time()
                                cx = max(0, min(WIDTH - 1, int(s0["x"])))
                                cy = max(0, min(HEIGHT - 1, int(s0["y"])))
                                dx0 = max(0, min(WIDTH - 1, int(down_x if down_x is not None else cx)))
                                dy0 = max(0, min(HEIGHT - 1, int(down_y if down_y is not None else cy)))

                                if (now - last_action_ts) >= 0.30:
                                    last_action_ts = now
                                    redraw, flash = self.handle_gesture(dx0, dy0, cx, cy)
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
                    self.logger.debug("Input-Events verworfen (EventsDroppedException)")
        finally:
            self.release_ui()
            try:
                fd.close()
            except Exception:
                pass
            self.logger.info("Touch-Dashboard beendet")


def main() -> None:
    parser = argparse.ArgumentParser(description="Kindle PW2 Interactive HA Touch Dashboard")
    parser.add_argument("--render-only", action="store_true", help="Fetch HA data, render view 0, and exit")
    parser.add_argument("--self-test", action="store_true", help="Run automated HA sync, swipe, and render self-test")
    args = parser.parse_args()

    app = TouchDashboardApp()
    if args.self_test:
        sys.exit(app.run_self_test())
    if args.render_only:
        app.load_data(force_config=True, force_history=True)
        app.render_current(flash=True)
        print(f"Rendered view 0 to {OUT_PNG}")
        sys.exit(0)
    app.run_loop()


if __name__ == "__main__":
    main()
