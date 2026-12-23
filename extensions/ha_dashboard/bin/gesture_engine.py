#!/usr/bin/env python3
"""$P point-cloud gesture recognizer, continuous circle/slider controls, and JSON store."""

from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

Point = Tuple[float, float, int]  # (x, y, stroke_id)

RESAMPLE_N = 32
DEFAULT_GESTURE_THRESHOLD = 0.72
MIN_GESTURE_PATH_PX = 40.0
MAX_TEMPLATES = 32
MAX_SLIDERS = 16

SLIDER_DOMAINS = frozenset(
    {"light", "climate", "cover", "fan", "media_player", "number", "input_number"}
)


def path_length(points: Sequence[Point]) -> float:
    """Return total Euclidean path length across matching stroke IDs."""
    total = 0.0
    for i in range(1, len(points)):
        if points[i][2] == points[i - 1][2]:
            total += math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1])
    return total


def bounding_box(points: Sequence[Point]) -> Tuple[float, float, float, float]:
    """Return (min_x, min_y, max_x, max_y) for points."""
    if not points:
        return (0.0, 0.0, 0.0, 0.0)
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def is_short_tap(points: Sequence[Point], min_px: float = MIN_GESTURE_PATH_PX) -> bool:
    """Return True if stroke path and bounding-box span are both below min_px."""
    if len(points) < 2:
        return True
    min_x, min_y, max_x, max_y = bounding_box(points)
    span = max(max_x - min_x, max_y - min_y)
    return span < min_px and path_length(points) < min_px


def is_straight_horizontal_swipe(points: Sequence[Point], swipe_px: float = 90.0) -> bool:
    """Return True if single-stroke path is a straight horizontal page-turn swipe."""
    if len(points) < 2:
        return False
    if len({p[2] for p in points}) != 1:
        return False
    dx = points[-1][0] - points[0][0]
    dy = points[-1][1] - points[0][1]
    if abs(dx) < swipe_px or abs(dx) <= abs(dy) * 1.3:
        return False
    plen = path_length(points)
    direct = math.hypot(dx, dy)
    return direct > 0.0 and (plen / direct) <= 1.35


def resample_points(points: Sequence[Point], n: int = RESAMPLE_N) -> List[Point]:
    """Resample a multi-stroke point cloud to n evenly spaced points."""
    if not points:
        return []
    pts: List[Point] = [(float(p[0]), float(p[1]), int(p[2])) for p in points]
    plen = path_length(pts)
    if plen <= 1e-6:
        return [pts[0]] * n
    step = plen / float(max(1, n - 1))
    accum = 0.0
    new_pts: List[Point] = [pts[0]]
    i = 1
    while i < len(pts):
        if pts[i][2] == pts[i - 1][2]:
            d = math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
            if (accum + d) >= step and d > 1e-9:
                t = (step - accum) / d
                qx = pts[i - 1][0] + t * (pts[i][0] - pts[i - 1][0])
                qy = pts[i - 1][1] + t * (pts[i][1] - pts[i - 1][1])
                q: Point = (qx, qy, pts[i][2])
                new_pts.append(q)
                pts.insert(i, q)
                accum = 0.0
            else:
                accum += d
        i += 1
    while len(new_pts) < n:
        new_pts.append(pts[-1])
    return new_pts[:n]


def normalize_cloud(points: Sequence[Point], n: int = RESAMPLE_N) -> List[Point]:
    """Resample, scale-normalize to [0, 1], and translate centroid to origin."""
    pts = resample_points(points, n=n)
    if not pts:
        return []
    min_x, min_y, max_x, max_y = bounding_box(pts)
    size = max(max_x - min_x, max_y - min_y)
    if size <= 1e-6:
        size = 1.0
    scaled = [((p[0] - min_x) / size, (p[1] - min_y) / size, p[2]) for p in pts]
    cx = sum(p[0] for p in scaled) / float(len(scaled))
    cy = sum(p[1] for p in scaled) / float(len(scaled))
    return [(p[0] - cx, p[1] - cy, p[2]) for p in scaled]


def _cloud_distance(pts_a: Sequence[Point], pts_b: Sequence[Point], start: int) -> float:
    n = len(pts_a)
    matched = [False] * n
    total = 0.0
    i = start
    while True:
        best_d = float("inf")
        best_j = -1
        ax, ay, _ = pts_a[i]
        for j in range(n):
            if not matched[j]:
                d = math.hypot(ax - pts_b[j][0], ay - pts_b[j][1])
                if d < best_d:
                    best_d = d
                    best_j = j
        if best_j >= 0:
            matched[best_j] = True
            weight = 1.0 - ((i - start + n) % n) / float(n)
            total += weight * best_d
        i = (i + 1) % n
        if i == start:
            break
    return total


