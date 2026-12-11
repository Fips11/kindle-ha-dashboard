#!/usr/bin/env python3
"""Native 758x1024 E-Ink renderer for Home Assistant Lovelace views on Kindle PW2."""

from __future__ import annotations

import io
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

import common

WIDTH = 758
HEIGHT = 1024

ACTIVE_STATES = {"on", "heat", "heat_cool", "heating", "playing", "home", "open"}
TOGGLE_DOMAINS = {"light", "switch", "fan", "input_boolean", "scene", "script", "automation", "climate"}

HitBox = Tuple[str, Tuple[int, int, int, int], Any]

STATE_DE: Dict[str, str] = {
    "on": "AN",
    "off": "AUS",
    "unavailable": "N/A",
    "unknown": "Unbek.",
    "home": "Zuhause",
    "not_home": "Weg",
    "rainy": "Regen",
    "cloudy": "Bewölkt",
    "partlycloudy": "Teils bew.",
    "sunny": "Sonnig",
    "clear-night": "Klar",
    "pouring": "Starkregen",
    "snowy": "Schnee",
    "fog": "Nebel",
    "windy": "Windig",
    "heat_cool": "Auto",
    "heat": "Heizen",
    "cool": "Kühlen",
    "HEATING": "Heizt",
    "IDLE": "Bereit",
}

SERIES_STYLES: List[Dict[str, Any]] = [
    {"width": 3, "pattern": None, "color": 0, "name": "solid3"},
    {"width": 2, "pattern": (10, 5), "color": 0, "name": "dash"},
    {"width": 2, "pattern": (3, 4), "color": 0, "name": "dot"},
    {"width": 2, "pattern": None, "color": 85, "name": "gray"},
    {"width": 2, "pattern": (10, 4, 2, 4), "color": 0, "name": "dashdot"},
]


def truncate_px(draw: ImageDraw.ImageDraw, text: Any, font: Any, max_px: float) -> str:
    """Shorten text with ellipsis so it fits inside max_px."""
    s = str(text)
    if draw.textlength(s, font=font) <= max_px:
        return s
    while len(s) > 1 and draw.textlength(s + "…", font=font) > max_px:
        s = s[:-1]
    return (s + "…") if s else ""


def format_num(val: float, unit: str = "") -> str:
    """Format numeric value compactly with optional unit."""
    if abs(val - round(val)) < 0.05 and abs(val) >= 10:
        num_s = f"{int(round(val))}"
    elif abs(val) < 10:
        num_s = f"{val:.1f}".rstrip("0").rstrip(".") if abs(val * 10 - round(val * 10)) < 0.05 else f"{val:.2f}"
    else:
        num_s = f"{val:.1f}"
    return f"{num_s} {unit}".strip() if unit else num_s


def format_state(entity_id: str, state_obj: Optional[Dict[str, Any]]) -> str:
    """Format HA state object into compact German E-Ink display string."""
    if not state_obj:
        return "Unbek."
    raw = str(state_obj.get("state", "unknown"))
    attrs = state_obj.get("attributes") or {}
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""

    if domain == "weather":
        lbl = STATE_DE.get(raw, raw)
        temp = attrs.get("temperature")
        if temp is not None:
            try:
                return f"{lbl} · {float(temp):.1f} °C"
            except (TypeError, ValueError):
                pass
        return lbl

    if domain == "climate":
        cur = attrs.get("current_temperature")
        tgt = attrs.get("temperature")
        lbl = STATE_DE.get(raw, raw)
        if cur is not None and tgt is not None:
            try:
                return f"{float(cur):.1f} -> {float(tgt):.1f} °C"
            except (TypeError, ValueError):
                pass
        if cur is not None:
            try:
                return f"{lbl} · {float(cur):.1f} °C"
            except (TypeError, ValueError):
                pass
        return lbl

    if raw in STATE_DE:
        return STATE_DE[raw]

    unit = str(attrs.get("unit_of_measurement", "") or "")
    try:
        num = float(raw)
        return format_num(num, unit)
    except (TypeError, ValueError):
        return f"{raw} {unit}".strip() if unit else raw


