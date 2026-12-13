#!/usr/bin/env python3
"""Reusable Kindle Wi-Fi burst5_tsf scanner and guided point-capture module.

Designed for Qualcomm Atheros AR6003 (ath6kl_sdio / wpa_cli) on Kindle Paperwhite 2
and other Linux wpa_supplicant Kindles. Pure stdlib, zero external dependencies.
"""

from __future__ import annotations

import logging
import statistics
import subprocess
import threading
import time
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("ha_dashboard.wifi_scanner")

DEFAULT_BURST_COUNT = 5
DEFAULT_SCAN_WAIT_SEC = 0.75
DEFAULT_FRESH_MAX_AGE = 2
DEFAULT_SIMPLE_DURATION_SEC = 60.0
DEFAULT_STEP_COUNTDOWN_SEC = 4.0
DEFAULT_STEP_BURSTS = 2

ROTATION_STEPS_BASE: Tuple[str, ...] = ("0°", "90°", "180°", "270°")
ROTATION_STEP_UPRIGHT = "upright"


def to_int(val: Any) -> Optional[int]:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def fix_rssi(val: Any) -> Optional[int]:
    """Normalize ath6kl unsigned-byte wrapped RSSI (e.g. +158 -> -98 dBm)."""
    iv = to_int(val)
    if iv is None:
        return None
    if iv > 0:
        iv -= 256
    return iv if -110 <= iv <= -5 else None


def phys_key(bssid: str, freq: int = 0) -> str:
    """Group multi-SSID virtual BSSIDs on the same physical radio via (freq, mac[1..4])."""
    parts = str(bssid or "").strip().lower().split(":")
    if len(parts) == 6:
        try:
            octets = [int(p, 16) for p in parts]
            return f"{int(freq)}:{octets[1]:02x}:{octets[2]:02x}:{octets[3]:02x}:{octets[4]:02x}"
        except ValueError:
            pass
    return f"{int(freq)}:{str(bssid or '').strip().lower()}"


