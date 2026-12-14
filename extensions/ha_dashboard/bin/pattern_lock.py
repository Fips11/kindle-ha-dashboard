#!/usr/bin/env python3
"""Android-style 3x3 touch pattern lock logic and E-Ink lock screen renderer."""

from __future__ import annotations

import hashlib
import hmac
import io
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

import common
import i18n

HASH_RE = re.compile(r"^sha256\$([0-9a-f]{16})\$([0-9a-f]{64})$")
MIN_PATTERN_NODES = 4

MIDPOINTS: Dict[Tuple[int, int], int] = {
    (1, 3): 2,
    (3, 1): 2,
    (4, 6): 5,
    (6, 4): 5,
    (7, 9): 8,
    (9, 7): 8,
    (1, 7): 4,
    (7, 1): 4,
    (2, 8): 5,
    (8, 2): 5,
    (3, 9): 6,
    (9, 3): 6,
    (1, 9): 5,
    (9, 1): 5,
    (3, 7): 5,
    (7, 3): 5,
}


def append_node(seq: Sequence[int], node: int) -> List[int]:
    """Append node (1..9) to seq, inserting skipped midpoint if unvisited."""
    out = [int(n) for n in seq]
    if not (1 <= int(node) <= 9) or int(node) in out:
        return out
    if out:
        mid = MIDPOINTS.get((out[-1], int(node)))
        if mid is not None and mid not in out:
            out.append(mid)
    out.append(int(node))
    return out


def parse_pattern_str(raw: str) -> List[int]:
    """Parse pattern string like '1-2-3-6-9' or '12369' into normalized node sequence."""
    digits = [int(ch) for ch in str(raw or "") if ch.isdigit()]
    if len(digits) != len(re.sub(r"[\s,\-]+", "", str(raw or ""))):
        raise ValueError("Pattern must contain digits 1-9 only (e.g. 1-2-3-6-9)")
    seq: List[int] = []
    for d in digits:
        if not (1 <= d <= 9):
            raise ValueError("Pattern nodes must be between 1 and 9")
        if d in seq:
            raise ValueError("Each dot may only be used once")
        seq = append_node(seq, d)
    if len(seq) < MIN_PATTERN_NODES:
        raise ValueError(f"Pattern requires at least {MIN_PATTERN_NODES} dots")
    return seq


def hash_pattern(seq: Sequence[int], salt: Optional[str] = None) -> str:
    """Hash a validated 3x3 pattern using salted SHA-256."""
    norm = [int(n) for n in seq]
    if len(norm) < MIN_PATTERN_NODES or len(set(norm)) != len(norm) or any(not (1 <= n <= 9) for n in norm):
        raise ValueError(f"Invalid pattern (at least {MIN_PATTERN_NODES} unique dots 1-9 required)")
    use_salt = salt if (salt and re.fullmatch(r"[0-9a-f]{16}", salt)) else os.urandom(8).hex()
    joined = "-".join(str(n) for n in norm)
    digest = hashlib.sha256(f"{use_salt}:{joined}".encode("utf-8")).hexdigest()
    return f"sha256${use_salt}${digest}"


def verify_pattern(seq: Sequence[int], stored_hash: str) -> bool:
    """Verify drawn node sequence against stored sha256$salt$digest string."""
    if not stored_hash:
        return False
    m = HASH_RE.fullmatch(stored_hash.strip())
    if not m:
        return False
    norm = [int(n) for n in seq]
    if len(norm) < MIN_PATTERN_NODES:
        return False
    salt = m.group(1)
    try:
        candidate = hash_pattern(norm, salt=salt)
    except ValueError:
        return False
    return hmac.compare_digest(candidate.encode("ascii"), stored_hash.strip().encode("ascii"))


def grid_layout(width: int, height: int) -> Dict[str, Any]:
    """Compute responsive 3x3 node centers, hit radius, and cancel button bounds."""
    scale = min(width / 758.0, height / 1024.0)
    span = int(round(min(width * 0.68, height * 0.46)))
    step = span // 2
    cx = width // 2
    cy = int(round(height * 0.50))

    nodes: Dict[int, Tuple[int, int]] = {}
    idx = 1
    for row in (-1, 0, 1):
        for col in (-1, 0, 1):
            nodes[idx] = (cx + col * step, cy + row * step)
            idx += 1

    node_r = max(18, int(round(36 * scale)))
    hit_r = max(node_r + 8, int(round(step * 0.34)))
    btn_w = max(140, int(round(240 * scale)))
    btn_h = max(48, int(round(72 * scale)))
    bx0 = (width - btn_w) // 2
    by0 = int(round(height * 0.87))
    cancel_rect = (bx0, by0, bx0 + btn_w, min(height - 16, by0 + btn_h))

    return {
        "width": width,
        "height": height,
        "scale": scale,
        "nodes": nodes,
        "node_r": node_r,
        "hit_r": hit_r,
        "cancel_rect": cancel_rect,
    }


def hit_node(x: int, y: int, layout: Dict[str, Any]) -> Optional[int]:
    """Return node index 1..9 if (x, y) falls inside node's hit radius."""
    hit_r_sq = float(layout["hit_r"]) ** 2
    best_node: Optional[int] = None
    best_dist = hit_r_sq + 1.0
    for node_id, (nx, ny) in layout["nodes"].items():
        dx = float(x - nx)
        dy = float(y - ny)
        d2 = dx * dx + dy * dy
        if d2 <= hit_r_sq and d2 < best_dist:
            best_dist = d2
            best_node = node_id
    return best_node


