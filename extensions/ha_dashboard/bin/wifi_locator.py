#!/usr/bin/env python3
"""On-device 3D metric Wi-Fi positioning module for Kindle PW2 (Router = 0,0,0).

Implements the benchmark-verified Hybrid algorithm:
  - Huber + Soft-Missing distance metric (floor=-92 dBm, delta=7.0 dB)
  - Direct full-dimensional RF anchor solver with floor-plan axis alignment (x=0 / y=0)
  - Hybrid 3D Ridge Affine + Auto-Sigma Full-RF RBF Residual Warp
  - Multi-prototype matching for 4x 90-degree (+ optional upright) captures
  - Learned Kindle orientation characteristic (improves uncertainty & weighting of simple points)
  - Zero-calibration default path-loss fallback on fresh install (saves & outputs uncalibrated x,y,z)
"""

from __future__ import annotations

import json
import logging
import math
import os
import statistics
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple

import common

logger = logging.getLogger("ha_dashboard.wifi_locator")

WIFI_POINTS_FILE = os.path.join(common.EXT_DIR, "wifi_points.json")
WIFI_TRACKING_LOG = "/tmp/wifi_tracking.jsonl"
MAX_TRACKING_LOG_BYTES = 262144

TRACKING_INTERVALS_SEC: Tuple[int, ...] = (15, 30, 60, 300, 900, 1800, 3600)
AXIS_LOCKS: Tuple[str, ...] = ("none", "+x", "-x", "+y", "-y")
POINT_MODES: Tuple[str, ...] = ("simple", "rotation_90", "rotation_90_upright")


def validate_tracking_interval(sec: Any) -> int:
    try:
        val = int(sec)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid Wi-Fi tracking interval: {sec}") from exc
    if val < 15 or val > 3600:
        raise ValueError(f"Wi-Fi tracking interval must be between 15 and 3600 s (got {val})")
    return val


def validate_axis_lock(axis: Any) -> str:
    clean = str(axis or "none").strip().lower()
    if clean in ("", "none", "off"):
        return "none"
    if clean in ("+x", "x", "x+", "y=0", "+y=0"):
        return "+x"
    if clean in ("-x", "x-"):
        return "-x"
    if clean in ("+y", "y", "y+", "x=0", "+x=0"):
        return "+y"
    if clean in ("-y", "y-"):
        return "-y"
    raise ValueError(f"Invalid axis_lock '{axis}' (allowed: none, +x, -x, +y, -y)")


def dist_huber_softmiss(
    v1: Dict[str, float],
    v2: Dict[str, float],
    stable_aps: Optional[set] = None,
    floor: float = -92.0,
    delta: float = 7.0,
) -> float:
    """Robust Huber + soft-missing weighted RF distance tuned for burst5_tsf scans."""
    if stable_aps is not None:
        k1 = {k: v for k, v in v1.items() if k in stable_aps}
        k2 = {k: v for k, v in v2.items() if k in stable_aps}
    else:
        k1, k2 = v1, v2
    keys = set(k1) | set(k2)
    if not keys:
        return 0.0
    loss_sum, w_sum = 0.0, 0.0
    for k in keys:
        in1, in2 = k in k1, k in k2
        a = float(k1.get(k, floor))
        b = float(k2.get(k, floor))
        w = max(0.30, min(1.0, (max(a, b) - floor) / 30.0))
        if in1 and in2:
            d = min(20.0, abs(a - b))
        else:
            present = a if in1 else b
            miss_scale = max(0.25, min(1.0, (present - (floor + 3.0)) / 14.0))
            w *= miss_scale
            d = min(16.0, max(0.0, present - floor))
        h_loss = (d * d) if d <= delta else (2.0 * delta * d - delta * delta)
        loss_sum += w * h_loss
        w_sum += w
    return math.sqrt(loss_sum / (w_sum or 1.0))