def _greedy_cloud_match(pts_a: Sequence[Point], pts_b: Sequence[Point]) -> float:
    """Compute greedy bidirectional matching distance between two normalized clouds."""
    n = len(pts_a)
    if n == 0 or len(pts_b) != n:
        return float("inf")
    eps = 0.5
    step = max(1, int(math.floor(n ** (1.0 - eps))))
    best = float("inf")
    for start in range(0, n, step):
        d1 = _cloud_distance(pts_a, pts_b, start)
        d2 = _cloud_distance(pts_b, pts_a, start)
        best = min(best, d1, d2)
    return best


def recognize_gesture(
    points: Sequence[Point],
    templates: Sequence[Dict[str, Any]],
    threshold: float = DEFAULT_GESTURE_THRESHOLD,
) -> Optional[Dict[str, Any]]:
    """Match points against enabled $P templates. Returns best match dict or None."""
    if is_short_tap(points):
        return None
    candidate = normalize_cloud(points)
    if not candidate:
        return None

    best_tpl: Optional[Dict[str, Any]] = None
    best_dist = float("inf")
    for tpl in templates:
        if not tpl.get("enabled", True):
            continue
        samples = tpl.get("samples") or []
        if not samples:
            continue
        norm_list = tpl.get("_norm_cache")
        if norm_list is None:
            norm_list = [
                normalize_cloud([(float(p[0]), float(p[1]), int(p[2]) if len(p) >= 3 else 0) for p in s])
                for s in samples
                if isinstance(s, list) and len(s) >= 2
            ]
            tpl["_norm_cache"] = norm_list
        for cloud in norm_list:
            d = _greedy_cloud_match(candidate, cloud)
            if d < best_dist:
                best_dist = d
                best_tpl = tpl

    if best_tpl is None:
        return None
    score = max(0.0, min(1.0, 1.0 - (best_dist / 4.5)))
    eff_thresh = float(best_tpl.get("threshold", threshold) or threshold)
    if score < eff_thresh:
        return None
    return {
        "id": str(best_tpl.get("id") or ""),
        "name": str(best_tpl.get("name") or best_tpl.get("id") or "gesture"),
        "score": round(score, 3),
        "action": str(best_tpl.get("action") or "ha_event"),
        "entity_id": str(best_tpl.get("entity_id") or ""),
        "service": str(best_tpl.get("service") or ""),
        "service_data": best_tpl.get("service_data") if isinstance(best_tpl.get("service_data"), dict) else {},
        "event_name": str(best_tpl.get("event_name") or ""),
    }


def analyze_circle_gesture(points: Sequence[Point], min_sweep_deg: float = 40.0) -> Optional[Dict[str, float]]:
    """Detect circular motion and return signed sweep_deg (+CW / -CCW in screen coords) and delta_pct."""
    if len(points) < 6:
        return None
    if len({p[2] for p in points}) != 1:
        return None
    min_x, min_y, max_x, max_y = bounding_box(points)
    if min(max_x - min_x, max_y - min_y) < 35.0:
        return None

    cx = sum(p[0] for p in points) / float(len(points))
    cy = sum(p[1] for p in points) / float(len(points))
    radii = [math.hypot(p[0] - cx, p[1] - cy) for p in points]
    avg_r = sum(radii) / float(len(radii))
    if avg_r < 20.0:
        return None

    total_rad = 0.0
    prev_ang = math.atan2(points[0][1] - cy, points[0][0] - cx)
    for p in points[1:]:
        ang = math.atan2(p[1] - cy, p[0] - cx)
        da = ang - prev_ang
        while da > math.pi:
            da -= 2.0 * math.pi
        while da < -math.pi:
            da += 2.0 * math.pi
        total_rad += da
        prev_ang = ang

    sweep_deg = math.degrees(total_rad)
    if abs(sweep_deg) < min_sweep_deg:
        return None
    direct = math.hypot(points[-1][0] - points[0][0], points[-1][1] - points[0][1])
    plen = path_length(points)
    if direct > 1.0 and (plen / direct) < 1.55 and abs(sweep_deg) < 120.0:
        return None

    return {
        "sweep_deg": round(sweep_deg, 1),
        "delta_pct": round((sweep_deg / 360.0) * 100.0, 1),
        "radius_px": round(avg_r, 1),
    }