def _truncate_px(draw: ImageDraw.ImageDraw, text: str, font: Any, max_px: float) -> str:
    if draw.textlength(text, font=font) <= max_px:
        return text
    s = text
    while len(s) > 1 and draw.textlength(s + "…", font=font) > max_px:
        s = s[:-1]
    return (s + "…") if s else ""


def render_lock_screen(
    out_path: str,
    width: int,
    height: int,
    title: str,
    subtitle: str,
    drawn_nodes: Sequence[int] = (),
    show_lines: bool = False,
    error_msg: str = "",
    telemetry: Optional[Dict[str, Any]] = None,
    allow_cancel: bool = True,
    lang: str = i18n.DEFAULT_LANG,
) -> List[Tuple[str, Tuple[int, int, int, int], Any]]:
    """Render a high-contrast 3x3 E-Ink pattern lock screen and return hit boxes."""
    layout = grid_layout(width, height)
    sc = float(layout["scale"])

    def s(v: float) -> int:
        return max(1, int(round(v * sc)))

    bold_path, reg_path = common.find_font_pair()
    f_h1 = common.load_font(bold_path, s(26))
    f_sub = common.load_font(reg_path, s(19))
    f_meta = common.load_font(reg_path, s(15))
    f_err = common.load_font(bold_path, s(18))
    f_btn = common.load_font(bold_path, s(19))
    f_num = common.load_font(bold_path, s(15))

    img = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(img)
    hit_boxes: List[Tuple[str, Tuple[int, int, int, int], Any]] = []

    # Header bar
    hdr_h = int(round(height * 0.08))
    draw.rectangle([0, 0, width, hdr_h], fill=0)
    pad_x = s(20)
    draw.text((pad_x, s(14)), _truncate_px(draw, title, f_h1, width - s(170)), font=f_h1, fill=255)
    now_hm = time.strftime("%H:%M")
    cw = draw.textlength(now_hm, font=f_h1)
    draw.text((width - pad_x - cw, s(14)), now_hm, font=f_h1, fill=255)

    if telemetry:
        fl_max = telemetry.get("fl_max", 24)
        batt_lbl = i18n.t(lang, "battery_short")
        meta_txt = f"{batt_lbl} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}"
        draw.text((pad_x, hdr_h - s(24)), meta_txt, font=f_meta, fill=215)

    # Instruction & optional error banner
    sub_y = hdr_h + s(28)
    sub_clean = _truncate_px(draw, subtitle, f_sub, width - 2 * pad_x)
    sw = draw.textlength(sub_clean, font=f_sub)
    draw.text(((width - sw) / 2, sub_y), sub_clean, font=f_sub, fill=40)

    if error_msg:
        err_y0 = sub_y + s(34)
        err_y1 = err_y0 + s(38)
        draw.rectangle([pad_x * 2, err_y0, width - pad_x * 2, err_y1], fill=236, outline=0, width=s(2))
        eclean = _truncate_px(draw, error_msg, f_err, width - 4 * pad_x - s(16))
        ew = draw.textlength(eclean, font=f_err)
        draw.text(((width - ew) / 2, err_y0 + s(8)), eclean, font=f_err, fill=0)

    nodes: Dict[int, Tuple[int, int]] = layout["nodes"]
    r = int(layout["node_r"])
    active_set = {int(n) for n in drawn_nodes}

    # Optional lines connecting drawn nodes (used after release / enrollment confirmation)
    if show_lines and len(drawn_nodes) >= 2:
        pts = [nodes[int(n)] for n in drawn_nodes if int(n) in nodes]
        if len(pts) >= 2:
            draw.line(pts, fill=0, width=s(6))

    # Draw 3x3 circles
    for node_id, (nx, ny) in nodes.items():
        if show_lines and node_id in active_set:
            draw.ellipse([nx - r, ny - r, nx + r, ny + r], fill=0, outline=0, width=s(3))
            inner = max(5, r // 3)
            draw.ellipse([nx - inner, ny - inner, nx + inner, ny + inner], fill=255)
        else:
            draw.ellipse([nx - r, ny - r, nx + r, ny + r], fill=248, outline=0, width=s(3))
            lbl = str(node_id)
            lw = draw.textlength(lbl, font=f_num)
            draw.text((nx - lw / 2, ny - s(9)), lbl, font=f_num, fill=120)

    if allow_cancel:
        bx0, by0, bx1, by1 = layout["cancel_rect"]
        draw.rectangle([bx0, by0, bx1, by1], fill=242, outline=0, width=s(2))
        clbl = i18n.t(lang, "cancel")
        clw = draw.textlength(clbl, font=f_btn)
        draw.text((bx0 + ((bx1 - bx0) - clw) / 2, by0 + ((by1 - by0) - s(20)) / 2), clbl, font=f_btn, fill=0)
        hit_boxes.append(("cancel", (bx0, by0, bx1, by1), None))

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    common.atomic_write_bytes(out_path, buf.getvalue())
    return hit_boxes