def flatten_view_cards(view: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten Lovelace sections/cards into an ordered card list."""
    cards: List[Dict[str, Any]] = []
    for sec in view.get("sections", []) or []:
        if sec.get("title"):
            cards.append({"type": "heading", "heading": sec["title"], "heading_style": "title"})
        for c in sec.get("cards", []) or []:
            cards.append(c)
    for c in view.get("cards", []) or []:
        cards.append(c)
    return cards


def get_chart_key(card: Dict[str, Any], idx: int) -> str:
    """Return canonical chart identifier shared by history loader and renderer."""
    if card.get("type") == "sensor":
        return str(card.get("name") or card.get("entity") or f"chart_{idx}")
    return str(card.get("title") or card.get("card_header") or card.get("name") or f"chart_{idx}")


def collect_view_chart_entities(view: Dict[str, Any]) -> List[Tuple[str, int, List[str]]]:
    """Return list of (chart_key, default_hours, entity_ids) for all graph cards in view."""
    charts: List[Tuple[str, int, List[str]]] = []
    for idx, card in enumerate(flatten_view_cards(view)):
        ctype = card.get("type", "")
        if ctype in ("history-graph", "statistics-graph", "custom:statistics-graph-chart-card"):
            eids: List[str] = []
            for item in card.get("entities", []) or []:
                eid = item if isinstance(item, str) else item.get("entity")
                if eid:
                    eids.append(eid)
            key = get_chart_key(card, idx)
            hours = int(card.get("hours_to_show") or 24)
            charts.append((key, hours, eids))
        elif ctype == "sensor" and card.get("graph") == "line" and card.get("entity"):
            key = get_chart_key(card, idx)
            hours = int(card.get("hours_to_show") or 24)
            charts.append((key, hours, [card["entity"]]))
    return charts


def _draw_styled_line(
    draw: ImageDraw.ImageDraw,
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    width: int,
    color: int,
    pattern: Optional[Sequence[int]],
) -> None:
    """Draw a solid, dashed, or dotted line segment on Pillow canvas."""
    if not pattern:
        draw.line([p0, p1], fill=color, width=width)
        return
    x0, y0 = p0
    x1, y1 = p1
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 0.5:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    pat_idx = 0
    draw_on = True
    while pos < dist:
        seg = float(pattern[pat_idx % len(pattern)])
        nxt = min(dist, pos + seg)
        if draw_on:
            draw.line(
                [(x0 + ux * pos, y0 + uy * pos), (x0 + ux * nxt, y0 + uy * nxt)],
                fill=color,
                width=width,
            )
        pos = nxt
        pat_idx += 1
        draw_on = not draw_on


def _draw_polyline(draw: ImageDraw.ImageDraw, pts: Sequence[Tuple[float, float]], style: Dict[str, Any]) -> None:
    """Draw connected line segments with given monochrome style."""
    if len(pts) < 2:
        return
    for i in range(len(pts) - 1):
        _draw_styled_line(draw, pts[i], pts[i + 1], style["width"], style["color"], style["pattern"])


class EinkDashboardRenderer:
    """Renders a Home Assistant Lovelace View into a 758x1024 E-Ink PNG with touch hit-boxes."""

    def __init__(self) -> None:
        self.f_h1 = common.load_font(common.FONT_BOLD, 24)
        self.f_clock = common.load_font(common.FONT_BOLD, 28)
        self.f_meta = common.load_font(common.FONT_REG, 15)
        self.f_tab = common.load_font(common.FONT_BOLD, 18)
        self.f_sec = common.load_font(common.FONT_BOLD, 18)
        self.f_tile_name = common.load_font(common.FONT_BOLD, 18)
        self.f_tile_val = common.load_font(common.FONT_BOLD, 20)
        self.f_row = common.load_font(common.FONT_REG, 17)
        self.f_row_val = common.load_font(common.FONT_BOLD, 17)
        self.f_small = common.load_font(common.FONT_REG, 14)
        self.f_badge = common.load_font(common.FONT_BOLD, 14)
        self.f_ctrl = common.load_font(common.FONT_BOLD, 17)

    def render_view(
        self,
        out_path: str,
        views: Sequence[Dict[str, Any]],
        view_idx: int,
        states: Dict[str, Dict[str, Any]],
        history_map: Dict[str, List[Tuple[float, float]]],
        chart_hours_overrides: Dict[str, int],
        telemetry: Dict[str, Any],
        last_action: str,
        ha_sync_str: str,
    ) -> List[HitBox]:
        """Render view_idx atomically to out_path and return list of touch hit-boxes."""
        img = Image.new("L", (WIDTH, HEIGHT), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        num_views = max(1, len(views))
        view_idx = max(0, min(view_idx, num_views - 1))
        view = views[view_idx] if views else {"title": "Home Assistant", "cards": []}
        view_title = view.get("title") or view.get("path") or f"Seite {view_idx + 1}"

        # 1. Header (y: 0..72)
        draw.rectangle([0, 0, WIDTH, 72], fill=0)
        draw.text((18, 12), truncate_px(draw, f"{view_title}", self.f_h1, 380), font=self.f_h1, fill=255)
        draw.text(
            (18, 44),
            f"Seite {view_idx + 1}/{num_views} · Akku {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/24",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        now_dm = time.strftime("%d.%m.%Y")
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((WIDTH - 18 - cw, 8), now_hm, font=self.f_clock, fill=255)
        dw = draw.textlength(now_dm, font=self.f_meta)
        draw.text((WIDTH - 18 - dw, 44), now_dm, font=self.f_meta, fill=215)

        # 2. Tab Bar (y: 76..118)
        tab_y0, tab_y1 = 76, 118
        if views:
            gap = 6
            usable_w = WIDTH - 32 - gap * (num_views - 1)
            tab_w = usable_w // num_views
            tx = 16
            for idx, v in enumerate(views):
                tx1 = WIDTH - 16 if idx == num_views - 1 else tx + tab_w
                is_cur = idx == view_idx
                fill_c = 0 if is_cur else 242
                text_c = 255 if is_cur else 20
                draw.rectangle([tx, tab_y0, tx1, tab_y1], fill=fill_c, outline=0, width=2)
                t_lbl = truncate_px(draw, v.get("title") or f"S{idx + 1}", self.f_tab, (tx1 - tx) - 10)
                lw = draw.textlength(t_lbl, font=self.f_tab)
                draw.text((tx + (tx1 - tx - lw) / 2, tab_y0 + 10), t_lbl, font=self.f_tab, fill=text_c)
                hit_boxes.append(("tab", (tx, tab_y0, tx1, tab_y1), idx))
                tx = tx1 + gap

        # 3. Content Area (y: 128..890)
        y = 128
        max_y = 888
        cards = flatten_view_cards(view)
        pending_tiles: List[Dict[str, Any]] = []
        pending_gauges: List[Dict[str, Any]] = []

        def flush_tiles() -> None:
            nonlocal y
            if not pending_tiles:
                return
            tile_h = 84
            gap_x = 18
            col_w = (WIDTH - 40 - gap_x) // 2
            for idx_t in range(0, len(pending_tiles), 2):
                if y + tile_h > max_y:
                    break
                pair = pending_tiles[idx_t:idx_t + 2]
                for col, card in enumerate(pair):
                    x0 = 20 + col * (col_w + gap_x)
                    x1 = x0 + col_w
                    self._draw_tile(draw, x0, y, x1, y + tile_h, card, states, hit_boxes)
                y += tile_h + 10
            pending_tiles.clear()

        def flush_gauges() -> None:
            nonlocal y
            if not pending_gauges:
                return
            g_h = 104
            gap_x = 18
            col_w = (WIDTH - 40 - gap_x) // 2
            for idx_g in range(0, len(pending_gauges), 2):
                if y + g_h > max_y:
                    break
                pair = pending_gauges[idx_g:idx_g + 2]
                for col, card in enumerate(pair):
                    x0 = 20 + col * (col_w + gap_x)
                    x1 = x0 + col_w
                    self._draw_gauge(draw, x0, y, x1, y + g_h, card, states)
                y += g_h + 10
            pending_gauges.clear()

        for c_idx, card in enumerate(cards):
            ctype = card.get("type", "")
            if ctype in ("tile", "button", "light", "entity"):
                flush_gauges()
                pending_tiles.append(card)
                continue
            if ctype == "gauge":
                flush_tiles()
                pending_gauges.append(card)
                continue

            flush_tiles()
            flush_gauges()

            if y >= max_y - 24:
                break

            if ctype == "heading":
                txt = card.get("heading") or ""
                if txt:
                    draw.text((20, y), truncate_px(draw, txt, self.f_sec, WIDTH - 40), font=self.f_sec, fill=30)
                    draw.line([(20, y + 24), (WIDTH - 20, y + 24)], fill=160, width=1)
                    y += 30
            elif ctype in ("entities", "glance"):
                y = self._draw_entities_card(draw, y, max_y, card, states, hit_boxes)
            elif ctype in ("history-graph", "statistics-graph", "custom:statistics-graph-chart-card") or (
                ctype == "sensor" and card.get("graph") == "line"
            ):
                y = self._draw_chart_card(
                    draw, y, max_y, c_idx, card, states, history_map, chart_hours_overrides, hit_boxes
                )

        flush_tiles()
        flush_gauges()

        # 4. Status Toast (y: 894..920)
        draw.line([(16, 892), (WIDTH - 16, 892)], fill=130, width=1)
        draw.text((20, 897), truncate_px(draw, last_action, self.f_small, 540), font=self.f_small, fill=40)
        sync_lbl = f"Sync {ha_sync_str}"
        sw = draw.textlength(sync_lbl, font=self.f_small)
        draw.text((WIDTH - 20 - sw, 897), sync_lbl, font=self.f_small, fill=70)

        # 5. Bottom Control Bar (y: 924..1008)
        by0, by1 = 924, 1008
        specs = [
            ("prev", "«", 78, False),
            ("next", "»", 78, False),
            ("refresh", "Aktual.", 152, False),
            ("fl_minus", "Licht -", 126, False),
            ("fl_plus", "Licht +", 126, False),
            ("exit", "Beenden", 130, True),
        ]
        gap_b = 6
        bx = 16
        for bid, blbl, bw, is_exit in specs:
            bx1 = WIDTH - 16 if bid == "exit" else bx + bw
            bg = 232 if is_exit else 255
            draw.rectangle([bx, by0, bx1, by1], fill=bg, outline=0, width=2)
            lw = draw.textlength(blbl, font=self.f_ctrl)
            draw.text((bx + (bx1 - bx - lw) / 2, by0 + 30), blbl, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx, by0, bx1, by1), None))
            bx = bx1 + gap_b

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        common.atomic_write_bytes(out_path, buf.getvalue())
        return hit_boxes

    def _draw_tile(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        hit_boxes: List[HitBox],
    ) -> None:
        """Draw a single HA tile card with active-state inversion and touch hit-box."""
        eid = card.get("entity", "")
        st = states.get(eid)
        raw_state = str((st or {}).get("state", "unknown")).lower()
        domain = eid.split(".", 1)[0] if "." in eid else ""
        is_active = raw_state in ACTIVE_STATES

        bg = 0 if is_active else 255
        fg = 255 if is_active else 0
        sub_fg = 215 if is_active else 75

        draw.rectangle([x0, y0, x1, y1], fill=bg, outline=0, width=2)
        friendly = card.get("name") or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
        val_txt = format_state(eid, st)

        is_ctrl = domain in TOGGLE_DOMAINS
        badge_txt = ("AN" if is_active else "AUS") if domain in ("light", "switch", "fan", "input_boolean") else None
        title_max = (x1 - x0) - (84 if badge_txt else 24)
        draw.text((x0 + 12, y0 + 12), truncate_px(draw, friendly, self.f_tile_name, title_max), font=self.f_tile_name, fill=fg)

        if badge_txt:
            draw.rectangle([x1 - 62, y0 + 10, x1 - 10, y0 + 34], fill=fg)
            bw = draw.textlength(badge_txt, font=self.f_badge)
            draw.text((x1 - 62 + (52 - bw) / 2, y0 + 14), badge_txt, font=self.f_badge, fill=bg)

        draw.text(
            (x0 + 12, y0 + 46),
            truncate_px(draw, val_txt, self.f_tile_val, (x1 - x0) - 24),
            font=self.f_tile_val,
            fill=sub_fg if domain not in ("sensor", "weather") else fg,
        )

        if is_ctrl and eid:
            hit_boxes.append(("entity_toggle", (x0, y0, x1, y1), eid))

    def _draw_gauge(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
    ) -> None:
        """Draw a compact horizontal E-Ink gauge card."""
        eid = card.get("entity", "")
        st = states.get(eid)
        friendly = card.get("name") or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
        unit = str(((st or {}).get("attributes") or {}).get("unit_of_measurement", "") or "")
        min_v = float(card.get("min", 0))
        max_v = float(card.get("max", 100))

        draw.rectangle([x0, y0, x1, y1], fill=255, outline=0, width=2)
        draw.text((x0 + 12, y0 + 10), truncate_px(draw, friendly, self.f_tile_name, (x1 - x0) - 24), font=self.f_tile_name, fill=0)

        val_txt = format_state(eid, st)
        draw.text((x0 + 12, y0 + 36), truncate_px(draw, val_txt, self.f_tile_val, (x1 - x0) - 24), font=self.f_tile_val, fill=0)

        ratio = 0.0
        try:
            num = float((st or {}).get("state"))  # type: ignore[arg-type]
            if max_v > min_v:
                ratio = max(0.0, min(1.0, (num - min_v) / (max_v - min_v)))
        except (TypeError, ValueError):
            ratio = 0.0

        bx0, by0, bx1, by1 = x0 + 12, y0 + 65, x1 - 12, y0 + 81
        draw.rectangle([bx0, by0, bx1, by1], fill=240, outline=0, width=2)
        fill_x = bx0 + int(round((bx1 - bx0) * ratio))
        if fill_x > bx0 + 2:
            draw.rectangle([bx0, by0, fill_x, by1], fill=0)

        min_s = format_num(min_v, unit if max_v <= 10 else "")
        max_s = format_num(max_v, "")
        draw.text((bx0, y0 + 84), min_s, font=self.f_small, fill=80)
        mw = draw.textlength(max_s, font=self.f_small)
        draw.text((bx1 - mw, y0 + 84), max_s, font=self.f_small, fill=80)

    def _draw_entities_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        hit_boxes: List[HitBox],
    ) -> int:
        """Draw a compact bordered Entities list card."""
        items = card.get("entities") or []
        if not items:
            return y
        row_h = 28
        hdr_h = 32 if card.get("title") else 8
        avail_rows = max(1, (max_y - y - hdr_h - 14) // row_h)
        shown = items[:avail_rows]
        h = hdr_h + len(shown) * row_h + 8
        x0, x1 = 20, WIDTH - 20

        draw.rectangle([x0, y, x1, y + h], fill=255, outline=0, width=2)
        cy = y + 6
        if card.get("title"):
            draw.rectangle([x0, y, x1, y + 32], fill=236, outline=0, width=2)
            draw.text((x0 + 12, y + 6), truncate_px(draw, card["title"], self.f_sec, x1 - x0 - 24), font=self.f_sec, fill=0)
            cy = y + 36

        for idx, item in enumerate(shown):
            eid = item if isinstance(item, str) else item.get("entity", "")
            custom_name = None if isinstance(item, str) else item.get("name")
            st = states.get(eid)
            name = custom_name or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
            val_txt = format_state(eid, st)

            vw = draw.textlength(val_txt, font=self.f_row_val)
            draw.text((x0 + 12, cy + 4), truncate_px(draw, name, self.f_row, (x1 - x0) - vw - 40), font=self.f_row, fill=40)
            draw.text((x1 - 12 - vw, cy + 4), val_txt, font=self.f_row_val, fill=0)
            if idx < len(shown) - 1:
                draw.line([(x0 + 10, cy + row_h - 1), (x1 - 10, cy + row_h - 1)], fill=220, width=1)
            domain = eid.split(".", 1)[0] if "." in eid else ""
            if domain in TOGGLE_DOMAINS and eid:
                hit_boxes.append(("entity_toggle", (x0, cy, x1, cy + row_h), eid))
            cy += row_h

        return y + h + 10

    def _draw_chart_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        c_idx: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        history_map: Dict[str, List[Tuple[float, float]]],
        chart_hours_overrides: Dict[str, int],
        hit_boxes: List[HitBox],
    ) -> int:
        """Draw a native multi-series monochrome E-Ink line chart."""
        avail_h = max_y - y - 4
        if avail_h < 170:
            return y
        card_h = min(380, avail_h)
        x0, x1 = 20, WIDTH - 20
        y1 = y + card_h

        ctype = card.get("type", "")
        title = card.get("title") or card.get("card_header") or card.get("name") or "Verlauf"
        key = get_chart_key(card, c_idx)
        default_hours = int(card.get("hours_to_show") or 24)
        hours = int(chart_hours_overrides.get(key, default_hours))

        raw_entities = card.get("entities") or ([card["entity"]] if ctype == "sensor" and card.get("entity") else [])
        series_defs: List[Dict[str, Any]] = []
        for idx_s, item in enumerate(raw_entities[:5]):
            eid = item if isinstance(item, str) else item.get("entity", "")
            if not eid:
                continue
            st = states.get(eid)
            sname = (None if isinstance(item, str) else item.get("name")) or (
                ((st or {}).get("attributes") or {}).get("friendly_name") or eid
            )
            pts = history_map.get(eid, [])
            unit = str(((st or {}).get("attributes") or {}).get("unit_of_measurement", "") or "")
            series_defs.append(
                {
                    "eid": eid,
                    "name": sname,
                    "pts": pts,
                    "unit": unit,
                    "style": SERIES_STYLES[idx_s % len(SERIES_STYLES)],
                    "state": st,
                }
            )

        # Outer box + header
        draw.rectangle([x0, y, x1, y1], fill=255, outline=0, width=2)
        draw.rectangle([x0, y, x1, y + 34], fill=236, outline=0, width=2)
        draw.text((x0 + 12, y + 7), truncate_px(draw, title, self.f_sec, x1 - x0 - 160), font=self.f_sec, fill=0)

        hr_lbl = f"[{hours}h · Tippen]"
        hw = draw.textlength(hr_lbl, font=self.f_badge)
        draw.rectangle([x1 - hw - 22, y + 5, x1 - 8, y + 29], fill=0)
        draw.text((x1 - hw - 15, y + 9), hr_lbl, font=self.f_badge, fill=255)
        hit_boxes.append(("chart_hours", (x0, y, x1, y1), key))

        # Legend height calculation
        leg_rows = (len(series_defs) + 1) // 2 if len(series_defs) > 2 else len(series_defs)
        leg_h = max(24, leg_rows * 22 + 10)
        px0, py0 = x0 + 64, y + 46
        px1, py1 = x1 - 16, y1 - leg_h - 24

        all_vals = [v for s in series_defs for (_, v) in s["pts"]]
        now_ep = time.time()
        start_ep = now_ep - hours * 3600

        if not all_vals or py1 <= py0 + 40:
            draw.rectangle([px0, py0, px1, max(py0 + 50, py1)], outline=150, width=1)
            msg = "Keine Verlaufsdaten im Zeitraum"
            mw = draw.textlength(msg, font=self.f_row)
            draw.text((px0 + (px1 - px0 - mw) / 2, (py0 + py1) / 2 - 10), msg, font=self.f_row, fill=90)
        else:
            vmin = min(all_vals)
            vmax = max(all_vals)
            if abs(vmax - vmin) < 0.2:
                vmin -= 1.0
                vmax += 1.0
            else:
                pad = (vmax - vmin) * 0.08
                vmin -= pad
                vmax += pad

            unit_lbl = series_defs[0]["unit"]
            # Grid + Y labels (3 ticks: top, mid, bottom)
            for frac in (0.0, 0.5, 1.0):
                gy = py1 - frac * (py1 - py0)
                _draw_styled_line(draw, (px0, gy), (px1, gy), 1, 180, (4, 4))
                val_tick = vmin + frac * (vmax - vmin)
                lbl = format_num(val_tick, unit_lbl if frac == 1.0 else "")
                lw = draw.textlength(lbl, font=self.f_small)
                draw.text((max(x0 + 4, px0 - lw - 6), gy - 8), lbl, font=self.f_small, fill=50)

            draw.line([(px0, py0), (px0, py1)], fill=0, width=2)
            draw.line([(px0, py1), (px1, py1)], fill=0, width=2)

            # X-axis ticks (-Nh, -N/2h, Jetzt)
            for frac, lbl in ((0.0, f"-{hours}h"), (0.5, f"-{hours // 2}h"), (1.0, "Jetzt")):
                gx = px0 + frac * (px1 - px0)
                draw.line([(gx, py1), (gx, py1 + 4)], fill=0, width=1)
                lw = draw.textlength(lbl, font=self.f_small)
                lx = gx if frac == 0.0 else (gx - lw if frac == 1.0 else gx - lw / 2)
                draw.text((lx, py1 + 6), lbl, font=self.f_small, fill=60)

            # Plot series
            for s in series_defs:
                pts = s["pts"]
                if not pts:
                    continue
                coords: List[Tuple[float, float]] = []
                for ep, val in pts:
                    tx = max(0.0, min(1.0, (ep - start_ep) / max(1.0, now_ep - start_ep)))
                    ty = max(0.0, min(1.0, (val - vmin) / max(1e-6, vmax - vmin)))
                    coords.append((px0 + tx * (px1 - px0), py1 - ty * (py1 - py0)))
                if len(coords) == 1:
                    cx, cy = coords[0]
                    draw.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], fill=s["style"]["color"])
                else:
                    _draw_polyline(draw, coords, s["style"])

        # Legend
        ly = y1 - leg_h + 2
        cols = 2 if len(series_defs) > 2 else 1
        col_w = (x1 - x0 - 24) // cols
        for idx_s, s in enumerate(series_defs):
            col = idx_s % cols
            row = idx_s // cols
            lx0 = x0 + 12 + col * col_w
            ly0 = ly + row * 22
            _draw_styled_line(
                draw,
                (lx0, ly0 + 9),
                (lx0 + 26, ly0 + 9),
                s["style"]["width"],
                s["style"]["color"],
                s["style"]["pattern"],
            )
            cur_val = format_state(s["eid"], s["state"])
            entry_txt = f"{s['name']}: {cur_val}"
            draw.text(
                (lx0 + 32, ly0 + 1),
                truncate_px(draw, entry_txt, self.f_small, col_w - 38),
                font=self.f_small,
                fill=10,
            )

        return y1 + 10