def analyze_vertical_tile_slider(
    points: Sequence[Point],
    card_bounds: Tuple[int, int, int, int],
    min_drag_px: float = 45.0,
    full_range_px: float = 320.0,
) -> Optional[Dict[str, float]]:
    """Detect a vertical slider drag starting inside card_bounds (x1, y1, x2, y2).

    Dragging upward increases value (positive delta), dragging downward decreases it.
    A full 100% change maps to full_range_px (~320 px on PW2) so short drags stay fine-grained.
    """
    if len(points) < 2:
        return None
    if len({p[2] for p in points}) != 1:
        return None
    x0, y0, _ = points[0]
    x1, y1, x2, y2 = card_bounds
    if not (x1 <= x0 <= x2 and y1 <= y0 <= y2):
        return None
    dx = points[-1][0] - x0
    dy = points[-1][1] - y0
    if abs(dy) < min_drag_px or abs(dy) <= abs(dx) * 1.4:
        return None
    span = max(float(full_range_px), float(y2 - y1))
    delta_pct = (-dy / span) * 100.0
    rel_pos = max(0.0, min(100.0, ((float(y2) - points[-1][1]) / span) * 100.0))
    return {
        "delta_pct": round(max(-100.0, min(100.0, delta_pct)), 1),
        "position_pct": round(rel_pos, 1),
        "dy": round(dy, 1),
    }


def extract_entity_ratio(entity_id: str, state_obj: Optional[Dict[str, Any]]) -> Optional[float]:
    """Return 0.0..1.0 visual fill ratio for controllable slider entities, or None."""
    if not state_obj or "." not in entity_id:
        return None
    domain = entity_id.split(".", 1)[0]
    raw_attrs = state_obj.get("attributes")
    attrs: Dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
    raw_state = str(state_obj.get("state", "")).lower()

    if domain == "light":
        if raw_state != "on":
            return 0.0
        br = attrs.get("brightness")
        if br is None:
            return 1.0
        try:
            return max(0.0, min(1.0, float(br) / 255.0))
        except (TypeError, ValueError):
            return 1.0
    if domain == "climate":
        try:
            temp = float(attrs.get("temperature"))  # type: ignore[arg-type]
            lo = float(attrs.get("min_temp", 7.0))
            hi = float(attrs.get("max_temp", 35.0))
            return max(0.0, min(1.0, (temp - lo) / max(1.0, hi - lo)))
        except (TypeError, ValueError):
            return None
    if domain == "cover":
        pos = attrs.get("current_position")
        if pos is None:
            return 1.0 if raw_state == "open" else 0.0
        try:
            return max(0.0, min(1.0, float(pos) / 100.0))
        except (TypeError, ValueError):
            return None
    if domain == "fan":
        if raw_state != "on":
            return 0.0
        pct = attrs.get("percentage")
        if pct is None:
            return 1.0
        try:
            return max(0.0, min(1.0, float(pct) / 100.0))
        except (TypeError, ValueError):
            return 1.0
    if domain == "media_player":
        vol = attrs.get("volume_level")
        if vol is None:
            return None
        try:
            return max(0.0, min(1.0, float(vol)))
        except (TypeError, ValueError):
            return None
    if domain in ("number", "input_number"):
        try:
            val = float(state_obj.get("state"))  # type: ignore[arg-type]
            lo = float(attrs.get("min", 0.0))
            hi = float(attrs.get("max", 100.0))
            return max(0.0, min(1.0, (val - lo) / max(1e-6, hi - lo)))
        except (TypeError, ValueError):
            return None
    return None