def parse_kv(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def aggregate_phys_vector(aps: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    """Collapse per-BSSID entries into a hit-weighted physical-AP median RSSI vector."""
    by_phys: Dict[str, List[float]] = defaultdict(list)
    for ap in aps:
        rssi = fix_rssi(ap.get("rssi"))
        if rssi is None:
            continue
        bssid = str(ap.get("bssid") or "").strip().lower()
        if not bssid:
            continue
        freq = to_int(ap.get("freq")) or 0
        hits = max(1, to_int(ap.get("hits")) or 1)
        by_phys[phys_key(bssid, freq)].extend([float(rssi)] * hits)
    return {k: round(statistics.median(vs), 1) for k, vs in by_phys.items() if vs}


def _default_cmd_runner(args: Sequence[str], stdin_text: Optional[str] = None, timeout: float = 4.0) -> str:
    try:
        if stdin_text is not None:
            proc = subprocess.Popen(
                list(args),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            out, _ = proc.communicate(stdin_text.encode("ascii", errors="ignore"), timeout=timeout)
            return out.decode("utf-8", errors="ignore")
        out = subprocess.check_output(list(args), stderr=subprocess.DEVNULL, timeout=timeout)
        return out.decode("utf-8", errors="ignore")
    except Exception:
        return ""


class WifiScanner:
    """Kindle wpa_cli burst5_tsf scanner and guided point-capture controller."""

    def __init__(
        self,
        iface: str = "wlan0",
        cmd_runner: Optional[Callable[..., str]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        time_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.iface = str(iface or "wlan0").strip() or "wlan0"
        self._run = cmd_runner or _default_cmd_runner
        self._sleep = sleep_fn or time.sleep
        self._now = time_fn or time.time

    def read_bss_entries(self) -> List[Dict[str, Any]]:
        """Query wpa_cli scan_results + batch 'bss <bssid>' to read fresh ages and TSF."""
        scan_raw = self._run(["wpa_cli", "-i", self.iface, "scan_results"], None, 4.0)
        bssids: List[str] = []
        for line in (scan_raw or "").splitlines()[1:]:
            parts = line.split("\t")
            if len(parts) >= 3:
                b = parts[0].strip().lower()
                if b and b not in bssids:
                    bssids.append(b)
        if not bssids:
            return []

        batch_in = "\n".join(f"bss {b}" for b in bssids) + "\nquit\n"
        txt = self._run(["wpa_cli", "-i", self.iface], batch_in, 5.0)
        if not txt:
            return []

        entries: List[Dict[str, str]] = []
        cur: Dict[str, str] = {}
        for raw in txt.splitlines():
            line = raw.strip()
            if line.startswith("> "):
                line = line[2:].strip()
            if line.startswith("id="):
                if "bssid" in cur:
                    entries.append(cur)
                cur = {}
            elif "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                if k in ("bssid", "freq", "level", "age", "tsf", "ssid"):
                    cur[k] = v.strip()
        if "bssid" in cur:
            entries.append(cur)

        cleaned: List[Dict[str, Any]] = []
        for e in entries:
            b = e.get("bssid", "").lower()
            raw_lvl = to_int(e.get("level"))
            rssi = fix_rssi(raw_lvl)
            age = to_int(e.get("age"))
            freq = to_int(e.get("freq")) or 0
            if not b or rssi is None or age is None:
                continue
            cleaned.append(
                {
                    "bssid": b,
                    "freq": freq,
                    "rssi": rssi,
                    "age": age,
                    "tsf": e.get("tsf", ""),
                }
            )
        return cleaned

    def _trigger_scan(self, scan_wait_sec: float) -> str:
        ret = (self._run(["wpa_cli", "-i", self.iface, "scan"], None, 3.0) or "").strip()
        if "BUSY" in ret:
            self._sleep(0.40)
            ret = (self._run(["wpa_cli", "-i", self.iface, "scan"], None, 3.0) or "").strip()
        if scan_wait_sec > 0:
            self._sleep(scan_wait_sec)
        return ret

    def scan_burst(
        self,
        burst_count: int = DEFAULT_BURST_COUNT,
        scan_wait_sec: float = DEFAULT_SCAN_WAIT_SEC,
        fresh_max_age: int = DEFAULT_FRESH_MAX_AGE,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Execute a burst5_tsf scan returning deduplicated fresh APs and connected router info."""
        t0 = self._now()
        burst_agg: Dict[str, Dict[str, Any]] = {}
        seen_tsf: Dict[str, str] = {}
        conn_rssis: List[int] = []
        linkspeed: Optional[int] = None

        for _ in range(max(1, int(burst_count))):
            if stop_event is not None and stop_event.is_set():
                break
            self._trigger_scan(scan_wait_sec)
            ents = self.read_bss_entries()
            for e in ents:
                if e["age"] > fresh_max_age:
                    continue
                b = e["bssid"]
                tsf = e.get("tsf", "")
                if tsf and seen_tsf.get(b) == tsf:
                    continue
                seen_tsf[b] = tsf
                if b not in burst_agg:
                    burst_agg[b] = {"bssid": b, "freq": e["freq"], "rssis": []}
                burst_agg[b]["rssis"].append(e["rssi"])

            sig = parse_kv(self._run(["wpa_cli", "-i", self.iface, "signal_poll"], None, 2.0))
            cr = fix_rssi(sig.get("RSSI"))
            if cr is not None:
                conn_rssis.append(cr)
            ls = to_int(sig.get("LINKSPEED"))
            if ls is not None:
                linkspeed = ls

        st = parse_kv(self._run(["wpa_cli", "-i", self.iface, "status"], None, 2.0))
        conn_bssid = st.get("bssid", "").strip().lower()
        conn_freq = to_int(st.get("freq")) or 0
        if conn_bssid and conn_freq == 0 and conn_bssid in burst_agg:
            conn_freq = int(burst_agg[conn_bssid]["freq"])
        conn_rssi = round(statistics.median(conn_rssis), 1) if conn_rssis else None

        aps: List[Dict[str, Any]] = []
        for item in burst_agg.values():
            vs = item["rssis"]
            aps.append(
                {
                    "bssid": item["bssid"],
                    "freq": item["freq"],
                    "rssi": round(statistics.median(vs), 1),
                    "hits": len(vs),
                }
            )
        aps.sort(key=lambda x: -x["rssi"])
        vec = aggregate_phys_vector(aps)
        conn_phys = phys_key(conn_bssid, conn_freq) if conn_bssid else ""
        if conn_phys and conn_rssi is not None and conn_phys not in vec:
            vec[conn_phys] = conn_rssi

        return {
            "mode": f"burst{int(burst_count)}_tsf",
            "ts": round(self._now(), 2),
            "dur_s": round(max(0.0, self._now() - t0), 2),
            "ap_count": len(vec),
            "vec": vec,
            "connected_phys": conn_phys,
            "connected_rssi": conn_rssi,
            "linkspeed": linkspeed,
        }

    @staticmethod
    def merge_vectors(vecs: Sequence[Dict[str, float]], min_frac: float = 0.35) -> Tuple[Dict[str, float], float]:
        """Compute median physical-AP vector and median within-capture dB spread."""
        if not vecs:
            return {}, 0.0
        kv: Dict[str, List[float]] = defaultdict(list)
        for v in vecs:
            for k, val in v.items():
                kv[k].append(float(val))
        need = max(1, int(len(vecs) * min_frac + 0.999))
        merged: Dict[str, float] = {}
        mads: List[float] = []
        for k, vs in kv.items():
            if len(vs) >= need:
                med = statistics.median(vs)
                merged[k] = round(med, 1)
                if len(vs) >= 2:
                    mads.append(statistics.median(abs(x - med) for x in vs))
        spread = round(statistics.median(mads) * 1.4826, 2) if mads else 0.0
        return merged, spread

    def capture_simple_point(
        self,
        duration_sec: float = DEFAULT_SIMPLE_DURATION_SEC,
        countdown_sec: float = DEFAULT_STEP_COUNTDOWN_SEC,
        burst_count: int = DEFAULT_BURST_COUNT,
        progress_cb: Optional[Callable[[str, int, int, int], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Capture a stationary single-pose point over up to duration_sec (default 60s)."""
        for rem in range(int(countdown_sec), 0, -1):
            if stop_event is not None and stop_event.is_set():
                return {"cancelled": True}
            if progress_cb:
                progress_cb("countdown", rem, int(duration_sec), 0)
            self._sleep(1.0)

        t_start = self._now()
        vecs: List[Dict[str, float]] = []
        conn_phys_counts: Dict[str, int] = defaultdict(int)
        conn_rssis: List[float] = []

        while True:
            if stop_event is not None and stop_event.is_set():
                break
            elapsed = self._now() - t_start
            if vecs and elapsed >= duration_sec:
                break
            rem_s = max(0, int(round(duration_sec - elapsed)))
            if progress_cb:
                progress_cb("scanning", rem_s, int(duration_sec), len(vecs))
            res = self.scan_burst(burst_count=burst_count, stop_event=stop_event)
            if res.get("vec"):
                vecs.append(res["vec"])
            if res.get("connected_phys"):
                conn_phys_counts[str(res["connected_phys"])] += 1
            if res.get("connected_rssi") is not None:
                conn_rssis.append(float(res["connected_rssi"]))
            if (self._now() - t_start) >= duration_sec:
                break

        if not vecs:
            return {"cancelled": True, "error": "no_scans"}

        med_vec, spread_db = self.merge_vectors(vecs)
        conn_phys = max(conn_phys_counts.items(), key=lambda kv: kv[1])[0] if conn_phys_counts else ""
        return {
            "cancelled": False,
            "mode": "simple",
            "vec": med_vec,
            "prototypes": [med_vec],
            "bursts": len(vecs),
            "within_spread_db": spread_db,
            "orientation_spread_db": 0.0,
            "counterphase_db": 0.0,
            "connected_phys": conn_phys,
            "connected_rssi": round(statistics.median(conn_rssis), 1) if conn_rssis else None,
            "ts": round(self._now(), 2),
        }

    def capture_rotation_step(
        self,
        step_label: str,
        bursts_per_step: int = DEFAULT_STEP_BURSTS,
        countdown_sec: float = DEFAULT_STEP_COUNTDOWN_SEC,
        burst_count: int = DEFAULT_BURST_COUNT,
        progress_cb: Optional[Callable[[str, int, int, int], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Run one walk-away countdown + undisturbed scan step (e.g. 0°, 90°, 180°, 270°, upright)."""
        for rem in range(int(countdown_sec), 0, -1):
            if stop_event is not None and stop_event.is_set():
                return {"cancelled": True, "step_label": step_label}
            if progress_cb:
                progress_cb("countdown", rem, bursts_per_step, 0)
            self._sleep(1.0)

        vecs: List[Dict[str, float]] = []
        conn_phys = ""
        conn_rssis: List[float] = []
        for idx in range(max(1, int(bursts_per_step))):
            if stop_event is not None and stop_event.is_set():
                return {"cancelled": True, "step_label": step_label}
            if progress_cb:
                progress_cb("scanning", bursts_per_step - idx, bursts_per_step, idx)
            res = self.scan_burst(burst_count=burst_count, stop_event=stop_event)
            if res.get("vec"):
                vecs.append(res["vec"])
            if res.get("connected_phys"):
                conn_phys = str(res["connected_phys"])
            if res.get("connected_rssi") is not None:
                conn_rssis.append(float(res["connected_rssi"]))

        if not vecs:
            return {"cancelled": True, "step_label": step_label, "error": "no_scans"}
        med_vec, spread_db = self.merge_vectors(vecs, min_frac=0.5)
        return {
            "cancelled": False,
            "step_label": step_label,
            "vec": med_vec,
            "bursts": len(vecs),
            "within_spread_db": spread_db,
            "connected_phys": conn_phys,
            "connected_rssi": round(statistics.median(conn_rssis), 1) if conn_rssis else None,
        }

    @classmethod
    def finalize_rotation_steps(cls, steps: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Combine 4x 90-degree (+ optional upright) step captures into one multi-angle point."""
        valid = [s for s in steps if s and not s.get("cancelled") and s.get("vec")]
        if not valid:
            return {"cancelled": True, "error": "no_steps"}

        step_vecs = [s["vec"] for s in valid]
        med_vec, orient_spread = cls.merge_vectors(step_vecs, min_frac=0.25)

        # Measure peak single-AP swing across orientations (device backplate/hand characteristic)
        swings: List[float] = []
        all_keys = {k for v in step_vecs for k in v}
        for k in all_keys:
            vals = [v[k] for v in step_vecs if k in v]
            if len(vals) >= 2:
                swings.append(max(vals) - min(vals))
        counterphase_db = round(max(swings), 1) if swings else 0.0

        has_upright = any(str(s.get("step_label", "")).lower() == ROTATION_STEP_UPRIGHT for s in valid)
        conn_phys_counts: Dict[str, int] = defaultdict(int)
        conn_rssis: List[float] = []
        within_vals: List[float] = []
        total_bursts = 0
        for s in valid:
            total_bursts += int(s.get("bursts") or 1)
            if s.get("connected_phys"):
                conn_phys_counts[str(s["connected_phys"])] += 1
            if s.get("connected_rssi") is not None:
                conn_rssis.append(float(s["connected_rssi"]))
            if s.get("within_spread_db") is not None:
                within_vals.append(float(s["within_spread_db"]))

        conn_phys = max(conn_phys_counts.items(), key=lambda kv: kv[1])[0] if conn_phys_counts else ""
        return {
            "cancelled": False,
            "mode": "rotation_90_upright" if has_upright else "rotation_90",
            "vec": med_vec,
            "prototypes": step_vecs,
            "step_labels": [str(s.get("step_label", "")) for s in valid],
            "bursts": total_bursts,
            "within_spread_db": round(statistics.median(within_vals), 2) if within_vals else 0.0,
            "orientation_spread_db": orient_spread,
            "counterphase_db": counterphase_db,
            "connected_phys": conn_phys,
            "connected_rssi": round(statistics.median(conn_rssis), 1) if conn_rssis else None,
            "ts": round(time.time(), 2),
        }