def _solve_linear(A: List[List[float]], b: List[float]) -> List[float]:
    m = len(b)
    if m == 0:
        return []
    M = [A[i][:] + [b[i]] for i in range(m)]
    for col in range(m):
        piv = max(range(col, m), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        if abs(M[col][col]) < 1e-10:
            return [0.0] * m
        for r in range(col + 1, m):
            f = M[r][col] / M[col][col]
            for c in range(col, m + 1):
                M[r][c] -= f * M[col][c]
    x = [0.0] * m
    for r in range(m - 1, -1, -1):
        x[r] = (M[r][m] - sum(M[r][c] * x[c] for c in range(r + 1, m))) / M[r][r]
    return x


def _power_iter(mat: List[List[float]], seed: float = 1.0, iters: int = 32) -> Tuple[List[float], float]:
    m = len(mat)
    v = [math.sin((i + 1.0) * seed + 0.7) for i in range(m)]
    nv = math.sqrt(sum(x * x for x in v)) or 1.0
    v = [x / nv for x in v]
    for _ in range(iters):
        w = [sum(mat[i][j] * v[j] for j in range(m)) for i in range(m)]
        nm = math.sqrt(sum(x * x for x in w)) or 1.0
        v = [x / nm for x in w]
    lam = sum(v[i] * sum(mat[i][j] * v[j] for j in range(m)) for i in range(m))
    return v, max(0.0, lam)


def _mds_3d_from_dist_matrix(D: List[List[float]]) -> List[Tuple[float, float, float]]:
    m = len(D)
    if m <= 1:
        return [(0.0, 0.0, 0.0)] * m
    D2 = [[D[i][j] ** 2 for j in range(m)] for i in range(m)]
    row_m = [sum(r) / m for r in D2]
    tot_m = sum(row_m) / m
    B = [[-0.5 * (D2[i][j] - row_m[i] - row_m[j] + tot_m) for j in range(m)] for i in range(m)]

    vecs: List[List[float]] = []
    lams: List[float] = []
    Bm = [r[:] for r in B]
    for seed in (1.0, 1.7, 2.3):
        v, l = _power_iter(Bm, seed=seed)
        if v[0] > 0:
            v = [-x for x in v]
        vecs.append(v)
        lams.append(l)
        Bm = [[Bm[i][j] - l * v[i] * v[j] for j in range(m)] for i in range(m)]

    scales = [math.sqrt(l) if l > 1e-9 else 0.0 for l in lams]
    return [
        (round(vecs[0][i] * scales[0], 4), round(vecs[1][i] * scales[1], 4), round(vecs[2][i] * scales[2], 4))
        for i in range(m)
    ]


def estimate_pathloss_distance(rssi: Optional[float], rssi_1m: float = -40.0, path_n: float = 2.8) -> float:
    """Default indoor log-distance path-loss estimate (meters) when uncalibrated."""
    if rssi is None:
        return 3.0
    d = 10.0 ** ((rssi_1m - float(rssi)) / (10.0 * max(1.5, path_n)))
    return round(max(0.2, min(25.0, d)), 2)


class WifiLocator:
    """On-device 3D metric locator (Router = 0,0,0; floor-plan x=0/y=0 alignment)."""

    def __init__(
        self,
        points_file: str = WIFI_POINTS_FILE,
        raw_log_file: str = WIFI_TRACKING_LOG,
    ) -> None:
        self.points_file = points_file
        self.raw_log_file = raw_log_file
        self.points: Dict[str, Dict[str, Any]] = {}
        self.links: List[Dict[str, Any]] = []  # [{"a": "pt_001", "b": "pt_002", "meters": 3.3}]
        self.router_phys_key: str = ""
        self.device_char: Dict[str, float] = {
            "typical_swing_db": 10.0,
            "orient_spread_db": 2.2,
            "unrotated_penalty_m": 0.65,
            "rotation_samples": 0,
        }
        self.revision: int = 0
        self.last_fix: Optional[Dict[str, Any]] = None
        self._recent_vecs: List[Dict[str, float]] = []
        self._last_scan_ts: float = 0.0
        self._model: Dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        """Load persisted calibration points and rebuild 3D model."""
        if self.points_file and os.path.exists(self.points_file):
            try:
                with open(self.points_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    raw_pts = data.get("points", {})
                    if isinstance(raw_pts, dict):
                        self.points = raw_pts
                    raw_links = data.get("links", [])
                    if isinstance(raw_links, list):
                        self.links = [
                            {"a": str(l["a"]), "b": str(l["b"]), "meters": round(float(l["meters"]), 3)}
                            for l in raw_links
                            if isinstance(l, dict) and l.get("a") and l.get("b") and float(l.get("meters") or 0) > 0
                        ]
                    self.router_phys_key = str(data.get("router_phys_key") or "")
                    self.revision = int(data.get("revision") or 0)
                    dc = data.get("device_char")
                    if isinstance(dc, dict):
                        self.device_char.update(dc)
            except Exception as exc:
                logger.warning("Failed to load %s: %s", self.points_file, exc)
        self._recompute_device_char()
        self._rebuild_model()

    def save(self) -> None:
        """Persist points and learned device characteristics atomically."""
        if not self.points_file:
            return
        payload = {
            "revision": self.revision,
            "router_phys_key": self.router_phys_key,
            "device_char": self.device_char,
            "points": self.points,
            "links": self.links,
        }
        try:
            common.atomic_write_text(self.points_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        except Exception as exc:
            logger.warning("Failed to save %s: %s", self.points_file, exc)

    def _append_raw_log(self, record: Dict[str, Any]) -> None:
        """Append compact JSONL measurement record to RAM log (size-bounded)."""
        if not self.raw_log_file:
            return
        try:
            if os.path.exists(self.raw_log_file) and os.path.getsize(self.raw_log_file) > MAX_TRACKING_LOG_BYTES:
                with open(self.raw_log_file, "r", encoding="utf-8", errors="ignore") as fh:
                    tail = fh.readlines()[-200:]
                common.atomic_write_text(self.raw_log_file, "".join(tail))
            with open(self.raw_log_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _next_point_id(self) -> str:
        used = set(self.points.keys())
        idx = 1
        while f"pt_{idx:03d}" in used:
            idx += 1
        return f"pt_{idx:03d}"

    def _recompute_device_char(self) -> None:
        """Derive global Kindle orientation characteristics from all rotation_90* points."""
        swings: List[float] = []
        spreads: List[float] = []
        for pt in self.points.values():
            if str(pt.get("mode", "")).startswith("rotation_90"):
                sw = float(pt.get("counterphase_db") or 0.0)
                sp = float(pt.get("orientation_spread_db") or 0.0)
                if sw > 0:
                    swings.append(sw)
                if sp > 0:
                    spreads.append(sp)
        if swings:
            med_sw = round(statistics.median(swings), 1)
            med_sp = round(statistics.median(spreads), 2) if spreads else 2.0
            # Translate unrotated directional spread into honest meter penalty
            s0 = float(self._model.get("s0") or 0.48)
            pen_m = round(max(0.35, min(1.8, med_sp * s0 * 0.75)), 2)
            self.device_char = {
                "typical_swing_db": med_sw,
                "orient_spread_db": med_sp,
                "unrotated_penalty_m": pen_m,
                "rotation_samples": len(swings),
            }
        else:
            self.device_char = {
                "typical_swing_db": 10.0,
                "orient_spread_db": 2.2,
                "unrotated_penalty_m": 0.65,
                "rotation_samples": 0,
            }

    @staticmethod
    def dist_to_point(vec: Dict[str, float], pt: Dict[str, Any], stable_aps: Optional[set] = None) -> float:
        """Multi-prototype distance: matches best orientation prototype + blended median."""
        protos = pt.get("prototypes") or []
        if not protos:
            pvec = pt.get("vec") or {}
            return dist_huber_softmiss(vec, pvec, stable_aps) if pvec else 99.0
        ds = sorted(dist_huber_softmiss(vec, p, stable_aps) for p in protos if isinstance(p, dict) and p)
        if not ds:
            return 99.0
        if len(ds) == 1:
            return ds[0]
        return 0.75 * ds[0] + 0.25 * ds[1]

    def add_point(
        self,
        capture: Dict[str, Any],
        name: str = "",
        axis_lock: str = "none",
        is_router: bool = False,
        x: Optional[float] = None,
        y: Optional[float] = None,
        z: Optional[float] = None,
        distance_m: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Store a captured calibration point and immediately rebuild the 3D model."""
        if not isinstance(capture, dict) or not capture.get("vec"):
            raise ValueError("Capture payload must contain a non-empty AP vector")
        pid = self._next_point_id()
        clean_axis = validate_axis_lock(axis_lock)
        mode = str(capture.get("mode") or "simple")
        if mode not in POINT_MODES:
            mode = "simple"
        clean_name = str(name or "").strip() or (
            "Router (0,0,0)" if is_router else f"Punkt {len(self.points) + 1}"
        )

        # If router flag set, pin to exact origin (0, 0, 0) and clear previous router flag
        if is_router:
            for other in self.points.values():
                other["is_router"] = False
            x, y, z = 0.0, 0.0, 0.0
            clean_axis = "none"
            if capture.get("connected_phys"):
                self.router_phys_key = str(capture["connected_phys"])
        elif not self.router_phys_key and capture.get("connected_phys"):
            self.router_phys_key = str(capture["connected_phys"])

        # Derive explicit x/y from axis_lock + distance_m when provided
        if distance_m is not None and float(distance_m) > 0 and clean_axis != "none":
            dm = round(float(distance_m), 3)
            if clean_axis == "+x":
                x, y = dm, 0.0
            elif clean_axis == "-x":
                x, y = -dm, 0.0
            elif clean_axis == "+y":
                x, y = 0.0, dm
            elif clean_axis == "-y":
                x, y = 0.0, -dm

        pt = {
            "id": pid,
            "name": clean_name[:48],
            "mode": mode,
            "axis_lock": clean_axis,
            "is_router": bool(is_router),
            "x": round(float(x), 3) if x is not None else None,
            "y": round(float(y), 3) if y is not None else None,
            "z": round(float(z), 3) if z is not None else None,
            "distance_m": round(float(distance_m), 3) if (distance_m is not None and float(distance_m) > 0) else None,
            "vec": dict(capture["vec"]),
            "prototypes": [dict(p) for p in (capture.get("prototypes") or [capture["vec"]]) if isinstance(p, dict) and p],
            "bursts": int(capture.get("bursts") or 1),
            "within_spread_db": float(capture.get("within_spread_db") or 0.0),
            "orientation_spread_db": float(capture.get("orientation_spread_db") or 0.0),
            "counterphase_db": float(capture.get("counterphase_db") or 0.0),
            "connected_phys": str(capture.get("connected_phys") or ""),
            "connected_rssi": capture.get("connected_rssi"),
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.points[pid] = pt
        self.revision += 1
        self._recompute_device_char()
        self._rebuild_model()
        self.save()
        return self.summarize_point(pt)

    def update_point(
        self,
        point_id: str,
        name: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
        z: Optional[float] = None,
        distance_m: Optional[float] = None,
        axis_lock: Optional[str] = None,
        is_router: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update name, coordinates, distance, or axis alignment of a stored point."""
        pid = str(point_id or "").strip()
        if pid not in self.points:
            raise KeyError(f"Unknown Wi-Fi point_id: {pid}")
        pt = self.points[pid]
        if name is not None and str(name).strip():
            pt["name"] = str(name).strip()[:48]
        if axis_lock is not None:
            pt["axis_lock"] = validate_axis_lock(axis_lock)
        if is_router is not None:
            if bool(is_router):
                for other in self.points.values():
                    other["is_router"] = False
                pt["is_router"] = True
                pt["x"], pt["y"], pt["z"] = 0.0, 0.0, 0.0
                pt["axis_lock"] = "none"
                if pt.get("connected_phys"):
                    self.router_phys_key = str(pt["connected_phys"])
            else:
                pt["is_router"] = False
        if not pt.get("is_router"):
            if x is not None:
                pt["x"] = round(float(x), 3)
            if y is not None:
                pt["y"] = round(float(y), 3)
            if z is not None:
                pt["z"] = round(float(z), 3)
            if distance_m is not None:
                dm = float(distance_m)
                pt["distance_m"] = round(dm, 3) if dm > 0 else None
                if dm > 0 and pt.get("axis_lock") in ("+x", "-x", "+y", "-y"):
                    ax = pt["axis_lock"]
                    if ax == "+x":
                        pt["x"], pt["y"] = round(dm, 3), 0.0
                    elif ax == "-x":
                        pt["x"], pt["y"] = round(-dm, 3), 0.0
                    elif ax == "+y":
                        pt["x"], pt["y"] = 0.0, round(dm, 3)
                    elif ax == "-y":
                        pt["x"], pt["y"] = 0.0, round(-dm, 3)
        pt["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.revision += 1
        self._recompute_device_char()
        self._rebuild_model()
        self.save()
        return self.summarize_point(pt)

    def delete_point(self, point_id: str) -> bool:
        """Delete a stored point and rebuild calibration immediately."""
        pid = str(point_id or "").strip()
        if pid not in self.points:
            return False
        del self.points[pid]
        self.links = [l for l in self.links if l.get("a") != pid and l.get("b") != pid]
        self.revision += 1
        self._recompute_device_char()
        self._rebuild_model()
        self.save()
        return True

    def set_link(self, a_id: str, b_id: str, meters: float) -> Dict[str, Any]:
        """Add or update a measured pairwise 3D distance (meters) between two points."""
        a = str(a_id or "").strip()
        b = str(b_id or "").strip()
        dm = round(float(meters), 3)
        if not a or not b or a == b or a not in self.points or b not in self.points:
            raise ValueError(f"Invalid link endpoints: {a} <-> {b}")
        if dm <= 0 or dm > 100.0:
            raise ValueError(f"Invalid link distance: {dm}")
        self.links = [l for l in self.links if {l["a"], l["b"]} != {a, b}]
        entry = {"a": a, "b": b, "meters": dm}
        self.links.append(entry)
        # If one endpoint is router and the other has an axis_lock, also set exact axis coordinate
        for r_cand, o_cand in ((a, b), (b, a)):
            if self.points[r_cand].get("is_router"):
                other = self.points[o_cand]
                ax = other.get("axis_lock", "none")
                other["distance_m"] = dm
                if ax == "+x":
                    other["x"], other["y"] = dm, 0.0
                elif ax == "-x":
                    other["x"], other["y"] = -dm, 0.0
                elif ax == "+y":
                    other["x"], other["y"] = 0.0, dm
                elif ax == "-y":
                    other["x"], other["y"] = 0.0, -dm
        self.revision += 1
        self._rebuild_model()
        self.save()
        return entry

    def delete_link(self, a_id: str, b_id: str) -> bool:
        a, b = str(a_id or "").strip(), str(b_id or "").strip()
        before = len(self.links)
        self.links = [l for l in self.links if {l["a"], l["b"]} != {a, b}]
        if len(self.links) == before:
            return False
        self.revision += 1
        self._rebuild_model()
        self.save()
        return True

    def calibration_checklist(self) -> Dict[str, Any]:
        """Return clear checklist status showing minimum 3D requirements (unlimited extra points allowed)."""
        pids = list(self.points.keys())
        has_router = any(bool(self.points[p].get("is_router")) for p in pids)
        has_axis = any(str(self.points[p].get("axis_lock") or "none") in ("+x", "-x", "+y", "-y") for p in pids)
        distinct_z = len({round(float(self.points[p]["z"]), 2) for p in pids if self.points[p].get("z") is not None})
        n_pts = len(pids)
        return {
            "has_router": has_router,
            "has_axis": has_axis,
            "points_count": n_pts,
            "points_ok": n_pts >= 4,
            "heights_count": distinct_z,
            "heights_ok": distinct_z >= 2,
            "links_count": len(self.links),
            "ready_3d": bool(self._model.get("calibration_level") == "full_3d"),
        }

    def summarize_point(self, pt: Dict[str, Any]) -> Dict[str, Any]:
        """Return compact privacy-safe summary of one point (visible type, coords, axis)."""
        pid = pt["id"]
        solved = (self._model.get("anchor_m") or {}).get(pid)
        return {
            "id": pid,
            "name": pt.get("name", pid),
            "mode": pt.get("mode", "simple"),
            "axis_lock": pt.get("axis_lock", "none"),
            "is_router": bool(pt.get("is_router", False)),
            "x": pt.get("x") if pt.get("x") is not None else (solved[0] if solved else None),
            "y": pt.get("y") if pt.get("y") is not None else (solved[1] if solved else None),
            "z": pt.get("z") if pt.get("z") is not None else (solved[2] if solved else None),
            "x_fixed": pt.get("x") is not None,
            "y_fixed": pt.get("y") is not None,
            "z_fixed": pt.get("z") is not None,
            "distance_m": pt.get("distance_m"),
            "bursts": int(pt.get("bursts") or 1),
            "prototypes": len(pt.get("prototypes") or []),
            "updated": pt.get("updated", ""),
        }

    def list_points_summary(self) -> List[Dict[str, Any]]:
        return [self.summarize_point(self.points[pid]) for pid in sorted(self.points.keys())]

    def _rebuild_model(self) -> None:
        """Solve anchor 3D positions (Router=0,0,0, floor-plan axes) and fit Hybrid Affine+RBF."""
        pids = sorted(self.points.keys())
        if not pids:
            self._model = {
                "calibrated": False,
                "calibration_level": "uncalibrated",
                "s0": 0.48,
                "anchor_m": {},
                "stable_aps": None,
            }
            return

        # Collect APs seen across stored points
        ap_hits = Counter()
        for pid in pids:
            for k in self.points[pid].get("vec", {}):
                ap_hits[k] += 1
        stable_aps = set(ap_hits.keys()) or None

        # Pairwise direct full-RF distance matrix between all points
        m = len(pids)
        D_rf = [[0.0] * m for _ in range(m)]
        for i in range(m):
            vi = self.points[pids[i]]["vec"]
            for j in range(i + 1, m):
                d = dist_huber_softmiss(vi, self.points[pids[j]]["vec"], stable_aps)
                D_rf[i][j] = D_rf[j][i] = d

        mds_coords = _mds_3d_from_dist_matrix(D_rf)
        rf_mds = {pids[i]: mds_coords[i] for i in range(m)}

        # Collect known pairwise measured links (a <-> b) in meters
        known_links: Dict[Tuple[str, str], float] = {}
        for lnk in self.links:
            la, lb = str(lnk.get("a") or ""), str(lnk.get("b") or "")
            lm = float(lnk.get("meters") or 0.0)
            if la in self.points and lb in self.points and la != lb and lm > 0:
                known_links[(la, lb)] = known_links[(lb, la)] = lm

        # Estimate scale s0 from pairs with known meter links, coords, or distance_m from router
        num_s, den_s = 0.0, 0.0
        router_pid = next((p for p in pids if self.points[p].get("is_router")), None)
        for i in range(m):
            pi = self.points[pids[i]]
            for j in range(i + 1, m):
                pj = self.points[pids[j]]
                d_rf = D_rf[i][j]
                if d_rf <= 0.1:
                    continue
                dm: Optional[float] = known_links.get((pids[i], pids[j]))
                if dm is None and (
                    pi.get("x") is not None
                    and pi.get("y") is not None
                    and pj.get("x") is not None
                    and pj.get("y") is not None
                ):
                    zi = float(pi["z"]) if pi.get("z") is not None else 0.0
                    zj = float(pj["z"]) if pj.get("z") is not None else 0.0
                    dm = math.sqrt((pi["x"] - pj["x"]) ** 2 + (pi["y"] - pj["y"]) ** 2 + (zi - zj) ** 2)
                elif dm is None and router_pid in (pids[i], pids[j]):
                    other = pj if pids[i] == router_pid else pi
                    if other.get("distance_m"):
                        dm = float(other["distance_m"])
                if dm is not None and dm > 0.05:
                    num_s += d_rf * dm
                    den_s += d_rf * d_rf

        s0 = (num_s / den_s) if den_s > 0 else 0.48
        has_scale = den_s > 0

        # Initialize anchor positions: honor fixed x/y/z, estimate unfixed from MDS*s0
        pos: Dict[str, List[float]] = {}
        origin_mds = rf_mds[router_pid] if router_pid else (0.0, 0.0, 0.0)
        for pid in pids:
            pt = self.points[pid]
            mx, my, mz = rf_mds[pid]
            px = float(pt["x"]) if pt.get("x") is not None else (mx - origin_mds[0]) * s0
            py = float(pt["y"]) if pt.get("y") is not None else (my - origin_mds[1]) * s0
            pz = float(pt["z"]) if pt.get("z") is not None else (mz - origin_mds[2]) * s0 * 0.4
            pos[pid] = [px, py, pz]

        # Optimize unfixed coordinates against exact pairwise links (w=90) + direct full-RF distances
        if m >= 2:
            lr = 0.0020
            for _ in range(900):
                grads = {p: [0.0, 0.0, 0.0] for p in pids}
                for i in range(m):
                    for j in range(i + 1, m):
                        a, b = pids[i], pids[j]
                        pa, pb = pos[a], pos[b]
                        dx, dy, dz = pa[0] - pb[0], pa[1] - pb[1], pa[2] - pb[2]
                        cur_d = math.sqrt(dx * dx + dy * dy + dz * dz) or 1e-6
                        if (a, b) in known_links:
                            tgt, w = known_links[(a, b)], 90.0
                        elif router_pid in (a, b) and self.points[b if a == router_pid else a].get("distance_m"):
                            tgt, w = float(self.points[b if a == router_pid else a]["distance_m"]), 60.0
                        else:
                            tgt, w = max(0.3, D_rf[i][j] * s0), 1.4
                        err = cur_d - tgt
                        g = 2.0 * w * err / cur_d
                        grads[a][0] += g * dx
                        grads[a][1] += g * dy
                        grads[a][2] += g * dz
                        grads[b][0] -= g * dx
                        grads[b][1] -= g * dy
                        grads[b][2] -= g * dz

                for pid in pids:
                    pt = self.points[pid]
                    if pt.get("x") is None and not pt.get("is_router"):
                        pos[pid][0] -= lr * grads[pid][0]
                    if pt.get("y") is None and not pt.get("is_router"):
                        pos[pid][1] -= lr * grads[pid][1]
                    if pt.get("z") is None and not pt.get("is_router"):
                        pos[pid][2] -= lr * grads[pid][2]
                    # Enforce axis_lock constraint (x=0 or y=0) even without explicit distance_m
                    ax = pt.get("axis_lock", "none")
                    if ax in ("+x", "-x") and pt.get("y") is None:
                        pos[pid][1] = 0.0
                        if ax == "+x" and pos[pid][0] < 0.2:
                            pos[pid][0] = abs(pos[pid][0]) + 0.2
                        elif ax == "-x" and pos[pid][0] > -0.2:
                            pos[pid][0] = -abs(pos[pid][0]) - 0.2
                    elif ax in ("+y", "-y") and pt.get("x") is None:
                        pos[pid][0] = 0.0
                        if ax == "+y" and pos[pid][1] < 0.2:
                            pos[pid][1] = abs(pos[pid][1]) + 0.2
                        elif ax == "-y" and pos[pid][1] > -0.2:
                            pos[pid][1] = -abs(pos[pid][1]) - 0.2

        # Anchor origin at router (0,0,0) if router point exists
        if router_pid:
            rx0, ry0, rz0 = pos[router_pid]
            for pid in pids:
                pos[pid][0] -= rx0
                pos[pid][1] -= ry0
                pos[pid][2] -= rz0

        # If no explicit x/y coords exist yet, rotate XY cleanly using first axis_lock reference
        has_explicit_xy = sum(
            1 for p in pids if self.points[p].get("x") is not None and self.points[p].get("y") is not None and not self.points[p].get("is_router")
        )
        axis_ref = next((p for p in pids if self.points[p].get("axis_lock") in ("+x", "-x", "+y", "-y")), None)
        if axis_ref and has_explicit_xy == 0:
            ax = self.points[axis_ref]["axis_lock"]
            target_ang = {"+x": 0.0, "+y": math.pi / 2.0, "-x": math.pi, "-y": -math.pi / 2.0}[ax]
            cur_ang = math.atan2(pos[axis_ref][1], pos[axis_ref][0])
            rot = target_ang - cur_ang
            ca, sa = math.cos(rot), math.sin(rot)
            for pid in pids:
                nx = pos[pid][0] * ca - pos[pid][1] * sa
                ny = pos[pid][0] * sa + pos[pid][1] * ca
                pos[pid][0], pos[pid][1] = nx, ny

        anchor_m = {pid: (round(pos[pid][0], 3), round(pos[pid][1], 3), round(pos[pid][2], 3)) for pid in pids}

        # Fit Hybrid 3D Ridge Affine + Auto-Sigma Full-RF RBF Residual Warp when >= 4 points
        W = None
        alphas = None
        inv2s2 = 0.0
        if m >= 4:
            U = [[rf_mds[p][0], rf_mds[p][1], rf_mds[p][2], 1.0] for p in pids]
            A = [[sum(U[r][a] * U[r][b] for r in range(m)) for b in range(4)] for a in range(4)]
            for d_i in range(3):
                A[d_i][d_i] += 0.12
            W = [[0.0] * 3 for _ in range(4)]
            for col in range(3):
                bvec = [sum(U[r][a] * pos[pids[r]][col] for r in range(m)) for a in range(4)]
                sol = _solve_linear(A, bvec)
                for a in range(4):
                    W[a][col] = sol[a]

            pair_ds = [D_rf[i][j] for i in range(m) for j in range(i + 1, m) if D_rf[i][j] > 0.05]
            med_d = statistics.median(pair_ds) if pair_ds else 7.5
            sigma = max(3.5, min(8.0, 0.65 * med_d))
            lam = 0.06
            inv2s2 = 1.0 / (2.0 * sigma * sigma)
            K = [[0.0] * m for _ in range(m)]
            for i in range(m):
                # Give slightly higher regularization to unrotated simple points
                pt_lam = lam * (1.25 if self.points[pids[i]].get("mode") == "simple" else 1.0)
                K[i][i] = 1.0 + pt_lam
                for j in range(i + 1, m):
                    K[i][j] = K[j][i] = math.exp(-(D_rf[i][j] ** 2) * inv2s2)
            res = []
            for r_i, p in enumerate(pids):
                u = U[r_i]
                aff = [sum(u[a] * W[a][c] for a in range(4)) for c in range(3)]
                res.append([pos[p][c] - aff[c] for c in range(3)])
            alphas = [_solve_linear(K, [res[i][c] for i in range(m)]) for c in range(3)]

        distinct_z = len({round(float(self.points[p]["z"]), 2) for p in pids if self.points[p].get("z") is not None})
        if m >= 4 and has_scale and distinct_z >= 2:
            cal_level = "full_3d"
        elif m >= 2 and (has_scale or axis_ref):
            cal_level = "partial_2d"
        else:
            cal_level = "uncalibrated"

        self._model = {
            "calibrated": cal_level != "uncalibrated",
            "calibration_level": cal_level,
            "pids": pids,
            "rf_mds": rf_mds,
            "anchor_m": anchor_m,
            "s0": round(s0, 3),
            "stable_aps": stable_aps,
            "W": W,
            "alphas": alphas,
            "inv2s2": inv2s2,
        }

    def _causal_smooth(self, vec: Dict[str, float]) -> Tuple[Dict[str, float], float]:
        """Causal-3 median smoothing; resets on long gaps (>90s) or sharp room jumps (d>=6.0)."""
        now_ts = time.time()
        d_prev = (
            dist_huber_softmiss(vec, self._recent_vecs[-1], self._model.get("stable_aps"))
            if self._recent_vecs
            else 0.0
        )
        if self._recent_vecs and ((now_ts - self._last_scan_ts) > 90.0 or d_prev >= 6.0):
            self._recent_vecs.clear()
        self._last_scan_ts = now_ts
        self._recent_vecs.append(dict(vec))
        if len(self._recent_vecs) > 3:
            self._recent_vecs = self._recent_vecs[-3:]
        kv: Dict[str, List[float]] = defaultdict(list)
        for w in self._recent_vecs:
            for k, v in w.items():
                kv[k].append(v)
        need = 2 if len(self._recent_vecs) >= 2 else 1
        smooth = {k: round(statistics.median(vs), 1) for k, vs in kv.items() if len(vs) >= need}
        return (smooth or dict(vec)), round(d_prev, 2)

    def _classify_motion(self, cur_vec: Dict[str, float], d_prev: float) -> str:
        """Distinguish stationary, Kindle rotation (counter-phase), and true movement."""
        if d_prev < 1.3:
            return "stationary"
        if len(self._recent_vecs) >= 2:
            prev = self._recent_vecs[-2]
            shared = [cur_vec[k] - prev[k] for k in cur_vec if k in prev]
            if len(shared) >= 3:
                med_shift = abs(statistics.median(shared))
                max_swing = max(shared) - min(shared)
                if med_shift <= 2.5 and max_swing >= 4.0 and d_prev < 4.5:
                    return "rotated"
        return "moving" if d_prev >= 2.8 else "rotated"

    def estimate_position(self, scan_result: Dict[str, Any], log_raw: bool = True) -> Dict[str, Any]:
        """Compute live (x, y, z) + deviation (±m) relative to Router (0,0,0)."""
        raw_vec = scan_result.get("vec") or {}
        conn_rssi = scan_result.get("connected_rssi")
        conn_phys = str(scan_result.get("connected_phys") or "")
        if not self.router_phys_key and conn_phys:
            self.router_phys_key = conn_phys

        smooth_vec, d_prev = self._causal_smooth(raw_vec)
        motion = self._classify_motion(raw_vec, d_prev)
        model = self._model
        pids: List[str] = model.get("pids") or []
        stable_aps = model.get("stable_aps")
        s0 = float(model.get("s0") or 0.48)

        # Router RSSI path-loss estimate (always available as fallback / sanity anchor)
        router_rssi = (
            smooth_vec.get(self.router_phys_key)
            if self.router_phys_key in smooth_vec
            else conn_rssi
        )
        d_router_est = estimate_pathloss_distance(router_rssi)

        if not pids:
            # Fresh install: zero calibration points -> output uncalibrated assumption-based estimate
            # Place on +X axis at path-loss distance from router (0, 0, 0), z = 0.0
            xm, ym, zm = d_router_est, 0.0, 0.0
            dev_m = round(max(1.8, 0.45 * d_router_est), 2)
            fix = {
                "x": round(xm, 2),
                "y": round(ym, 2),
                "z": round(zm, 2),
                "deviation_m": dev_m,
                "calibrated": False,
                "calibration_level": "uncalibrated",
                "points_count": 0,
                "nearest_point": "",
                "nearest_point_id": "",
                "router_dist_m": d_router_est,
                "motion": motion,
                "ap_count": len(smooth_vec),
                "ts": round(time.time(), 2),
            }
        else:
            # Distances to all stored points (multi-prototype aware)
            scored = sorted(
                (self.dist_to_point(smooth_vec, self.points[pid], stable_aps), pid) for pid in pids
            )
            best_d, best_pid = scored[0]
            best_pt = self.points[best_pid]
            anchor_m = model["anchor_m"]

            if model.get("W") is not None and model.get("alphas") is not None:
                # Project query into anchor MDS space via inverse-distance weighting, then apply Hybrid Affine + RBF
                rf_mds = model["rf_mds"]
                top = scored[: min(4, len(scored))]
                ws = [1.0 / max(0.25, d * d) for d, _ in top]
                sw = sum(ws) or 1.0
                q_mds = [
                    sum(rf_mds[p][c] * w for (_, p), w in zip(top, ws)) / sw for c in range(3)
                ]
                v = [q_mds[0], q_mds[1], q_mds[2], 1.0]
                W = model["W"]
                alphas = model["alphas"]
                inv2s2 = float(model["inv2s2"])
                ks = [math.exp(-(self.dist_to_point(smooth_vec, self.points[p], stable_aps) ** 2) * inv2s2) for p in pids]
                xm = sum(v[a] * W[a][0] for a in range(4)) + sum(ks[i] * alphas[0][i] for i in range(len(pids)))
                ym = sum(v[a] * W[a][1] for a in range(4)) + sum(ks[i] * alphas[1][i] for i in range(len(pids)))
                zm = sum(v[a] * W[a][2] for a in range(4)) + sum(ks[i] * alphas[2][i] for i in range(len(pids)))
            elif len(pids) >= 2:
                # Partial calibration (2-3 points): Softmax-weighted RF interpolation
                top = scored[: min(3, len(scored))]
                d0 = top[0][0]
                ws = [math.exp(-(d - d0) / 1.8) for d, _ in top]
                sw = sum(ws) or 1.0
                xm = sum(anchor_m[p][0] * w for (_, p), w in zip(top, ws)) / sw
                ym = sum(anchor_m[p][1] * w for (_, p), w in zip(top, ws)) / sw
                zm = sum(anchor_m[p][2] * w for (_, p), w in zip(top, ws)) / sw
            else:
                # Single point (e.g. only Router): scale radially using RF distance / path-loss
                ax, ay, az = anchor_m[best_pid]
                rad = max(0.0, best_d * s0)
                xm, ym, zm = ax + rad, ay, az

            # Honest uncertainty (±m): RF residual + live jitter + unrotated point penalty
            base_err = max(0.18, best_d * s0 * 0.45)
            jitter_err = d_prev * s0 * 0.25
            orient_pen = (
                float(self.device_char.get("unrotated_penalty_m") or 0.65)
                if best_pt.get("mode") == "simple" and best_d > 1.2
                else 0.0
            )
            cal_pen = 0.0 if model.get("calibrated") else 1.2
            dev_m = round(min(15.0, math.sqrt(base_err ** 2 + jitter_err ** 2) + orient_pen * 0.5 + cal_pen), 2)

            fix = {
                "x": round(xm, 2),
                "y": round(ym, 2),
                "z": round(zm, 2),
                "deviation_m": dev_m,
                "calibrated": bool(model.get("calibrated")),
                "calibration_level": str(model.get("calibration_level") or "uncalibrated"),
                "points_count": len(pids),
                "nearest_point": str(best_pt.get("name") or best_pid),
                "nearest_point_id": best_pid,
                "router_dist_m": round(math.sqrt(xm * xm + ym * ym + zm * zm), 2),
                "motion": motion,
                "ap_count": len(smooth_vec),
                "ts": round(time.time(), 2),
            }

        self.last_fix = fix
        if log_raw:
            self._append_raw_log({"ts": fix["ts"], "fix": fix, "ap_count": fix["ap_count"]})
        return fix