def compute_entity_slider_call(
    entity_id: str,
    state_obj: Optional[Dict[str, Any]],
    delta_pct: float,
) -> Optional[Tuple[str, str, Dict[str, Any], float, str]]:
    """Compute (domain, service, service_data, new_value, display_str) for a slider delta_pct."""
    if "." not in entity_id:
        return None
    domain = entity_id.split(".", 1)[0]
    if domain not in SLIDER_DOMAINS:
        return None
    raw_attrs = (state_obj or {}).get("attributes")
    attrs: Dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
    raw_state = str((state_obj or {}).get("state", "")).lower()

    if domain == "light":
        cur_pct = 0.0
        if raw_state == "on":
            br = attrs.get("brightness")
            cur_pct = (float(br) / 255.0 * 100.0) if br is not None else 100.0
        new_pct = int(round(max(0.0, min(100.0, cur_pct + delta_pct))))
        if new_pct <= 0:
            return ("light", "turn_off", {"entity_id": entity_id}, 0.0, "0%")
        return ("light", "turn_on", {"entity_id": entity_id, "brightness_pct": new_pct}, float(new_pct), f"{new_pct}%")

    if domain == "climate":
        try:
            cur_t = float(attrs.get("temperature", 20.0))
        except (TypeError, ValueError):
            cur_t = 20.0
        lo = float(attrs.get("min_temp", 7.0))
        hi = float(attrs.get("max_temp", 35.0))
        step_t = float(attrs.get("target_temp_step", 0.5) or 0.5)
        steps = int(round((delta_pct / 100.0) * (5.0 / step_t)))
        if steps == 0:
            steps = 1 if delta_pct > 0 else -1
        new_t = round(max(lo, min(hi, cur_t + steps * step_t)) / step_t) * step_t
        new_t = round(new_t, 1)
        return ("climate", "set_temperature", {"entity_id": entity_id, "temperature": new_t}, new_t, f"{new_t:.1f}°C")

    if domain == "cover":
        pos = attrs.get("current_position")
        cur_p = float(pos) if pos is not None else (100.0 if raw_state == "open" else 0.0)
        new_p = int(round(max(0.0, min(100.0, cur_p + delta_pct))))
        return ("cover", "set_cover_position", {"entity_id": entity_id, "position": new_p}, float(new_p), f"{new_p}%")

    if domain == "fan":
        cur_p = float(attrs.get("percentage", 0.0) or 0.0) if raw_state == "on" else 0.0
        new_p = int(round(max(0.0, min(100.0, cur_p + delta_pct))))
        return ("fan", "set_percentage", {"entity_id": entity_id, "percentage": new_p}, float(new_p), f"{new_p}%")

    if domain == "media_player":
        cur_v = float(attrs.get("volume_level", 0.5) or 0.0) * 100.0
        new_v = round(max(0.0, min(100.0, cur_v + delta_pct)) / 100.0, 2)
        return ("media_player", "volume_set", {"entity_id": entity_id, "volume_level": new_v}, new_v, f"{int(round(new_v * 100))}%")

    if domain in ("number", "input_number"):
        try:
            cur_n = float((state_obj or {}).get("state", 0.0))
        except (TypeError, ValueError):
            cur_n = 0.0
        lo = float(attrs.get("min", 0.0))
        hi = float(attrs.get("max", 100.0))
        step_n = float(attrs.get("step", 1.0) or 1.0)
        raw_new = cur_n + (delta_pct / 100.0) * (hi - lo)
        snapped = lo + round((raw_new - lo) / step_n) * step_n
        new_n = round(max(lo, min(hi, snapped)), 3)
        if abs(new_n - round(new_n)) < 1e-6:
            new_n = float(int(round(new_n)))
            disp = str(int(new_n))
        else:
            disp = f"{new_n:g}"
        return (domain, "set_value", {"entity_id": entity_id, "value": new_n}, new_n, disp)

    return None


def default_gesture_store() -> Dict[str, Any]:
    """Return default gestures.json structure with a built-in frontlight circle slider."""
    return {
        "version": 1,
        "updated_ts": int(time.time()),
        "templates": [],
        "sliders": [
            {
                "id": "frontlight_circle",
                "name": "Frontlight (Circle)",
                "kind": "circle",
                "target": "frontlight",
                "entity_id": "",
                "enabled": True,
                "min_val": 0.0,
                "max_val": 24.0,
                "step": 1.0,
            }
        ],
    }


