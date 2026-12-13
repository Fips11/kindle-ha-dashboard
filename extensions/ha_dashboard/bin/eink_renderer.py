#!/usr/bin/env python3
"""Responsive multi-resolution E-Ink renderer for Home Assistant Lovelace views on Kindle."""

from __future__ import annotations

import io
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

import common
import i18n

WIDTH = 758
HEIGHT = 1024

ACTIVE_STATES = {"on", "heat", "heat_cool", "heating", "playing", "home", "open"}
TOGGLE_DOMAINS = {"light", "switch", "fan", "input_boolean", "scene", "script", "automation", "climate"}

HitBox = Tuple[str, Tuple[int, int, int, int], Any]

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


def format_state(
    entity_id: str,
    state_obj: Optional[Dict[str, Any]],
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Format HA state object into compact localized E-Ink display string."""
    if not state_obj:
        return i18n.state_label(lang, "unknown")
    raw = str(state_obj.get("state", "unknown"))
    attrs = state_obj.get("attributes") or {}
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""

    if domain == "weather":
        lbl = i18n.state_label(lang, raw)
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
        lbl = i18n.state_label(lang, raw)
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

    mapped = i18n.state_label(lang, raw)
    if mapped != raw:
        return mapped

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


def _draw_polyline(draw: ImageDraw.ImageDraw, pts: Sequence[Tuple[float, float]], style: Dict[str, Any], width_scale: float = 1.0) -> None:
    """Draw connected line segments with given monochrome style."""
    if len(pts) < 2:
        return
    lw = max(1, int(round(style["width"] * width_scale)))
    pat = [max(1, int(round(p * width_scale))) for p in style["pattern"]] if style["pattern"] else None
    for i in range(len(pts) - 1):
        _draw_styled_line(draw, pts[i], pts[i + 1], lw, style["color"], pat)


class EinkDashboardRenderer:
    """Renders a Home Assistant Lovelace View into a responsive E-Ink PNG with touch hit-boxes."""

    def __init__(self, width: int = WIDTH, height: int = HEIGHT, lang: str = i18n.DEFAULT_LANG) -> None:
        self.width = int(width)
        self.height = int(height)
        self.scale = min(self.width / float(WIDTH), self.height / float(HEIGHT))
        self.lang = i18n.normalize_lang(lang)

        bold_path, reg_path = common.find_font_pair()
        self.f_h1 = common.load_font(bold_path, self._s(24))
        self.f_clock = common.load_font(bold_path, self._s(28))
        self.f_meta = common.load_font(reg_path, self._s(15))
        self.f_tab = common.load_font(bold_path, self._s(18))
        self.f_sec = common.load_font(bold_path, self._s(18))
        self.f_tile_name = common.load_font(bold_path, self._s(18))
        self.f_tile_val = common.load_font(bold_path, self._s(20))
        self.f_row = common.load_font(reg_path, self._s(17))
        self.f_row_val = common.load_font(bold_path, self._s(17))
        self.f_small = common.load_font(reg_path, self._s(14))
        self.f_badge = common.load_font(bold_path, self._s(14))
        self.f_ctrl = common.load_font(bold_path, self._s(17))

    def set_language(self, lang: str) -> None:
        """Update active display language ('en' or 'de')."""
        self.lang = i18n.normalize_lang(lang)

    def _sx(self, px: float) -> int:
        return int(round(px * self.width / float(WIDTH)))

    def _sy(self, py: float) -> int:
        return int(round(py * self.height / float(HEIGHT)))

    def _s(self, px: float) -> int:
        return max(1, int(round(px * self.scale)))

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
        show_controls: bool = True,
    ) -> List[HitBox]:
        """Render view_idx atomically to out_path and return list of touch hit-boxes."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        num_views = max(1, len(views))
        view_idx = max(0, min(view_idx, num_views - 1))
        view = views[view_idx] if views else {"title": "Home Assistant", "cards": []}
        page_word = i18n.t(self.lang, "page")
        page_short = i18n.t(self.lang, "page_short")
        batt_word = i18n.t(self.lang, "battery_short")
        view_title = view.get("title") or view.get("path") or f"{page_word} {view_idx + 1}"
        fl_max = telemetry.get("fl_max", 24)
        bw2 = self._s(2)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        hit_boxes.append(("toggle_controls", (0, 0, self.width, hdr_h), None))
        draw.text((pad_x, self._sy(12)), truncate_px(draw, f"{view_title}", self.f_h1, self._sx(380)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{page_word} {view_idx + 1}/{num_views} · {batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        now_dm = time.strftime(i18n.t(self.lang, "date_fmt"))
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(8)), now_hm, font=self.f_clock, fill=255)
        dw = draw.textlength(now_dm, font=self.f_meta)
        draw.text((self.width - pad_x - dw, self._sy(44)), now_dm, font=self.f_meta, fill=215)

        # 2. Tab Bar
        tab_y0, tab_y1 = self._sy(76), self._sy(118)
        margin_outer = self._sx(16)
        if views:
            gap = self._sx(6)
            usable_w = self.width - 2 * margin_outer - gap * (num_views - 1)
            tab_w = usable_w // num_views
            tx = margin_outer
            for idx, v in enumerate(views):
                tx1 = self.width - margin_outer if idx == num_views - 1 else tx + tab_w
                is_cur = idx == view_idx
                fill_c = 0 if is_cur else 242
                text_c = 255 if is_cur else 20
                draw.rectangle([tx, tab_y0, tx1, tab_y1], fill=fill_c, outline=0, width=bw2)
                t_lbl = truncate_px(draw, v.get("title") or f"{page_short}{idx + 1}", self.f_tab, (tx1 - tx) - self._sx(10))
                lw = draw.textlength(t_lbl, font=self.f_tab)
                draw.text((tx + (tx1 - tx - lw) / 2, tab_y0 + self._sy(10)), t_lbl, font=self.f_tab, fill=text_c)
                hit_boxes.append(("tab", (tx, tab_y0, tx1, tab_y1), idx))
                tx = tx1 + gap

        # 3. Content Area
        y = self._sy(128)
        max_y = self._sy(888 if show_controls else 980)
        margin_c = self._sx(20)
        cards = flatten_view_cards(view)
        pending_tiles: List[Dict[str, Any]] = []
        pending_gauges: List[Dict[str, Any]] = []

        def flush_tiles(is_final: bool = False) -> None:
            nonlocal y
            if not pending_tiles:
                return
            gap_y = self._sy(10)
            tile_h = self._sy(84)
            if is_final:
                rows = (len(pending_tiles) + 1) // 2
                avail = max_y - y - gap_y * max(0, rows - 1)
                if rows > 0 and avail > tile_h * rows:
                    tile_h = max(tile_h, min(self._sy(148), avail // rows))
            gap_x = self._sx(18)
            col_w = (self.width - 2 * margin_c - gap_x) // 2
            for idx_t in range(0, len(pending_tiles), 2):
                if y + tile_h > max_y:
                    break
                pair = pending_tiles[idx_t:idx_t + 2]
                for col, card in enumerate(pair):
                    x0 = margin_c + col * (col_w + gap_x)
                    x1 = x0 + col_w
                    self._draw_tile(draw, x0, y, x1, y + tile_h, card, states, hit_boxes)
                y += tile_h + gap_y
            pending_tiles.clear()

        def flush_gauges() -> None:
            nonlocal y
            if not pending_gauges:
                return
            g_h = self._sy(104)
            gap_x = self._sx(18)
            col_w = (self.width - 2 * margin_c - gap_x) // 2
            for idx_g in range(0, len(pending_gauges), 2):
                if y + g_h > max_y:
                    break
                pair = pending_gauges[idx_g:idx_g + 2]
                for col, card in enumerate(pair):
                    x0 = margin_c + col * (col_w + gap_x)
                    x1 = x0 + col_w
                    self._draw_gauge(draw, x0, y, x1, y + g_h, card, states)
                y += g_h + self._sy(10)
            pending_gauges.clear()

        def is_chart_card(c: Dict[str, Any]) -> bool:
            ct = c.get("type", "")
            return ct in ("history-graph", "statistics-graph", "custom:statistics-graph-chart-card") or (
                ct == "sensor" and c.get("graph") == "line"
            )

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

            if y >= max_y - self._sy(24):
                break

            rem_cards = cards[c_idx + 1:]
            is_last_card = len(rem_cards) == 0

            if ctype == "heading":
                txt = card.get("heading") or ""
                if txt:
                    draw.text((margin_c, y), truncate_px(draw, txt, self.f_sec, self.width - 2 * margin_c), font=self.f_sec, fill=30)
                    draw.line([(margin_c, y + self._sy(24)), (self.width - margin_c, y + self._sy(24))], fill=160, width=1)
                    y += self._sy(30)
            elif ctype in ("entities", "glance"):
                y = self._draw_entities_card(
                    draw, y, max_y, card, states, hit_boxes, is_last_card=is_last_card
                )
            elif is_chart_card(card):
                rem_charts = sum(1 for rc in rem_cards if is_chart_card(rc))
                y = self._draw_chart_card(
                    draw,
                    y,
                    max_y,
                    c_idx,
                    card,
                    states,
                    history_map,
                    chart_hours_overrides,
                    hit_boxes,
                    is_last_card=is_last_card,
                    remaining_charts=rem_charts,
                )

        flush_tiles(is_final=True)
        flush_gauges()

        # 4. Status Toast
        toast_line_y = self._sy(892 if show_controls else 984)
        toast_txt_y = self._sy(897 if show_controls else 990)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self._sx(540)), font=self.f_small, fill=40)
        sync_lbl = f"{i18n.t(self.lang, 'sync')} {ha_sync_str}"
        sw = draw.textlength(sync_lbl, font=self.f_small)
        draw.text((self.width - margin_c - sw, toast_txt_y), sync_lbl, font=self.f_small, fill=70)

        # 5. Bottom Control Bar
        if show_controls:
            by0, by1 = self._sy(924), self._sy(1008)
            specs = [
                ("prev", "«", 68, False),
                ("next", "»", 68, False),
                ("refresh", i18n.t(self.lang, "btn_refresh"), 118, False),
                ("fl_minus", i18n.t(self.lang, "btn_fl_minus"), 106, False),
                ("fl_plus", i18n.t(self.lang, "btn_fl_plus"), 106, False),
                ("clients", i18n.t(self.lang, "btn_clients"), 86, False),
                ("menu", i18n.t(self.lang, "btn_menu"), 138, True),
            ]
            gap_b = self._sx(6)
            bx = margin_outer
            for bid, blbl, bw_base, is_menu in specs:
                bx1 = self.width - margin_outer if bid == "menu" else bx + self._sx(bw_base)
                bg = 232 if is_menu else 255
                draw.rectangle([bx, by0, bx1, by1], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_ctrl, max(self._sx(16), (bx1 - bx) - self._sx(8)))
                lw = draw.textlength(lbl_fit, font=self.f_ctrl)
                draw.text((bx + (bx1 - bx - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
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

        draw.rectangle([x0, y0, x1, y1], fill=bg, outline=0, width=self._s(2))
        friendly = card.get("name") or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
        val_txt = format_state(eid, st, lang=self.lang)

        tile_h = y1 - y0
        extra_y = max(0, tile_h - self._sy(84))
        title_y = y0 + self._sy(12) + extra_y // 3
        badge_y = y0 + self._sy(10) + extra_y // 3
        val_y = y0 + self._sy(46) + (extra_y * 2) // 3

        is_ctrl = domain in TOGGLE_DOMAINS
        badge_txt = (i18n.t(self.lang, "badge_on" if is_active else "badge_off")) if domain in ("light", "switch", "fan", "input_boolean") else None
        title_max = (x1 - x0) - (self._sx(84) if badge_txt else self._sx(24))
        draw.text((x0 + self._sx(12), title_y), truncate_px(draw, friendly, self.f_tile_name, title_max), font=self.f_tile_name, fill=fg)

        if badge_txt:
            bx0 = x1 - self._sx(62)
            bx1 = x1 - self._sx(10)
            draw.rectangle([bx0, badge_y, bx1, badge_y + self._sy(24)], fill=fg)
            bw = draw.textlength(badge_txt, font=self.f_badge)
            draw.text((bx0 + ((bx1 - bx0) - bw) / 2, badge_y + self._sy(4)), badge_txt, font=self.f_badge, fill=bg)

        draw.text(
            (x0 + self._sx(12), val_y),
            truncate_px(draw, val_txt, self.f_tile_val, (x1 - x0) - self._sx(24)),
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
        bw2 = self._s(2)

        draw.rectangle([x0, y0, x1, y1], fill=255, outline=0, width=bw2)
        draw.text((x0 + self._sx(12), y0 + self._sy(10)), truncate_px(draw, friendly, self.f_tile_name, (x1 - x0) - self._sx(24)), font=self.f_tile_name, fill=0)

        val_txt = format_state(eid, st, lang=self.lang)
        draw.text((x0 + self._sx(12), y0 + self._sy(36)), truncate_px(draw, val_txt, self.f_tile_val, (x1 - x0) - self._sx(24)), font=self.f_tile_val, fill=0)

        ratio = 0.0
        try:
            num = float((st or {}).get("state"))  # type: ignore[arg-type]
            if max_v > min_v:
                ratio = max(0.0, min(1.0, (num - min_v) / (max_v - min_v)))
        except (TypeError, ValueError):
            ratio = 0.0

        bx0, by0, bx1, by1 = x0 + self._sx(12), y0 + self._sy(65), x1 - self._sx(12), y0 + self._sy(81)
        draw.rectangle([bx0, by0, bx1, by1], fill=240, outline=0, width=bw2)
        fill_x = bx0 + int(round((bx1 - bx0) * ratio))
        if fill_x > bx0 + self._sx(2):
            draw.rectangle([bx0, by0, fill_x, by1], fill=0)

        min_s = format_num(min_v, unit if max_v <= 10 else "")
        max_s = format_num(max_v, "")
        draw.text((bx0, y0 + self._sy(84)), min_s, font=self.f_small, fill=80)
        mw = draw.textlength(max_s, font=self.f_small)
        draw.text((bx1 - mw, y0 + self._sy(84)), max_s, font=self.f_small, fill=80)

    def _draw_entities_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        hit_boxes: List[HitBox],
        is_last_card: bool = False,
    ) -> int:
        """Draw a compact bordered Entities list card."""
        items = card.get("entities") or []
        if not items:
            return y
        row_h = self._sy(28)
        hdr_h = self._sy(32) if card.get("title") else self._sy(8)
        avail_rows = max(1, (max_y - y - hdr_h - self._sy(14)) // row_h)
        shown = items[:avail_rows]
        if is_last_card and len(shown) == len(items) and len(shown) > 0:
            expanded = (max_y - y - hdr_h - self._sy(14)) // len(shown)
            row_h = max(row_h, min(self._sy(44), expanded))
        h = hdr_h + len(shown) * row_h + self._sy(8)
        x0, x1 = self._sx(20), self.width - self._sx(20)
        bw2 = self._s(2)

        draw.rectangle([x0, y, x1, y + h], fill=255, outline=0, width=bw2)
        cy = y + self._sy(6)
        if card.get("title"):
            draw.rectangle([x0, y, x1, y + self._sy(32)], fill=236, outline=0, width=bw2)
            draw.text((x0 + self._sx(12), y + self._sy(6)), truncate_px(draw, card["title"], self.f_sec, x1 - x0 - self._sx(24)), font=self.f_sec, fill=0)
            cy = y + self._sy(36)

        for idx, item in enumerate(shown):
            eid = item if isinstance(item, str) else item.get("entity", "")
            custom_name = None if isinstance(item, str) else item.get("name")
            st = states.get(eid)
            name = custom_name or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
            val_txt = format_state(eid, st, lang=self.lang)

            vw = draw.textlength(val_txt, font=self.f_row_val)
            text_y = cy + max(self._sy(4), (row_h - self._sy(20)) // 2)
            draw.text((x0 + self._sx(12), text_y), truncate_px(draw, name, self.f_row, (x1 - x0) - vw - self._sx(40)), font=self.f_row, fill=40)
            draw.text((x1 - self._sx(12) - vw, text_y), val_txt, font=self.f_row_val, fill=0)
            if idx < len(shown) - 1:
                draw.line([(x0 + self._sx(10), cy + row_h - 1), (x1 - self._sx(10), cy + row_h - 1)], fill=220, width=1)
            domain = eid.split(".", 1)[0] if "." in eid else ""
            if domain in TOGGLE_DOMAINS and eid:
                hit_boxes.append(("entity_toggle", (x0, cy, x1, cy + row_h), eid))
            cy += row_h

        return y + h + self._sy(10)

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
        is_last_card: bool = False,
        remaining_charts: int = 0,
    ) -> int:
        """Draw a native multi-series monochrome E-Ink line chart."""
        avail_h = max_y - y - self._sy(4)
        if avail_h < self._sy(170):
            return y
        if is_last_card:
            card_h = avail_h
        elif remaining_charts > 0:
            card_h = max(self._sy(180), min(self._sy(420), avail_h // (1 + remaining_charts)))
        else:
            card_h = min(self._sy(380), avail_h)
        x0, x1 = self._sx(20), self.width - self._sx(20)
        y1 = y + card_h
        bw2 = self._s(2)

        ctype = card.get("type", "")
        title = card.get("title") or card.get("card_header") or card.get("name") or i18n.t(self.lang, "chart_default_title")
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
        draw.rectangle([x0, y, x1, y1], fill=255, outline=0, width=bw2)
        draw.rectangle([x0, y, x1, y + self._sy(34)], fill=236, outline=0, width=bw2)
        draw.text((x0 + self._sx(12), y + self._sy(7)), truncate_px(draw, title, self.f_sec, x1 - x0 - self._sx(160)), font=self.f_sec, fill=0)

        hr_lbl = f"[{hours}h · {i18n.t(self.lang, 'chart_tap_hint')}]"
        hw = draw.textlength(hr_lbl, font=self.f_badge)
        draw.rectangle([x1 - hw - self._sx(22), y + self._sy(5), x1 - self._sx(8), y + self._sy(29)], fill=0)
        draw.text((x1 - hw - self._sx(15), y + self._sy(9)), hr_lbl, font=self.f_badge, fill=255)
        hit_boxes.append(("chart_hours", (x0, y, x1, y1), key))

        # Legend height calculation
        leg_rows = (len(series_defs) + 1) // 2 if len(series_defs) > 2 else len(series_defs)
        leg_h = max(self._sy(24), leg_rows * self._sy(22) + self._sy(10))
        px0, py0 = x0 + self._sx(64), y + self._sy(46)
        px1, py1 = x1 - self._sx(16), y1 - leg_h - self._sy(24)

        all_vals = [v for s in series_defs for (_, v) in s["pts"]]
        now_ep = time.time()
        start_ep = now_ep - hours * 3600

        if not all_vals or py1 <= py0 + self._sy(40):
            draw.rectangle([px0, py0, px1, max(py0 + self._sy(50), py1)], outline=150, width=1)
            msg = i18n.t(self.lang, "chart_no_data")
            mw = draw.textlength(msg, font=self.f_row)
            draw.text((px0 + (px1 - px0 - mw) / 2, (py0 + py1) / 2 - self._sy(10)), msg, font=self.f_row, fill=90)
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
            # Grid + Y labels (5 ticks when chart is tall, else 3 ticks)
            grid_pat = (self._s(4), self._s(4))
            y_fracs = (0.0, 0.25, 0.5, 0.75, 1.0) if card_h >= self._sy(440) else (0.0, 0.5, 1.0)
            for frac in y_fracs:
                gy = py1 - frac * (py1 - py0)
                _draw_styled_line(draw, (px0, gy), (px1, gy), 1, 180, grid_pat)
                val_tick = vmin + frac * (vmax - vmin)
                lbl = format_num(val_tick, unit_lbl if frac == 1.0 else "")
                lw = draw.textlength(lbl, font=self.f_small)
                draw.text((max(x0 + self._sx(4), px0 - lw - self._sx(6)), gy - self._sy(8)), lbl, font=self.f_small, fill=50)

            draw.line([(px0, py0), (px0, py1)], fill=0, width=bw2)
            draw.line([(px0, py1), (px1, py1)], fill=0, width=bw2)

            # X-axis ticks (-Nh, -N/2h, Now)
            for frac, lbl in ((0.0, f"-{hours}h"), (0.5, f"-{hours // 2}h"), (1.0, i18n.t(self.lang, "chart_now"))):
                gx = px0 + frac * (px1 - px0)
                draw.line([(gx, py1), (gx, py1 + self._sy(4))], fill=0, width=1)
                lw = draw.textlength(lbl, font=self.f_small)
                lx = gx if frac == 0.0 else (gx - lw if frac == 1.0 else gx - lw / 2)
                draw.text((lx, py1 + self._sy(6)), lbl, font=self.f_small, fill=60)

            # Plot series
            dot_r = self._s(3)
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
                    draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=s["style"]["color"])
                else:
                    _draw_polyline(draw, coords, s["style"], width_scale=self.scale)

        # Legend
        ly = y1 - leg_h + self._sy(2)
        cols = 2 if len(series_defs) > 2 else 1
        col_w = (x1 - x0 - self._sx(24)) // cols
        for idx_s, s in enumerate(series_defs):
            col = idx_s % cols
            row = idx_s // cols
            lx0 = x0 + self._sx(12) + col * col_w
            ly0 = ly + row * self._sy(22)
            _draw_styled_line(
                draw,
                (lx0, ly0 + self._sy(9)),
                (lx0 + self._sx(26), ly0 + self._sy(9)),
                max(1, int(round(s["style"]["width"] * self.scale))),
                s["style"]["color"],
                s["style"]["pattern"],
            )
            cur_val = format_state(s["eid"], s["state"], lang=self.lang)
            entry_txt = f"{s['name']}: {cur_val}"
            draw.text(
                (lx0 + self._sx(32), ly0 + self._sy(1)),
                truncate_px(draw, entry_txt, self.f_small, col_w - self._sx(38)),
                font=self.f_small,
                fill=10,
            )

        return y1 + self._sy(10)

    def render_clients_screen(
        self,
        out_path: str,
        clients: List[Dict[str, Any]],
        filter_mode: str,
        active_ha_url: str,
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render the client IP access control and known-IP HA host switcher screen."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_txt = i18n.t(self.lang, "clients_title")
        draw.text((pad_x, self._sy(12)), truncate_px(draw, title_txt, self.f_h1, self._sx(420)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        now_dm = time.strftime(i18n.t(self.lang, "date_fmt"))
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(8)), now_hm, font=self.f_clock, fill=255)
        dw = draw.textlength(now_dm, font=self.f_meta)
        draw.text((self.width - pad_x - dw, self._sy(44)), now_dm, font=self.f_meta, fill=215)

        # 2. Active HA banner
        ay0, ay1 = self._sy(80), self._sy(124)
        draw.rectangle([margin_outer, ay0, self.width - margin_outer, ay1], fill=244, outline=0, width=bw1)
        ha_lbl = i18n.t(self.lang, "clients_active_ha", url=active_ha_url or "-")
        draw.text(
            (margin_outer + self._sx(12), ay0 + self._sy(12)),
            truncate_px(draw, ha_lbl, self.f_tab, self.width - 2 * margin_outer - self._sx(24)),
            font=self.f_tab,
            fill=10,
        )

        # 3. Filter mode toggle button
        my0, my1 = self._sy(132), self._sy(182)
        is_allowlist = filter_mode == "allowlist"
        mode_bg = 0 if is_allowlist else 242
        mode_fg = 255 if is_allowlist else 0
        draw.rectangle([margin_outer, my0, self.width - margin_outer, my1], fill=mode_bg, outline=0, width=bw2)
        mode_lbl = i18n.t(self.lang, "clients_mode_allowlist" if is_allowlist else "clients_mode_blacklist")
        mode_fit = truncate_px(draw, mode_lbl, self.f_ctrl, self.width - 2 * margin_outer - self._sx(20))
        mlw = draw.textlength(mode_fit, font=self.f_ctrl)
        draw.text((margin_outer + (self.width - 2 * margin_outer - mlw) / 2, my0 + self._sy(14)), mode_fit, font=self.f_ctrl, fill=mode_fg)
        hit_boxes.append(("clients_toggle_mode", (margin_outer, my0, self.width - margin_outer, my1), None))

        # 4. Client / Known HA rows (up to 7 rows fit cleanly above toast bar)
        y = self._sy(194)
        max_y = self._sy(886)
        row_h = self._sy(90)
        row_gap = self._sy(8)
        btn_h = self._sy(62)
        allow_w = self._sx(122)
        use_w = self._sx(122)
        btn_gap = self._sx(8)

        if not clients:
            empty_txt = i18n.t(self.lang, "clients_empty")
            empty_fit = truncate_px(draw, empty_txt, self.f_tab, self.width - 2 * margin_c)
            ew = draw.textlength(empty_fit, font=self.f_tab)
            draw.text(((self.width - ew) / 2, self._sy(380)), empty_fit, font=self.f_tab, fill=90)
        else:
            for item in clients[:7]:
                if y + row_h > max_y:
                    break
                ip = str(item.get("ip") or "")
                allowed = bool(item.get("allowed", True))
                is_active = bool(item.get("is_active_ha", False))
                has_token = bool(item.get("has_token", False))
                age = item.get("last_seen_age_sec")
                ha_url = str(item.get("ha_url") or "")

                ry0, ry1 = y, y + row_h
                card_bg = 255 if allowed else 236
                draw.rectangle(
                    [margin_outer, ry0, self.width - margin_outer, ry1],
                    fill=card_bg,
                    outline=0,
                    width=bw2 if is_active else bw1,
                )

                # Right-side action buttons
                btn_y0 = ry0 + (row_h - btn_h) // 2
                btn_y1 = btn_y0 + btn_h
                ux1 = self.width - margin_outer - self._sx(10)
                ux0 = ux1 - use_w
                ax1 = ux0 - btn_gap
                ax0 = ax1 - allow_w

                # Allow / Block button
                abg = 236 if allowed else 0
                afg = 0 if allowed else 255
                albl = i18n.t(self.lang, "clients_btn_block" if allowed else "clients_btn_allow")
                draw.rectangle([ax0, btn_y0, ax1, btn_y1], fill=abg, outline=0, width=bw2)
                albl_fit = truncate_px(draw, albl, self.f_tab, (ax1 - ax0) - self._sx(10))
                alw = draw.textlength(albl_fit, font=self.f_tab)
                draw.text((ax0 + (ax1 - ax0 - alw) / 2, btn_y0 + self._sy(20)), albl_fit, font=self.f_tab, fill=afg)
                hit_boxes.append(("client_toggle_allow", (ax0, btn_y0, ax1, btn_y1), ip))

                # Use HA / Active HA button
                ubg = 0 if is_active else 255
                ufg = 255 if is_active else 0
                ulbl = i18n.t(self.lang, "clients_btn_active_ha" if is_active else "clients_btn_use_ha")
                draw.rectangle([ux0, btn_y0, ux1, btn_y1], fill=ubg, outline=0, width=bw2)
                ulbl_fit = truncate_px(draw, ulbl, self.f_tab, (ux1 - ux0) - self._sx(10))
                ulw = draw.textlength(ulbl_fit, font=self.f_tab)
                draw.text((ux0 + (ux1 - ux0 - ulw) / 2, btn_y0 + self._sy(20)), ulbl_fit, font=self.f_tab, fill=ufg)
                hit_boxes.append(("client_use_ha", (ux0, btn_y0, ux1, btn_y1), ip))

                # Left-side IP & metadata
                text_x = margin_outer + self._sx(14)
                text_max_w = max(self._sx(80), ax0 - text_x - self._sx(10))
                draw.text((text_x, ry0 + self._sy(10)), truncate_px(draw, ip, self.f_tile_name, text_max_w), font=self.f_tile_name, fill=0)

                status_lbl = i18n.t(self.lang, "clients_allowed" if allowed else "clients_blocked")
                if age is None:
                    age_lbl = i18n.t(self.lang, "clients_not_seen")
                elif int(age) < 60:
                    age_lbl = i18n.t(self.lang, "clients_seen_ago", sec=max(0, int(age)))
                else:
                    age_lbl = i18n.t(self.lang, "clients_seen_min", min=int(age) // 60)
                meta1 = f"{status_lbl} · {age_lbl}"
                draw.text((text_x, ry0 + self._sy(40)), truncate_px(draw, meta1, self.f_small, text_max_w), font=self.f_small, fill=40)

                tok_lbl = i18n.t(self.lang, "clients_token_ok" if has_token else "clients_no_token")
                meta2 = f"{ha_url} · {tok_lbl}" if ha_url else tok_lbl
                draw.text((text_x, ry0 + self._sy(62)), truncate_px(draw, meta2, self.f_small, text_max_w), font=self.f_small, fill=75)

                y = ry1 + row_gap

        # 5. Status Toast
        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        # 6. Bottom Bar (Refresh + Back)
        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(10)
        half_w = (self.width - 2 * margin_outer - gap_b) // 2
        for idx_b, (bid, blbl, bg) in enumerate(
            [
                ("clients_refresh", i18n.t(self.lang, "btn_refresh"), 255),
                ("clients_close", i18n.t(self.lang, "btn_back"), 232),
            ]
        ):
            bx0 = margin_outer + idx_b * (half_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        common.atomic_write_bytes(out_path, buf.getvalue())
        return hit_boxes

    def render_menu_screen(
        self,
        out_path: str,
        info: Dict[str, Any],
        telemetry: Dict[str, Any],
        last_action: str = "",
        submenu: str = "main",
    ) -> List[HitBox]:
        """Render the in-app HA Dashboard menu or Options submenu (keeps :8099 online)."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        is_options = submenu == "options"
        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_txt = i18n.t(self.lang, "menu_options_title" if is_options else "menu_title")
        draw.text((pad_x, self._sy(12)), truncate_px(draw, title_txt, self.f_h1, self._sx(440)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        now_dm = time.strftime(i18n.t(self.lang, "date_fmt"))
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(8)), now_hm, font=self.f_clock, fill=255)
        dw = draw.textlength(now_dm, font=self.f_meta)
        draw.text((self.width - pad_x - dw, self._sy(44)), now_dm, font=self.f_meta, fill=215)

        # 2. Info banner
        iy0, iy1 = self._sy(82), self._sy(126)
        draw.rectangle([margin_outer, iy0, self.width - margin_outer, iy1], fill=244, outline=0, width=bw1)
        info_txt = i18n.t(
            self.lang,
            "menu_info",
            url=info.get("ha_url") or "-",
            dash=info.get("dashboard") or "-",
            ip=info.get("ip") or "-",
        )
        draw.text(
            (margin_outer + self._sx(12), iy0 + self._sy(13)),
            truncate_px(draw, info_txt, self.f_small, self.width - 2 * margin_outer - self._sx(24)),
            font=self.f_small,
            fill=20,
        )

        gap_x = self._sx(14)
        col_w = (self.width - 2 * margin_outer - gap_x) // 2

        if not is_options:
            # 3. Primary "Back to Dashboard" button
            py0, py1 = self._sy(144), self._sy(224)
            draw.rectangle([margin_outer, py0, self.width - margin_outer, py1], fill=0, outline=0, width=bw2)
            back_lbl = i18n.t(self.lang, "menu_back_dash")
            back_fit = truncate_px(draw, back_lbl, self.f_h1, self.width - 2 * margin_outer - self._sx(24))
            blw = draw.textlength(back_fit, font=self.f_h1)
            draw.text(((self.width - blw) / 2, py0 + self._sy(24)), back_fit, font=self.f_h1, fill=255)
            hit_boxes.append(("menu_close", (margin_outer, py0, self.width - margin_outer, py1), None))

            # 4. Main actions 2x2 grid
            main_items = [
                ("menu_sleep", i18n.t(self.lang, "menu_sleep"), 255),
                ("menu_sleep_once", i18n.t(self.lang, "menu_sleep_once"), 255),
                ("menu_clients", i18n.t(self.lang, "menu_clients"), 255),
                ("menu_open_options", i18n.t(self.lang, "menu_options_btn"), 244),
            ]
            my = self._sy(240)
            row_h = self._sy(96)
            row_gap = self._sy(14)
            for idx_m, (bid, blbl, bg) in enumerate(main_items):
                row = idx_m // 2
                col = idx_m % 2
                bx0 = margin_outer + col * (col_w + gap_x)
                bx1 = self.width - margin_outer if col == 1 else bx0 + col_w
                by0_m = my + row * (row_h + row_gap)
                by1_m = by0_m + row_h
                draw.rectangle([bx0, by0_m, bx1, by1_m], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(18))
                lw = draw.textlength(lbl_fit, font=self.f_ctrl)
                draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0_m + self._sy(35)), lbl_fit, font=self.f_ctrl, fill=0)
                hit_boxes.append((bid, (bx0, by0_m, bx1, by1_m), None))

            # 4b. Full-width Wi-Fi 3D Tracking button
            wy0, wy1 = self._sy(462), self._sy(542)
            draw.rectangle([margin_outer, wy0, self.width - margin_outer, wy1], fill=244, outline=0, width=bw2)
            wifi_lbl = i18n.t(self.lang, "menu_wifi_btn")
            wifi_fit = truncate_px(draw, wifi_lbl, self.f_ctrl, self.width - 2 * margin_outer - self._sx(24))
            wlw = draw.textlength(wifi_fit, font=self.f_ctrl)
            draw.text(((self.width - wlw) / 2, wy0 + self._sy(28)), wifi_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append(("menu_open_wifi", (margin_outer, wy0, self.width - margin_outer, wy1), None))

            # 5. Full-width Exit App (KUAL) button
            ey0, ey1 = self._sy(560), self._sy(638)
            draw.rectangle([margin_outer, ey0, self.width - margin_outer, ey1], fill=232, outline=0, width=bw2)
            exit_lbl = i18n.t(self.lang, "menu_exit_kual")
            exit_fit = truncate_px(draw, exit_lbl, self.f_ctrl, self.width - 2 * margin_outer - self._sx(24))
            elw = draw.textlength(exit_fit, font=self.f_ctrl)
            draw.text(((self.width - elw) / 2, ey0 + self._sy(28)), exit_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append(("menu_exit", (margin_outer, ey0, self.width - margin_outer, ey1), None))

            ay0, ay1 = self._sy(658), self._sy(708)
            bottom_buttons = [
                ("menu_refresh", i18n.t(self.lang, "btn_refresh"), 255),
                ("menu_close", i18n.t(self.lang, "btn_back"), 232),
            ]
        else:
            # Options submenu: 2x4 grid of settings + full-width Restart Kindle button
            on_txt = i18n.t(self.lang, "badge_on")
            off_txt = i18n.t(self.lang, "badge_off")
            upstart_lbl = i18n.t(
                self.lang, "menu_upstart_on" if info.get("upstart_installed") else "menu_upstart_off"
            )
            opt_items = [
                ("menu_toggle_lang", i18n.t(self.lang, "menu_lang", lang=self.lang.upper()), 255),
                (
                    "menu_toggle_controls",
                    i18n.t(self.lang, "menu_controls", state=on_txt if info.get("show_controls", True) else off_txt),
                    255,
                ),
                (
                    "menu_toggle_autostart",
                    i18n.t(self.lang, "menu_autostart", state=on_txt if info.get("autostart") else off_txt),
                    255,
                ),
                ("menu_toggle_upstart", upstart_lbl, 255),
                ("menu_enroll_pattern", i18n.t(self.lang, "menu_set_pattern"), 255),
                ("menu_clear_pattern", i18n.t(self.lang, "menu_clear_pattern"), 255),
                ("menu_cycle_lock", i18n.t(self.lang, "menu_lock", mode=info.get("lock_mode") or "off"), 255),
                (
                    "menu_toggle_remote_update",
                    i18n.t(
                        self.lang,
                        "menu_remote_update",
                        state=on_txt if info.get("remote_update_enabled") else off_txt,
                    ),
                    255,
                ),
            ]
            oy = self._sy(140)
            opt_h = self._sy(92)
            opt_gap = self._sy(12)
            for idx_o, (bid, blbl, bg) in enumerate(opt_items):
                row = idx_o // 2
                col = idx_o % 2
                bx0 = margin_outer + col * (col_w + gap_x)
                bx1 = self.width - margin_outer if col == 1 else bx0 + col_w
                by0_o = oy + row * (opt_h + opt_gap)
                by1_o = by0_o + opt_h
                draw.rectangle([bx0, by0_o, bx1, by1_o], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(18))
                lw = draw.textlength(lbl_fit, font=self.f_ctrl)
                draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0_o + self._sy(34)), lbl_fit, font=self.f_ctrl, fill=0)
                hit_boxes.append((bid, (bx0, by0_o, bx1, by1_o), None))

            # Full-width Restart Kindle button
            ry0, ry1 = self._sy(558), self._sy(638)
            draw.rectangle([margin_outer, ry0, self.width - margin_outer, ry1], fill=240, outline=0, width=bw2)
            reb_lbl = i18n.t(self.lang, "menu_reboot")
            reb_fit = truncate_px(draw, reb_lbl, self.f_ctrl, self.width - 2 * margin_outer - self._sx(24))
            rlw = draw.textlength(reb_fit, font=self.f_ctrl)
            draw.text(((self.width - rlw) / 2, ry0 + self._sy(28)), reb_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append(("menu_reboot", (margin_outer, ry0, self.width - margin_outer, ry1), None))

            ay0, ay1 = self._sy(662), self._sy(712)
            bottom_buttons = [
                ("menu_back_main", i18n.t(self.lang, "menu_back_main"), 255),
                ("menu_close", i18n.t(self.lang, "btn_back"), 232),
            ]

        # Online API indicator
        draw.rectangle([margin_outer, ay0, self.width - margin_outer, ay1], fill=248, outline=160, width=bw1)
        api_lbl = i18n.t(self.lang, "menu_api_online")
        api_fit = truncate_px(draw, api_lbl, self.f_small, self.width - 2 * margin_outer - self._sx(20))
        alw = draw.textlength(api_fit, font=self.f_small)
        draw.text(((self.width - alw) / 2, ay0 + self._sy(16)), api_fit, font=self.f_small, fill=55)

        # Status Toast
        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        # Bottom Bar
        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(10)
        half_w = (self.width - 2 * margin_outer - gap_b) // 2
        for idx_b, (bid, blbl, bg) in enumerate(bottom_buttons):
            bx0 = margin_outer + idx_b * (half_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        common.atomic_write_bytes(out_path, buf.getvalue())
        return hit_boxes

    def render_wifi_tracking_screen(
        self,
        out_path: str,
        wifi_info: Dict[str, Any],
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render the dedicated bundled Wi-Fi 3D Tracking & Calibration submenu."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_txt = i18n.t(self.lang, "menu_wifi_title")
        draw.text((pad_x, self._sy(12)), truncate_px(draw, title_txt, self.f_h1, self._sx(440)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        now_dm = time.strftime(i18n.t(self.lang, "date_fmt"))
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(8)), now_hm, font=self.f_clock, fill=255)
        dw = draw.textlength(now_dm, font=self.f_meta)
        draw.text((self.width - pad_x - dw, self._sy(44)), now_dm, font=self.f_meta, fill=215)

        # 2. Live 3D position status banner
        pos = wifi_info.get("pos") or {}
        enabled = bool(wifi_info.get("enabled", False))
        cal_lvl = str(pos.get("calibration_level") or "uncalibrated")
        state_key = (
            "wifi_state_off"
            if not enabled
            else (
                "wifi_state_full_3d"
                if cal_lvl == "full_3d"
                else ("wifi_state_partial_2d" if cal_lvl == "partial_2d" else "wifi_state_uncalibrated")
            )
        )
        state_lbl = i18n.t(self.lang, state_key)
        iy0, iy1 = self._sy(82), self._sy(130)
        draw.rectangle([margin_outer, iy0, self.width - margin_outer, iy1], fill=244, outline=0, width=bw1)
        if pos and pos.get("x") is not None:
            pos_txt = i18n.t(
                self.lang,
                "wifi_pos_banner",
                x=f"{float(pos['x']):.2f}",
                y=f"{float(pos['y']):.2f}",
                z=f"{float(pos['z']):.2f}",
                dev=f"{float(pos.get('deviation_m', 0.0)):.2f}",
                state=state_lbl,
            )
        else:
            pos_txt = i18n.t(self.lang, "wifi_pos_none", state=state_lbl)
        draw.text(
            (margin_outer + self._sx(12), iy0 + self._sy(15)),
            truncate_px(draw, pos_txt, self.f_small, self.width - 2 * margin_outer - self._sx(24)),
            font=self.f_small,
            fill=0,
        )

        # 3. Settings row (3 buttons: Track ON/OFF, Interval, Sleep Scan)
        on_txt = i18n.t(self.lang, "badge_on")
        off_txt = i18n.t(self.lang, "badge_off")
        int_sec = int(wifi_info.get("interval_sec") or 60)
        int_lbl = f"{int_sec}s" if int_sec < 60 else f"{int_sec // 60}m"
        sleep_on = bool(wifi_info.get("sleep_enabled", False))

        sy0, sy1 = self._sy(142), self._sy(210)
        gap_s = self._sx(10)
        w3 = (self.width - 2 * margin_outer - 2 * gap_s) // 3
        top_btns = [
            ("wifi_toggle_enabled", i18n.t(self.lang, "wifi_btn_track", state=on_txt if enabled else off_txt), 0 if enabled else 255),
            ("wifi_cycle_interval", i18n.t(self.lang, "wifi_btn_interval", lbl=int_lbl), 255),
            ("wifi_toggle_sleep", i18n.t(self.lang, "wifi_btn_sleep", state=on_txt if sleep_on else off_txt), 236 if sleep_on else 255),
        ]
        for idx_s, (bid, blbl, bg) in enumerate(top_btns):
            bx0 = margin_outer + idx_s * (w3 + gap_s)
            bx1 = self.width - margin_outer if idx_s == 2 else bx0 + w3
            draw.rectangle([bx0, sy0, bx1, sy1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(12))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, sy0 + self._sy(22)), lbl_fit, font=self.f_ctrl, fill=255 if bg == 0 else 0)
            hit_boxes.append((bid, (bx0, sy0, bx1, sy1), None))

        # 3b. Calibration Checklist Strip (minimum requirements; unlimited extra points allowed)
        chk = wifi_info.get("checklist") or {}
        cky0, cky1 = self._sy(216), self._sy(252)
        draw.rectangle([margin_outer, cky0, self.width - margin_outer, cky1], fill=244, outline=120, width=bw1)
        chk_txt = i18n.t(
            self.lang,
            "wifi_chk_line",
            r="✓" if chk.get("has_router") else "○",
            a="✓" if chk.get("has_axis") else "○",
            p="✓" if chk.get("points_ok") else "○",
            n=int(chk.get("points_count") or len(wifi_info.get("points") or [])),
            h="✓" if chk.get("heights_ok") else "○",
            hn=int(chk.get("heights_count") or 0),
        )
        draw.text(
            (margin_outer + self._sx(12), cky0 + self._sy(9)),
            truncate_px(draw, chk_txt, self.f_small, self.width - 2 * margin_outer - self._sx(24)),
            font=self.f_small,
            fill=0,
        )

        # 4. Guided Capture Panel (either Active Capture Step or Idle Launch Controls)
        cap = wifi_info.get("capture") or {}
        cy0, cy1 = self._sy(260), self._sy(462)
        draw.rectangle([margin_outer, cy0, self.width - margin_outer, cy1], fill=250, outline=0, width=bw2)

        if cap.get("active"):
            msg = str(cap.get("message") or "")
            max_w = self.width - 2 * margin_outer - self._sx(28)
            words = msg.split()
            lines: List[str] = []
            cur_line = ""
            for w in words:
                cand = (cur_line + " " + w).strip()
                if draw.textlength(cand, font=self.f_ctrl) <= max_w or not cur_line:
                    cur_line = cand
                else:
                    lines.append(cur_line)
                    cur_line = w
            if cur_line:
                lines.append(cur_line)
            for li, ln in enumerate(lines[:3]):
                draw.text((margin_outer + self._sx(14), cy0 + self._sy(16 + li * 30)), ln, font=self.f_ctrl, fill=0)

            phase = str(cap.get("phase") or "")
            by_c0, by_c1 = self._sy(374), self._sy(444)
            if phase == "waiting_step":
                c_btns = [
                    ("wifi_capture_next", i18n.t(self.lang, "wifi_btn_step_go"), 0),
                    ("wifi_capture_cancel", i18n.t(self.lang, "cancel"), 232),
                ]
            elif phase == "waiting_upright":
                c_btns = [
                    ("wifi_capture_upright", i18n.t(self.lang, "wifi_btn_upright"), 255),
                    ("wifi_capture_finish", i18n.t(self.lang, "wifi_btn_finish"), 0),
                    ("wifi_capture_cancel", i18n.t(self.lang, "cancel"), 232),
                ]
            else:
                c_btns = [("wifi_capture_cancel", i18n.t(self.lang, "cancel"), 232)]

            n_cb = len(c_btns)
            cb_gap = self._sx(10)
            cb_w = (self.width - 2 * margin_outer - self._sx(28) - (n_cb - 1) * cb_gap) // n_cb
            for i_cb, (bid, blbl, bg) in enumerate(c_btns):
                bx0 = margin_outer + self._sx(14) + i_cb * (cb_w + cb_gap)
                bx1 = self.width - margin_outer - self._sx(14) if i_cb == n_cb - 1 else bx0 + cb_w
                draw.rectangle([bx0, by_c0, bx1, by_c1], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(10))
                lw = draw.textlength(lbl_fit, font=self.f_ctrl)
                draw.text((bx0 + (bx1 - bx0 - lw) / 2, by_c0 + self._sy(22)), lbl_fit, font=self.f_ctrl, fill=255 if bg == 0 else 0)
                hit_boxes.append((bid, (bx0, by_c0, bx1, by_c1), None))
        else:
            role_key = str(wifi_info.get("capture_role") or "none")
            role_lbl_map = {
                "none": "wifi_role_none",
                "router": "wifi_role_router",
                "+x": "wifi_role_px",
                "-x": "wifi_role_nx",
                "+y": "wifi_role_py",
                "-y": "wifi_role_ny",
            }
            role_txt = i18n.t(self.lang, "wifi_role_btn", role=i18n.t(self.lang, role_lbl_map.get(role_key, "wifi_role_none")))
            ry0, ry1 = self._sy(268), self._sy(316)
            draw.rectangle([margin_outer + self._sx(12), ry0, self.width - margin_outer - self._sx(12), ry1], fill=255, outline=0, width=bw1)
            r_fit = truncate_px(draw, role_txt, self.f_ctrl, self.width - 2 * margin_outer - self._sx(40))
            rlw = draw.textlength(r_fit, font=self.f_ctrl)
            draw.text(((self.width - rlw) / 2, ry0 + self._sy(13)), r_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append(("wifi_cycle_role", (margin_outer + self._sx(12), ry0, self.width - margin_outer - self._sx(12), ry1), None))

            hint_txt = i18n.t(self.lang, "wifi_hint_setup")
            draw.text(
                (margin_outer + self._sx(14), self._sy(323)),
                truncate_px(draw, hint_txt, self.f_small, self.width - 2 * margin_outer - self._sx(28)),
                font=self.f_small,
                fill=50,
            )

            gap_m = self._sx(12)
            inner_x0 = margin_outer + self._sx(12)
            inner_x1 = self.width - margin_outer - self._sx(12)
            mw = (inner_x1 - inner_x0 - gap_m) // 2
            my0, my1 = self._sy(350), self._sy(452)
            cap_modes = [
                ("wifi_start_simple", i18n.t(self.lang, "wifi_btn_simple"), i18n.t(self.lang, "wifi_btn_simple_sub"), 255),
                ("wifi_start_rotation", i18n.t(self.lang, "wifi_btn_rot"), i18n.t(self.lang, "wifi_btn_rot_sub"), 240),
            ]
            for im, (bid, blbl, bsub, bg) in enumerate(cap_modes):
                bx0 = inner_x0 + im * (mw + gap_m)
                bx1 = inner_x1 if im == 1 else bx0 + mw
                draw.rectangle([bx0, my0, bx1, my1], fill=bg, outline=0, width=bw2)
                t_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(14))
                tw = draw.textlength(t_fit, font=self.f_ctrl)
                draw.text((bx0 + (bx1 - bx0 - tw) / 2, my0 + self._sy(24)), t_fit, font=self.f_ctrl, fill=0)
                s_fit = truncate_px(draw, bsub, self.f_small, (bx1 - bx0) - self._sx(14))
                sw = draw.textlength(s_fit, font=self.f_small)
                draw.text((bx0 + (bx1 - bx0 - sw) / 2, my0 + self._sy(64)), s_fit, font=self.f_small, fill=55)
                hit_boxes.append((bid, (bx0, my0, bx1, my1), None))

        # 5. Recorded Points Table (variable count, paginated 4 per page, visible type + Delete button)
        pts: List[Dict[str, Any]] = list(wifi_info.get("points") or [])
        page_idx = max(0, int(wifi_info.get("points_page") or 0))
        per_page = 4
        total_pages = max(1, (len(pts) + per_page - 1) // per_page)
        page_idx = min(page_idx, total_pages - 1)
        vis_pts = pts[page_idx * per_page : (page_idx + 1) * per_page]

        ly = self._sy(474)
        hdr_lbl = f"Points ({len(pts)}) · {page_idx + 1}/{total_pages}" if self.lang == "en" else f"Messpunkte ({len(pts)}) · {page_idx + 1}/{total_pages}"
        draw.text((margin_outer, ly), hdr_lbl, font=self.f_meta, fill=40)
        if total_pages > 1:
            pbtn_w = self._sx(68)
            pbtn_h = self._sy(32)
            px_next = self.width - margin_outer - pbtn_w
            px_prev = px_next - self._sx(8) - pbtn_w
            for p_act, p_sym, px0 in (("wifi_pts_prev", "«", px_prev), ("wifi_pts_next", "»", px_next)):
                draw.rectangle([px0, ly - self._sy(4), px0 + pbtn_w, ly - self._sy(4) + pbtn_h], fill=244, outline=0, width=bw1)
                sw = draw.textlength(p_sym, font=self.f_ctrl)
                draw.text((px0 + (pbtn_w - sw) / 2, ly - self._sy(2)), p_sym, font=self.f_ctrl, fill=0)
                hit_boxes.append((p_act, (px0, ly - self._sy(4), px0 + pbtn_w, ly - self._sy(4) + pbtn_h), None))

        row_y = self._sy(512)
        row_h = self._sy(84)
        row_gap = self._sy(10)
        del_w = self._sx(104)
        del_lbl = i18n.t(self.lang, "wifi_btn_delete")
        mode_map = {
            "simple": i18n.t(self.lang, "wifi_mode_simple"),
            "rotation_90": i18n.t(self.lang, "wifi_mode_rot90"),
            "rotation_90_upright": i18n.t(self.lang, "wifi_mode_rot90u"),
        }

        if not vis_pts:
            draw.rectangle([margin_outer, row_y, self.width - margin_outer, row_y + row_h], fill=248, outline=150, width=bw1)
            empty_txt = i18n.t(self.lang, "wifi_pts_empty")
            draw.text((margin_outer + self._sx(14), row_y + self._sy(30)), truncate_px(draw, empty_txt, self.f_small, self.width - 2 * margin_outer - self._sx(28)), font=self.f_small, fill=60)
        else:
            for ip, pt in enumerate(vis_pts):
                ry_p0 = row_y + ip * (row_h + row_gap)
                ry_p1 = ry_p0 + row_h
                draw.rectangle([margin_outer, ry_p0, self.width - margin_outer, ry_p1], fill=255, outline=0, width=bw1)
                m_lbl = mode_map.get(str(pt.get("mode", "simple")), "Simple")
                ax_tag = ""
                if pt.get("is_router"):
                    ax_tag = " · [0,0,0]"
                elif pt.get("axis_lock") and pt.get("axis_lock") != "none":
                    ax_tag = f" · [{pt['axis_lock']}]"
                line1 = f"{pt.get('name', pt.get('id'))}  [{m_lbl}]{ax_tag}"
                if pt.get("x") is not None and pt.get("y") is not None:
                    z_v = pt.get("z") if pt.get("z") is not None else 0.0
                    line2 = f"X={float(pt['x']):.2f}m  Y={float(pt['y']):.2f}m  Z={float(z_v):.2f}m  ({pt.get('bursts', 1)}×)"
                else:
                    line2 = f"HA: x/y/z offen · {pt.get('bursts', 1)} Bursts"
                txt_max = self.width - 2 * margin_outer - del_w - self._sx(26)
                draw.text((margin_outer + self._sx(12), ry_p0 + self._sy(12)), truncate_px(draw, line1, self.f_ctrl, txt_max), font=self.f_ctrl, fill=0)
                draw.text((margin_outer + self._sx(12), ry_p0 + self._sy(48)), truncate_px(draw, line2, self.f_small, txt_max), font=self.f_small, fill=60)

                dx1 = self.width - margin_outer - self._sx(8)
                dx0 = dx1 - del_w
                dy0 = ry_p0 + self._sy(14)
                dy1 = ry_p1 - self._sy(14)
                # Tap left side of row to open E-Ink distance/height numpad for this point
                hit_boxes.append(("wifi_edit_point", (margin_outer, ry_p0, dx0 - self._sx(6), ry_p1), str(pt.get("id") or "")))
                draw.rectangle([dx0, dy0, dx1, dy1], fill=232, outline=0, width=bw1)
                dlw = draw.textlength(del_lbl, font=self.f_small)
                draw.text((dx0 + (del_w - dlw) / 2, dy0 + self._sy(16)), del_lbl, font=self.f_small, fill=0)
                hit_boxes.append(("wifi_delete_point", (dx0, dy0, dx1, dy1), str(pt.get("id") or "")))

        # 6. Status Toast + Bottom Bar
        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(10)
        half_w = (self.width - 2 * margin_outer - gap_b) // 2
        bottom_buttons = [
            ("menu_back_main", i18n.t(self.lang, "menu_back_main"), 255),
            ("menu_close", i18n.t(self.lang, "btn_back"), 232),
        ]
        for idx_b, (bid, blbl, bg) in enumerate(bottom_buttons):
            bx0 = margin_outer + idx_b * (half_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        common.atomic_write_bytes(out_path, buf.getvalue())
        return hit_boxes

    def render_wifi_numpad_screen(
        self,
        out_path: str,
        pad_info: Dict[str, Any],
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render finger-friendly E-Ink numpad to enter distance (A<->B) and height Z (m)."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_txt = i18n.t(self.lang, "wifi_pad_title", name=pad_info.get("point_name") or "Punkt")
        draw.text((pad_x, self._sy(12)), truncate_px(draw, title_txt, self.f_h1, self._sx(460)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(16)), now_hm, font=self.f_clock, fill=255)

        # 2. Hint + Reference point switcher (From: Router / Spot X)
        draw.text(
            (margin_outer, self._sy(84)),
            truncate_px(draw, i18n.t(self.lang, "wifi_pad_hint"), self.f_small, self.width - 2 * margin_outer),
            font=self.f_small,
            fill=40,
        )
        ref_name = str(pad_info.get("ref_name") or "—")
        ry0, ry1 = self._sy(118), self._sy(180)
        draw.rectangle([margin_outer, ry0, self.width - margin_outer, ry1], fill=244, outline=0, width=bw2)
        ref_txt = i18n.t(self.lang, "wifi_pad_ref", ref=ref_name)
        ref_fit = truncate_px(draw, ref_txt, self.f_ctrl, self.width - 2 * margin_outer - self._sx(24))
        rlw = draw.textlength(ref_fit, font=self.f_ctrl)
        draw.text(((self.width - rlw) / 2, ry0 + self._sy(18)), ref_fit, font=self.f_ctrl, fill=0)
        hit_boxes.append(("wifi_pad_cycle_ref", (margin_outer, ry0, self.width - margin_outer, ry1), None))

        # 3. Two clickable input fields: Distance (m) | Height Z (m)
        active_field = str(pad_info.get("active_field") or "dist")
        dist_val = str(pad_info.get("dist_str") or "")
        z_val = str(pad_info.get("z_str") or "")
        fy0, fy1 = self._sy(196), self._sy(276)
        gap_f = self._sx(12)
        fw = (self.width - 2 * margin_outer - gap_f) // 2
        fields = [
            ("wifi_pad_field_dist", i18n.t(self.lang, "wifi_pad_dist", val=dist_val or "—"), active_field == "dist"),
            ("wifi_pad_field_z", i18n.t(self.lang, "wifi_pad_z", val=z_val or "—"), active_field == "z"),
        ]
        for idx_f, (fid, flbl, is_act) in enumerate(fields):
            fx0 = margin_outer + idx_f * (fw + gap_f)
            fx1 = self.width - margin_outer if idx_f == 1 else fx0 + fw
            draw.rectangle([fx0, fy0, fx1, fy1], fill=0 if is_act else 255, outline=0, width=bw2)
            f_fit = truncate_px(draw, flbl, self.f_ctrl, (fx1 - fx0) - self._sx(14))
            flw = draw.textlength(f_fit, font=self.f_ctrl)
            draw.text((fx0 + (fx1 - fx0 - flw) / 2, fy0 + self._sy(28)), f_fit, font=self.f_ctrl, fill=255 if is_act else 0)
            hit_boxes.append((fid, (fx0, fy0, fx1, fy1), None))

        # 4. 4x3 Numpad Grid + Backspace/Clear
        keys = [
            ["7", "8", "9"],
            ["4", "5", "6"],
            ["1", "2", "3"],
            ["-", "0", "."],
        ]
        gy0 = self._sy(296)
        gap_k = self._sx(12)
        kh = self._sy(110)
        kw = (self.width - 2 * margin_outer - 2 * gap_k) // 3
        for r_i, row in enumerate(keys):
            for c_i, ch in enumerate(row):
                kx0 = margin_outer + c_i * (kw + gap_k)
                kx1 = self.width - margin_outer if c_i == 2 else kx0 + kw
                ky0 = gy0 + r_i * (kh + gap_k)
                ky1 = ky0 + kh
                draw.rectangle([kx0, ky0, kx1, ky1], fill=255, outline=0, width=bw2)
                klw = draw.textlength(ch, font=self.f_h1)
                draw.text((kx0 + (kx1 - kx0 - klw) / 2, ky0 + self._sy(36)), ch, font=self.f_h1, fill=0)
                hit_boxes.append(("wifi_pad_key", (kx0, ky0, kx1, ky1), ch))

        # Backspace + Clear row
        by_bk0, by_bk1 = self._sy(790), self._sy(866)
        half_w = (self.width - 2 * margin_outer - gap_f) // 2
        for idx_k, (bid, blbl, bg) in enumerate((("wifi_pad_bksp", "⌫", 244), ("wifi_pad_clear", "C", 244))):
            kx0 = margin_outer + idx_k * (half_w + gap_f)
            kx1 = self.width - margin_outer if idx_k == 1 else kx0 + half_w
            draw.rectangle([kx0, by_bk0, kx1, by_bk1], fill=bg, outline=0, width=bw2)
            klw = draw.textlength(blbl, font=self.f_ctrl)
            draw.text((kx0 + (kx1 - kx0 - klw) / 2, by_bk0 + self._sy(24)), blbl, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (kx0, by_bk0, kx1, by_bk1), None))

        # Toast + Bottom Save / Later buttons
        toast_line_y = self._sy(892)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, self._sy(897)), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        by0, by1 = self._sy(924), self._sy(1008)
        for idx_b, (bid, blbl, bg) in enumerate(
            (("wifi_pad_save", i18n.t(self.lang, "wifi_pad_save"), 0), ("wifi_pad_skip", i18n.t(self.lang, "wifi_pad_skip"), 232))
        ):
            bx0 = margin_outer + idx_b * (half_w + gap_f)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=255 if bg == 0 else 0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        common.atomic_write_bytes(out_path, buf.getvalue())
        return hit_boxes
