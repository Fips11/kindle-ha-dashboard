#!/usr/bin/env python3
"""Responsive multi-resolution E-Ink renderer for Home Assistant Lovelace views on Kindle."""

from __future__ import annotations

import io
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

import common
import gesture_engine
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
    while len(s) > 1 and draw.textlength(s + "â€¦", font=font) > max_px:
        s = s[:-1]
    return (s + "â€¦") if s else ""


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
        self.f_pin = common.load_font(bold_path, self._s(88))
        self.f_pin_sub = common.load_font(bold_path, self._s(30))

    def set_language(self, lang: str) -> None:
        """Update active display language ('en' or 'de')."""
        self.lang = i18n.normalize_lang(lang)

    def _sx(self, px: float) -> int:
        return int(round(px * self.width / float(WIDTH)))

    def _sy(self, py: float) -> int:
        return int(round(py * self.height / float(HEIGHT)))

    def _s(self, px: float) -> int:
        return max(1, int(round(px * self.scale)))

    @staticmethod
    def _save_png(img: Image.Image, out_path: str) -> None:
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        common.atomic_write_bytes(out_path, buf.getvalue())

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
                ("prev", "«", 76, False),
                ("next", "»", 76, False),
                ("refresh", i18n.t(self.lang, "btn_refresh"), 140, False),
                ("fl_minus", i18n.t(self.lang, "btn_fl_minus"), 124, False),
                ("fl_plus", i18n.t(self.lang, "btn_fl_plus"), 124, False),
                ("menu", i18n.t(self.lang, "btn_menu"), 156, True),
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

        self._save_png(img, out_path)
        return hit_boxes
    def render_gestures_screen(
        self,
        out_path: str,
        store: Dict[str, Any],
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render the Gestures & Sliders management screen."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        draw.text((pad_x, self._sy(12)), truncate_px(draw, i18n.t(self.lang, "gestures_title"), self.f_h1, self._sx(440)), font=self.f_h1, fill=255)
        draw.text(
            (pad_x, self._sy(44)),
            f"{batt_word} {telemetry.get('batt', '?')} · FL {telemetry.get('fl', '?')}/{fl_max}",
            font=self.f_meta,
            fill=215,
        )
        now_hm = time.strftime("%H:%M")
        cw = draw.textlength(now_hm, font=self.f_clock)
        draw.text((self.width - pad_x - cw, self._sy(16)), now_hm, font=self.f_clock, fill=255)

        items: List[Tuple[str, Dict[str, Any]]] = []
        for tpl in store.get("templates") or []:
            items.append(("template", tpl))
        for sl in store.get("sliders") or []:
            items.append(("slider", sl))

        y = self._sy(88)
        row_h = self._sy(96)
        row_gap = self._sy(10)
        on_txt = i18n.t(self.lang, "badge_on")
        off_txt = i18n.t(self.lang, "badge_off")

        if not items:
            empty_lbl = i18n.t(self.lang, "gestures_empty")
            ew = draw.textlength(empty_lbl, font=self.f_ctrl)
            draw.text(((self.width - ew) / 2, self._sy(320)), empty_lbl, font=self.f_ctrl, fill=90)
        else:
            for item_type, item in items[:7]:
                gid = str(item.get("id") or "")
                name = str(item.get("name") or gid)
                enabled = bool(item.get("enabled", True))
                ry0, ry1 = y, y + row_h
                draw.rectangle([margin_outer, ry0, self.width - margin_outer, ry1], fill=255 if enabled else 246, outline=0, width=bw2)

                if item_type == "template":
                    scnt = len(item.get("samples") or [])
                    sub_state = i18n.t(self.lang, "gestures_samples", n=scnt) if scnt > 0 else i18n.t(self.lang, "gestures_untrained")
                    sub_lbl = f"{i18n.t(self.lang, 'gestures_kind_gesture')} · {sub_state} · {item.get('action') or 'ha_event'}"
                else:
                    sub_lbl = f"{i18n.t(self.lang, 'gestures_kind_slider')} · {item.get('kind') or 'circle'} -> {item.get('target') or 'ha_entity'}"

                btn_w = self._sx(94)
                btn_gap = self._sx(8)
                del_x1 = self.width - margin_outer - self._sx(10)
                del_x0 = del_x1 - btn_w
                tog_x1 = del_x0 - btn_gap
                tog_x0 = tog_x1 - btn_w
                right_limit = tog_x0 - self._sx(10)

                if item_type == "template":
                    trn_x1 = tog_x0 - btn_gap
                    trn_x0 = trn_x1 - btn_w
                    right_limit = trn_x0 - self._sx(10)
                    by_t0, by_t1 = ry0 + self._sy(16), ry1 - self._sy(16)
                    draw.rectangle([trn_x0, by_t0, trn_x1, by_t1], fill=242, outline=0, width=bw1)
                    tlbl = truncate_px(draw, i18n.t(self.lang, "gestures_btn_train"), self.f_small, btn_w - self._sx(8))
                    tw = draw.textlength(tlbl, font=self.f_small)
                    draw.text((trn_x0 + (btn_w - tw) / 2, ry0 + self._sy(38)), tlbl, font=self.f_small, fill=0)
                    hit_boxes.append(("gesture_train", (trn_x0, by_t0, trn_x1, by_t1), gid))

                by_b0, by_b1 = ry0 + self._sy(16), ry1 - self._sy(16)
                draw.rectangle([tog_x0, by_b0, tog_x1, by_b1], fill=0 if enabled else 255, outline=0, width=bw1)
                tgl_lbl = on_txt if enabled else off_txt
                tgw = draw.textlength(tgl_lbl, font=self.f_small)
                draw.text((tog_x0 + (btn_w - tgw) / 2, ry0 + self._sy(38)), tgl_lbl, font=self.f_small, fill=255 if enabled else 0)
                hit_boxes.append(("gesture_toggle", (tog_x0, by_b0, tog_x1, by_b1), gid))

                draw.rectangle([del_x0, by_b0, del_x1, by_b1], fill=235, outline=0, width=bw1)
                dlbl = truncate_px(draw, i18n.t(self.lang, "gestures_btn_del"), self.f_small, btn_w - self._sx(8))
                dw_t = draw.textlength(dlbl, font=self.f_small)
                draw.text((del_x0 + (btn_w - dw_t) / 2, ry0 + self._sy(38)), dlbl, font=self.f_small, fill=0)
                hit_boxes.append(("gesture_delete", (del_x0, by_b0, del_x1, by_b1), gid))

                txt_max = max(self._sx(80), right_limit - (margin_outer + self._sx(14)))
                draw.text((margin_outer + self._sx(12), ry0 + self._sy(16)), truncate_px(draw, name, self.f_sec, txt_max), font=self.f_sec, fill=0)
                draw.text((margin_outer + self._sx(12), ry0 + self._sy(52)), truncate_px(draw, sub_lbl, self.f_small, txt_max), font=self.f_small, fill=70)
                y += row_h + row_gap

        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(10)
        half_w = (self.width - 2 * margin_outer - gap_b) // 2
        for idx_b, (bid, blbl, bg) in enumerate(
            [
                ("gesture_add_new", i18n.t(self.lang, "gestures_add_new"), 255),
                ("gesture_back_options", i18n.t(self.lang, "btn_back"), 232),
            ]
        ):
            bx0 = margin_outer + idx_b * (half_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        self._save_png(img, out_path)
        return hit_boxes

    def render_gesture_enroll_screen(
        self,
        out_path: str,
        name: str,
        samples_done: int,
        current_pts: Sequence[Tuple[float, float, int]],
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render the 2-3x gesture training canvas with stroke preview."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        bw2 = self._s(2)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_s = i18n.t(self.lang, "gesture_enroll_title", name=name)
        draw.text((pad_x, self._sy(18)), truncate_px(draw, title_s, self.f_h1, self.width - 2 * pad_x), font=self.f_h1, fill=255)

        strokes_cnt = len({int(p[2]) for p in current_pts}) if current_pts else 0
        hint = i18n.t(self.lang, "gesture_enroll_hint", cur=min(3, samples_done + 1), strokes=strokes_cnt)
        draw.text((margin_c, self._sy(92)), truncate_px(draw, hint, self.f_ctrl, self.width - 2 * margin_c), font=self.f_ctrl, fill=20)

        # Drawing canvas box
        cx0, cy0, cx1, cy1 = self._sx(36), self._sy(148), self.width - self._sx(36), self._sy(860)
        draw.rectangle([cx0, cy0, cx1, cy1], fill=252, outline=0, width=bw2)
        for i in range(1, len(current_pts)):
            if int(current_pts[i][2]) == int(current_pts[i - 1][2]):
                draw.line(
                    [(current_pts[i - 1][0], current_pts[i - 1][1]), (current_pts[i][0], current_pts[i][1])],
                    fill=0,
                    width=max(3, self._s(4)),
                )

        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        total_ready = samples_done + (1 if len(current_pts) >= 2 else 0)
        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(8)
        btn_w = (self.width - 2 * margin_outer - 3 * gap_b) // 4
        btns = [
            ("enroll_clear", i18n.t(self.lang, "gesture_enroll_btn_clear"), 255),
            ("enroll_accept", i18n.t(self.lang, "gesture_enroll_btn_next"), 246),
            ("enroll_save", i18n.t(self.lang, "gesture_enroll_btn_save", n=total_ready), 0 if total_ready >= 2 else 235),
            ("enroll_cancel", i18n.t(self.lang, "gesture_enroll_btn_cancel"), 232),
        ]
        for idx_b, (bid, blbl, bg) in enumerate(btns):
            bx0 = margin_outer + idx_b * (btn_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 3 else bx0 + btn_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_small, (bx1 - bx0) - self._sx(10))
            lw = draw.textlength(lbl_fit, font=self.f_small)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(32)), lbl_fit, font=self.f_small, fill=255 if bg == 0 else 0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        self._save_png(img, out_path)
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

        if domain in gesture_engine.SLIDER_DOMAINS and eid:
            ratio = gesture_engine.extract_entity_ratio(eid, st)
            if ratio is not None:
                bar_h = max(self._sy(5), 3)
                bx0_s, bx1_s = x0 + self._sx(12), x1 - self._sx(12)
                by1_s = y1 - self._sy(6)
                by0_s = by1_s - bar_h
                bar_bg = 65 if is_active else 225
                bar_fg = 255 if is_active else 0
                draw.rectangle([bx0_s, by0_s, bx1_s, by1_s], fill=bar_bg)
                fill_x_s = bx0_s + int(round((bx1_s - bx0_s) * ratio))
                if fill_x_s > bx0_s + 2:
                    draw.rectangle([bx0_s, by0_s, fill_x_s, by1_s], fill=bar_fg)
            hit_boxes.append(("tile_slider", (x0, y0, x1, y1), eid))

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

        # 2. Active HA banner (full width)
        top_y0, top_y1 = self._sy(80), self._sy(128)
        draw.rectangle([margin_outer, top_y0, self.width - margin_outer, top_y1], fill=244, outline=0, width=bw1)
        active_display = active_ha_url.replace("http://", "").replace("https://", "") if active_ha_url else "-"
        ha_lbl = i18n.t(self.lang, "clients_active_ha", url=active_display)
        draw.text(
            (margin_outer + self._sx(12), top_y0 + self._sy(14)),
            truncate_px(draw, ha_lbl, self.f_tab, self.width - 2 * margin_outer - self._sx(24)),
            font=self.f_tab,
            fill=10,
        )

        # 3. Client / Known HA rows (up to 5 detailed rows above Pair New button)
        y = self._sy(140)
        max_y = self._sy(806)
        row_h = self._sy(124)
        row_gap = self._sy(10)
        btn_h = self._sy(68)
        pair_w = self._sx(112)
        allow_w = self._sx(96)
        use_w = self._sx(88)
        btn_gap = self._sx(6)

        if not clients:
            empty_txt = i18n.t(self.lang, "clients_empty")
            empty_fit = truncate_px(draw, empty_txt, self.f_tab, self.width - 2 * margin_c)
            ew = draw.textlength(empty_fit, font=self.f_tab)
            draw.text(((self.width - ew) / 2, self._sy(380)), empty_fit, font=self.f_tab, fill=90)
        else:
            for item in clients[:5]:
                if y + row_h > max_y:
                    break
                ip = str(item.get("ip") or "")
                allowed = bool(item.get("allowed", True))
                is_active = bool(item.get("is_active_ha", False))
                has_token = bool(item.get("has_token", False))
                pairing_state = str(item.get("pairing_state") or "none").lower()
                ha_token_status = str(item.get("ha_token_status") or ("present" if has_token else "missing")).lower()
                age = item.get("last_seen_age_sec")
                ha_url = str(item.get("ha_url") or "")

                ry0, ry1 = y, y + row_h
                card_bg = 255 if allowed else 236
                draw.rectangle(
                    [margin_outer, ry0, self.width - margin_outer, ry1],
                    fill=card_bg,
                    outline=0,
                    width=bw2 if (is_active or pairing_state == "paired") else bw1,
                )

                # Right-side action buttons: [Pair / Revoke] [Allow / Block] [Use HA / Active]
                btn_y0 = ry0 + (row_h - btn_h) // 2
                btn_y1 = btn_y0 + btn_h
                ux1 = self.width - margin_outer - self._sx(10)
                ux0 = ux1 - use_w
                ax1 = ux0 - btn_gap
                ax0 = ax1 - allow_w
                px1 = ax0 - btn_gap
                px0 = px1 - pair_w

                # Pair / Revoke button
                is_paired = pairing_state == "paired"
                pbg = 236 if is_paired else 0
                pfg = 0 if is_paired else 255
                plbl = i18n.t(self.lang, "clients_btn_revoke" if is_paired else "clients_btn_pair")
                draw.rectangle([px0, btn_y0, px1, btn_y1], fill=pbg, outline=0, width=bw2)
                plbl_fit = truncate_px(draw, plbl, self.f_small, (px1 - px0) - self._sx(8))
                plw = draw.textlength(plbl_fit, font=self.f_small)
                draw.text((px0 + (px1 - px0 - plw) / 2, btn_y0 + self._sy(25)), plbl_fit, font=self.f_small, fill=pfg)
                hit_boxes.append(("client_revoke" if is_paired else "client_pair", (px0, btn_y0, px1, btn_y1), ip))

                # Allow / Block button
                abg = 246 if allowed else 0
                afg = 0 if allowed else 255
                albl = i18n.t(self.lang, "clients_btn_block" if allowed else "clients_btn_allow")
                draw.rectangle([ax0, btn_y0, ax1, btn_y1], fill=abg, outline=0, width=bw2)
                albl_fit = truncate_px(draw, albl, self.f_small, (ax1 - ax0) - self._sx(8))
                alw = draw.textlength(albl_fit, font=self.f_small)
                draw.text((ax0 + (ax1 - ax0 - alw) / 2, btn_y0 + self._sy(25)), albl_fit, font=self.f_small, fill=afg)
                hit_boxes.append(("client_toggle_allow", (ax0, btn_y0, ax1, btn_y1), ip))

                # Use HA / Active HA button
                ubg = 0 if is_active else 255
                ufg = 255 if is_active else 0
                ulbl = i18n.t(self.lang, "clients_btn_active_ha" if is_active else "clients_btn_use_ha")
                draw.rectangle([ux0, btn_y0, ux1, btn_y1], fill=ubg, outline=0, width=bw2)
                ulbl_fit = truncate_px(draw, ulbl, self.f_small, (ux1 - ux0) - self._sx(8))
                ulw = draw.textlength(ulbl_fit, font=self.f_small)
                draw.text((ux0 + (ux1 - ux0 - ulw) / 2, btn_y0 + self._sy(25)), ulbl_fit, font=self.f_small, fill=ufg)
                hit_boxes.append(("client_use_ha", (ux0, btn_y0, ux1, btn_y1), ip))

                # Left-side IP, auth statuses & metadata
                text_x = margin_outer + self._sx(12)
                text_max_w = max(self._sx(80), px0 - text_x - self._sx(10))
                draw.text((text_x, ry0 + self._sy(10)), truncate_px(draw, ip, self.f_tile_name, text_max_w), font=self.f_tile_name, fill=0)

                pair_key = (
                    "clients_pair_valid"
                    if pairing_state == "paired"
                    else ("clients_pair_revoked" if pairing_state == "revoked" else "clients_pair_none")
                )
                ha_key_map = {
                    "valid": "clients_ha_valid",
                    "present": "clients_ha_present",
                    "invalid": "clients_ha_invalid",
                    "missing": "clients_ha_missing",
                }
                ha_key = ha_key_map.get(ha_token_status, "clients_ha_present" if has_token else "clients_ha_missing")
                auth_line = f"{i18n.t(self.lang, pair_key)} · {i18n.t(self.lang, ha_key)}"
                draw.text((text_x, ry0 + self._sy(38)), truncate_px(draw, auth_line, self.f_badge, text_max_w), font=self.f_badge, fill=10)

                status_lbl = i18n.t(self.lang, "clients_allowed" if allowed else "clients_blocked")
                if age is None:
                    age_lbl = i18n.t(self.lang, "clients_not_seen")
                elif int(age) < 60:
                    age_lbl = i18n.t(self.lang, "clients_seen_ago", sec=max(0, int(age)))
                else:
                    age_lbl = i18n.t(self.lang, "clients_seen_min", min=int(age) // 60)
                meta1 = f"{status_lbl} · {age_lbl}"
                draw.text((text_x, ry0 + self._sy(64)), truncate_px(draw, meta1, self.f_small, text_max_w), font=self.f_small, fill=55)

                if ha_url:
                    draw.text((text_x, ry0 + self._sy(88)), truncate_px(draw, ha_url, self.f_small, text_max_w), font=self.f_small, fill=85)

                y = ry1 + row_gap

        # 4. Pair New HA Instance button
        ny0, ny1 = self._sy(816), self._sy(880)
        draw.rectangle([margin_outer, ny0, self.width - margin_outer, ny1], fill=0, outline=0, width=bw2)
        new_lbl = i18n.t(self.lang, "clients_btn_pair_new")
        new_fit = truncate_px(draw, new_lbl, self.f_ctrl, self.width - 2 * margin_outer - self._sx(24))
        nlw = draw.textlength(new_fit, font=self.f_ctrl)
        draw.text(((self.width - nlw) / 2, ny0 + self._sy(20)), new_fit, font=self.f_ctrl, fill=255)
        hit_boxes.append(("clients_pair_new", (margin_outer, ny0, self.width - margin_outer, ny1), None))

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

        self._save_png(img, out_path)
        return hit_boxes

    def render_pairing_screen(
        self,
        out_path: str,
        pairing_info: Dict[str, Any],
        device_ip: str,
        api_port: int,
        telemetry: Dict[str, Any],
        last_action: str = "",
    ) -> List[HitBox]:
        """Render the 6-digit SPEKE-DH pairing screen (with lockout/expiry feedback)."""
        img = Image.new("L", (self.width, self.height), 255)
        draw = ImageDraw.Draw(img)
        hit_boxes: List[HitBox] = []

        batt_word = i18n.t(self.lang, "battery_short")
        fl_max = telemetry.get("fl_max", 24)
        bw1 = self._s(1)
        bw2 = self._s(2)
        bw3 = self._s(3)
        margin_outer = self._sx(16)
        margin_c = self._sx(20)

        # 1. Header
        hdr_h = self._sy(72)
        pad_x = self._sx(18)
        draw.rectangle([0, 0, self.width, hdr_h], fill=0)
        title_txt = i18n.t(self.lang, "pairing_title")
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

        # 2. Target / IP Banner
        by_t0, by_t1 = self._sy(84), self._sy(132)
        draw.rectangle([margin_outer, by_t0, self.width - margin_outer, by_t1], fill=244, outline=0, width=bw1)
        target_ip = str(pairing_info.get("target_ip") or "").strip()
        if target_ip:
            tgt_lbl = i18n.t(self.lang, "pairing_target_ip", ip=device_ip or "-", port=api_port, target=target_ip)
        else:
            tgt_lbl = i18n.t(self.lang, "pairing_target_any", ip=device_ip or "-", port=api_port)
        draw.text(
            (margin_outer + self._sx(14), by_t0 + self._sy(15)),
            truncate_px(draw, tgt_lbl, self.f_small, self.width - 2 * margin_outer - self._sx(28)),
            font=self.f_small,
            fill=20,
        )

        # 3. Large 6-digit PIN Box
        px0, py0, px1, py1 = self._sx(40), self._sy(164), self.width - self._sx(40), self._sy(414)
        active = bool(pairing_info.get("active", False))
        closed_reason = str(pairing_info.get("closed_reason") or "").strip()
        draw.rectangle([px0, py0, px1, py1], fill=252 if active else 238, outline=0, width=bw3)

        if active:
            pin_txt = str(pairing_info.get("pin_display") or pairing_info.get("pin") or "------")
            pw = draw.textlength(pin_txt, font=self.f_pin)
            draw.text((px0 + (px1 - px0 - pw) / 2, py0 + self._sy(74)), pin_txt, font=self.f_pin, fill=0)
            rem = max(0, int(pairing_info.get("remaining_sec") or 0))
            used = int(pairing_info.get("attempts_used") or 0)
            max_att = int(pairing_info.get("max_attempts") or 3)
            status_line = i18n.t(
                self.lang,
                "pairing_status_active",
                mm=f"{rem // 60:02d}",
                ss=f"{rem % 60:02d}",
                used=used,
                max=max_att,
            )
        else:
            closed_key = "pairing_closed_locked" if closed_reason == "max_attempts" else "pairing_closed_expired"
            closed_txt = i18n.t(self.lang, closed_key)
            clw = draw.textlength(closed_txt, font=self.f_pin_sub)
            draw.text((px0 + (px1 - px0 - clw) / 2, py0 + self._sy(105)), closed_txt, font=self.f_pin_sub, fill=0)
            hint_key = "pairing_locked_hint" if closed_reason == "max_attempts" else "pairing_expired_hint"
            status_line = i18n.t(self.lang, hint_key)

        st_fit = truncate_px(draw, status_line, self.f_ctrl, self.width - 2 * margin_c)
        slw = draw.textlength(st_fit, font=self.f_ctrl)
        draw.text(((self.width - slw) / 2, self._sy(442)), st_fit, font=self.f_ctrl, fill=20)

        # 4. Step-by-step Instructions Card
        ix0, iy0, ix1, iy1 = margin_outer, self._sy(504), self.width - margin_outer, self._sy(704)
        draw.rectangle([ix0, iy0, ix1, iy1], fill=248, outline=160, width=bw1)
        step_y = iy0 + self._sy(24)
        for skey in ("pairing_step_1", "pairing_step_2", "pairing_step_3"):
            stxt = i18n.t(self.lang, skey)
            draw.text(
                (ix0 + self._sx(18), step_y),
                truncate_px(draw, stxt, self.f_small, (ix1 - ix0) - self._sx(36)),
                font=self.f_small,
                fill=25,
            )
            step_y += self._sy(56)

        # 5. Status Toast
        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        # 6. Bottom Bar (New Code + Cancel)
        by0, by1 = self._sy(924), self._sy(1008)
        gap_b = self._sx(10)
        half_w = (self.width - 2 * margin_outer - gap_b) // 2
        for idx_b, (bid, blbl, bg) in enumerate(
            [
                ("pairing_new_code", i18n.t(self.lang, "pairing_btn_new"), 255),
                ("pairing_cancel", i18n.t(self.lang, "cancel"), 232),
            ]
        ):
            bx0 = margin_outer + idx_b * (half_w + gap_b)
            bx1 = self.width - margin_outer if idx_b == 1 else bx0 + half_w
            draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
            lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(16))
            lw = draw.textlength(lbl_fit, font=self.f_ctrl)
            draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
            hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        self._save_png(img, out_path)
        return hit_boxes

    def render_menu_screen(
        self,
        out_path: str,
        info: Dict[str, Any],
        telemetry: Dict[str, Any],
        last_action: str = "",
        submenu: str = "main",
        options_page: int = 0,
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

        paired_cnt = int(info.get("paired_count") or 0)
        if not is_options:
            # 3. Main Menu: 4 large full-width stacked buttons (no API banner, no bottom bar)
            main_buttons = [
                ("menu_close", i18n.t(self.lang, "menu_back_dash"), 0, 255),
                ("menu_sleep", i18n.t(self.lang, "menu_sleep"), 255, 0),
                ("menu_open_options", i18n.t(self.lang, "menu_options_btn"), 244, 0),
                ("menu_exit", i18n.t(self.lang, "menu_exit_kual"), 232, 0),
            ]
            my = self._sy(148)
            btn_h = self._sy(168)
            btn_gap = self._sy(22)
            for idx_m, (bid, blbl, bg, fg) in enumerate(main_buttons):
                by0_m = my + idx_m * (btn_h + btn_gap)
                by1_m = by0_m + btn_h
                draw.rectangle([margin_outer, by0_m, self.width - margin_outer, by1_m], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_h1, self.width - 2 * margin_outer - self._sx(28))
                lw = draw.textlength(lbl_fit, font=self.f_h1)
                draw.text(((self.width - lw) / 2, by0_m + (btn_h - self._sy(28)) // 2), lbl_fit, font=self.f_h1, fill=fg)
                hit_boxes.append((bid, (margin_outer, by0_m, self.width - margin_outer, by1_m), None))
        else:
            # Options submenu: 4 thematic pages with large stacked buttons & [« | Back | »] bottom bar
            total_opt_pages = 4
            opt_page = int(options_page) % total_opt_pages
            page_hdr = i18n.t(self.lang, f"menu_options_page_{opt_page}")
            ph0, ph1 = self._sy(134), self._sy(176)
            draw.rectangle([margin_outer, ph0, self.width - margin_outer, ph1], fill=236, outline=0, width=bw1)
            ph_fit = truncate_px(draw, page_hdr, self.f_sec, self.width - 2 * margin_outer - self._sx(24))
            phw = draw.textlength(ph_fit, font=self.f_sec)
            draw.text(((self.width - phw) / 2, ph0 + self._sy(10)), ph_fit, font=self.f_sec, fill=0)

            on_txt = i18n.t(self.lang, "badge_on")
            off_txt = i18n.t(self.lang, "badge_off")
            ha_pair_lbl = (
                i18n.t(self.lang, "menu_clients_paired", n=paired_cnt)
                if paired_cnt > 0
                else i18n.t(self.lang, "menu_clients_unpaired")
            )
            cs_mode = str(info.get("on_charge_start") or "wake_interactive")
            ce_mode = str(info.get("on_charge_end") or "wake_interactive")

            if opt_page == 0:
                page_buttons = [
                    ("menu_clients", ha_pair_lbl, 244, 0),
                    (
                        "menu_toggle_remote_update",
                        i18n.t(
                            self.lang,
                            "menu_remote_update",
                            state=on_txt if info.get("remote_update_enabled") else off_txt,
                        ),
                        255,
                        0,
                    ),
                ]
            elif opt_page == 1:
                page_buttons = [
                    ("menu_toggle_lang", i18n.t(self.lang, "menu_lang", lang=self.lang.upper()), 255, 0),
                    ("menu_open_gestures", i18n.t(self.lang, "menu_gestures"), 248, 0),
                ]
            elif opt_page == 2:
                autostart_btn = (
                    (
                        "menu_toggle_autostart",
                        i18n.t(self.lang, "menu_autostart", state=on_txt if info.get("autostart") else off_txt),
                        255,
                        0,
                    )
                    if info.get("upstart_installed")
                    else (
                        "menu_toggle_upstart",
                        i18n.t(self.lang, "menu_autostart_install"),
                        244,
                        0,
                    )
                )
                page_buttons = [
                    (
                        "menu_cycle_charge_start",
                        i18n.t(self.lang, "menu_charge_start", mode=i18n.t(self.lang, f"charge_mode_{cs_mode}")),
                        255,
                        0,
                    ),
                    (
                        "menu_cycle_charge_end",
                        i18n.t(self.lang, "menu_charge_end", mode=i18n.t(self.lang, f"charge_mode_{ce_mode}")),
                        255,
                        0,
                    ),
                    autostart_btn,
                    ("menu_reboot", i18n.t(self.lang, "menu_reboot"), 238, 0),
                ]
            else:
                page_buttons = [
                    ("menu_cycle_lock", i18n.t(self.lang, "menu_lock", mode=info.get("lock_mode") or "off"), 255, 0),
                    ("menu_enroll_pattern", i18n.t(self.lang, "menu_set_pattern"), 255, 0),
                    ("menu_clear_pattern", i18n.t(self.lang, "menu_clear_pattern"), 244, 0),
                ]

            oy = self._sy(194)
            avail_h = self._sy(678)
            n_btns = len(page_buttons)
            btn_gap = self._sy(16)
            opt_h = min(self._sy(146), max(self._sy(96), (avail_h - (n_btns - 1) * btn_gap) // n_btns))
            for idx_o, (bid, blbl, bg, fg) in enumerate(page_buttons):
                by0_o = oy + idx_o * (opt_h + btn_gap)
                by1_o = by0_o + opt_h
                draw.rectangle([margin_outer, by0_o, self.width - margin_outer, by1_o], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_h1, self.width - 2 * margin_outer - self._sx(28))
                lw = draw.textlength(lbl_fit, font=self.f_h1)
                draw.text(((self.width - lw) / 2, by0_o + (opt_h - self._sy(28)) // 2), lbl_fit, font=self.f_h1, fill=fg)
                hit_boxes.append((bid, (margin_outer, by0_o, self.width - margin_outer, by1_o), None))

            # Bottom Bar: [« Prev] [Back] [Next »]
            by0, by1 = self._sy(924), self._sy(1008)
            gap_b = self._sx(10)
            third_w = (self.width - 2 * margin_outer - 2 * gap_b) // 3
            opt_bottom = [
                ("menu_options_prev", i18n.t(self.lang, "menu_options_prev"), 255),
                ("menu_back_main", i18n.t(self.lang, "btn_back"), 232),
                ("menu_options_next", i18n.t(self.lang, "menu_options_next"), 255),
            ]
            for idx_b, (bid, blbl, bg) in enumerate(opt_bottom):
                bx0 = margin_outer + idx_b * (third_w + gap_b)
                bx1 = self.width - margin_outer if idx_b == 2 else bx0 + third_w
                draw.rectangle([bx0, by0, bx1, by1], fill=bg, outline=0, width=bw2)
                lbl_fit = truncate_px(draw, blbl, self.f_ctrl, (bx1 - bx0) - self._sx(14))
                lw = draw.textlength(lbl_fit, font=self.f_ctrl)
                draw.text((bx0 + (bx1 - bx0 - lw) / 2, by0 + self._sy(30)), lbl_fit, font=self.f_ctrl, fill=0)
                hit_boxes.append((bid, (bx0, by0, bx1, by1), None))

        # Status Toast
        toast_line_y = self._sy(892)
        toast_txt_y = self._sy(897)
        draw.line([(margin_outer, toast_line_y), (self.width - margin_outer, toast_line_y)], fill=130, width=1)
        draw.text((margin_c, toast_txt_y), truncate_px(draw, last_action, self.f_small, self.width - 2 * margin_c), font=self.f_small, fill=40)

        self._save_png(img, out_path)
        return hit_boxes