def sanitize_gesture_store(raw: Any) -> Dict[str, Any]:
    """Validate and normalize a gesture store dict for safe persistence and import."""
    if not isinstance(raw, dict):
        raise ValueError("Gesture store must be a JSON object")
    out_tpls: List[Dict[str, Any]] = []
    for item in (raw.get("templates") or [])[:MAX_TEMPLATES]:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("id") or "").strip()
        name = str(item.get("name") or gid).strip()
        if not gid:
            continue
        samples_clean: List[List[List[float]]] = []
        for s in (item.get("samples") or [])[:5]:
            if isinstance(s, list) and len(s) >= 2:
                pts_clean = []
                for p in s[:256]:
                    if isinstance(p, (list, tuple)) and len(p) >= 2:
                        sid = int(p[2]) if len(p) >= 3 else 0
                        pts_clean.append([round(float(p[0]), 1), round(float(p[1]), 1), sid])
                if len(pts_clean) >= 2:
                    samples_clean.append(pts_clean)
        out_tpls.append(
            {
                "id": gid[:48],
                "name": name[:64],
                "enabled": bool(item.get("enabled", True)),
                "action": str(item.get("action") or "ha_event")[:32],
                "entity_id": str(item.get("entity_id") or "")[:96],
                "service": str(item.get("service") or "")[:64],
                "service_data": item.get("service_data") if isinstance(item.get("service_data"), dict) else {},
                "event_name": str(item.get("event_name") or "")[:64],
                "threshold": max(0.4, min(0.95, float(item.get("threshold", DEFAULT_GESTURE_THRESHOLD) or DEFAULT_GESTURE_THRESHOLD))),
                "samples": samples_clean,
            }
        )

    out_sliders: List[Dict[str, Any]] = []
    for item in (raw.get("sliders") or [])[:MAX_SLIDERS]:
        if not isinstance(item, dict):
            continue
        slider_id = str(item.get("id") or "").strip()
        if not slider_id:
            continue
        out_sliders.append(
            {
                "id": slider_id[:48],
                "name": str(item.get("name") or slider_id)[:64],
                "kind": str(item.get("kind") or "circle")[:24],
                "target": str(item.get("target") or "ha_entity")[:24],
                "entity_id": str(item.get("entity_id") or "")[:96],
                "enabled": bool(item.get("enabled", True)),
                "min_val": float(item.get("min_val", 0.0)),
                "max_val": float(item.get("max_val", 100.0)),
                "step": float(item.get("step", 1.0)),
            }
        )
    return {
        "version": 1,
        "updated_ts": int(raw.get("updated_ts") or time.time()),
        "templates": out_tpls,
        "sliders": out_sliders,
    }


def load_gesture_store(path: str) -> Dict[str, Any]:
    """Load gestures.json or return default store if missing/corrupt."""
    if not os.path.exists(path):
        return default_gesture_store()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sanitize_gesture_store(json.load(fh))
    except Exception:
        return default_gesture_store()


def save_gesture_store(path: str, store: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically write sanitized gestures.json."""
    clean = sanitize_gesture_store(store)
    clean["updated_ts"] = int(time.time())
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    return clean


def upsert_gesture_item(store: Dict[str, Any], item_type: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """Insert or update a template or slider by id in store (preserving samples if omitted)."""
    key = "sliders" if item_type == "slider" else "templates"
    items = list(store.get(key) or [])
    gid = str(item.get("id") or "").strip()
    if not gid:
        raise ValueError("Missing gesture/slider id")
    replaced = False
    for idx, existing in enumerate(items):
        if str(existing.get("id") or "") == gid:
            merged = dict(existing)
            merged.update(item)
            if key == "templates" and "samples" not in item:
                merged["samples"] = existing.get("samples") or []
            merged.pop("_norm_cache", None)
            items[idx] = merged
            replaced = True
            break
    if not replaced:
        items.append(dict(item))
    out = dict(store)
    out[key] = items
    return sanitize_gesture_store(out)


def delete_gesture_item(store: Dict[str, Any], gid: str) -> Dict[str, Any]:
    """Delete a template or slider by id from store."""
    target = str(gid or "").strip()
    out = dict(store)
    out["templates"] = [t for t in (store.get("templates") or []) if str(t.get("id") or "") != target]
    out["sliders"] = [s for s in (store.get("sliders") or []) if str(s.get("id") or "") != target]
    return sanitize_gesture_store(out)


def toggle_gesture_item(store: Dict[str, Any], gid: str) -> Dict[str, Any]:
    """Toggle the enabled flag for a template or slider matching gid."""
    target = str(gid or "").strip()
    out = dict(store)
    for key in ("templates", "sliders"):
        updated = []
        for item in store.get(key) or []:
            copy_item = dict(item)
            if str(copy_item.get("id") or "") == target:
                copy_item["enabled"] = not bool(copy_item.get("enabled", True))
            updated.append(copy_item)
        out[key] = updated
    return sanitize_gesture_store(out)
