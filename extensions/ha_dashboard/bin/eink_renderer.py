#!/usr/bin/env python3
"""Responsive multi-resolution E-Ink renderer for Home Assistant Lovelace views on Kindle."""

from __future__ import annotations

import io
import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

import common
import gesture_engine
import i18n

logger = logging.getLogger("ha_dashboard.renderer")

WIDTH = 758
HEIGHT = 1024

ACTIVE_STATES = {"on", "heat", "heat_cool", "heating", "playing", "home", "open"}
TOGGLE_DOMAINS = {"light", "switch", "fan", "input_boolean", "scene", "script", "automation", "climate"}
PICTURE_CARD_TYPES = {"picture", "picture-entity"}
CONTAINER_CARD_TYPES = {"horizontal-stack", "vertical-stack", "grid"}
MAX_IMAGE_PIXELS = 16_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
_RESAMPLE_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)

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


def iter_leaf_cards(cards: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return all leaf (non-container) cards in depth-first render order."""
    out: List[Dict[str, Any]] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        if card.get("type", "") in CONTAINER_CARD_TYPES:
            out.extend(iter_leaf_cards(card.get("cards") or []))
        else:
            out.append(card)
    return out


def is_chart_card(card: Dict[str, Any]) -> bool:
    """Return True if card is a supported Lovelace chart/graph card."""
    ct = card.get("type", "")
    return ct in ("history-graph", "statistics-graph", "custom:statistics-graph-chart-card") or (
        ct == "sensor" and card.get("graph") == "line"
    )


def get_chart_key(card: Dict[str, Any], idx: int) -> str:
    """Return canonical chart identifier shared by history loader and renderer."""
    if card.get("type") == "sensor":
        return str(card.get("name") or card.get("entity") or f"chart_{idx}")
    return str(card.get("title") or card.get("card_header") or card.get("name") or f"chart_{idx}")


def collect_view_chart_entities(view: Dict[str, Any]) -> List[Tuple[str, int, List[str]]]:
    """Return list of (chart_key, default_hours, entity_ids) for all graph cards in view."""
    charts: List[Tuple[str, int, List[str]]] = []
    for idx, card in enumerate(iter_leaf_cards(flatten_view_cards(view))):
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


def is_picture_card(card: Dict[str, Any]) -> bool:
    """Return True if card is a supported Lovelace picture card."""
    return card.get("type", "") in PICTURE_CARD_TYPES


def _entity_picture_url(entity_id: str, states: Dict[str, Dict[str, Any]]) -> str:
    """Extract entity_picture URL/path for an entity, with camera_proxy fallback."""
    eid = str(entity_id or "").strip()
    if not eid:
        return ""
    st = states.get(eid)
    attrs = (st or {}).get("attributes") or {}
    ep = attrs.get("entity_picture")
    if isinstance(ep, str) and ep.strip():
        return ep.strip()
    if eid.startswith("camera."):
        return f"/api/camera_proxy/{eid}"
    return ""


def resolve_card_image_url(card: Dict[str, Any], states: Dict[str, Dict[str, Any]]) -> str:
    """Return the image URL or HA-relative path for a picture / picture-entity card."""
    ctype = card.get("type", "")
    if ctype == "picture":
        img_eid = card.get("image_entity")
        if isinstance(img_eid, str) and img_eid.strip():
            url = _entity_picture_url(img_eid, states)
            if url:
                return url
        raw_img = card.get("image")
        return raw_img.strip() if isinstance(raw_img, str) else ""

    if ctype == "picture-entity":
        cam_eid = card.get("camera_image")
        if isinstance(cam_eid, str) and cam_eid.strip():
            url = _entity_picture_url(cam_eid, states)
            if url:
                return url

        eid = str(card.get("entity") or "").strip()
        st = states.get(eid) if eid else None
        raw_state = str((st or {}).get("state", ""))
        state_images = card.get("state_image")
        if isinstance(state_images, dict):
            matched = state_images.get(raw_state)
            if isinstance(matched, str) and matched.strip():
                return matched.strip()

        if eid:
            url = _entity_picture_url(eid, states)
            if url:
                return url

        raw_img = card.get("image")
        return raw_img.strip() if isinstance(raw_img, str) else ""

    return ""


def collect_view_picture_urls(view: Dict[str, Any], states: Dict[str, Dict[str, Any]]) -> List[str]:
    """Return deduplicated list of image URLs/paths referenced by picture cards in view."""
    urls: List[str] = []
    seen = set()
    for card in iter_leaf_cards(flatten_view_cards(view)):
        if not is_picture_card(card):
            continue
        url = resolve_card_image_url(card, states)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_MD_TABLE_SEP_1COL_RE = re.compile(r"^\s*\|\s*:?-{2,}:?\s*\|\s*$")
_MD_HR_RE = re.compile(r"^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$")
_MD_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.*)$")
_MD_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_MD_OL_RE = re.compile(r"^\s*(\d+\.)\s+(.*)$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_STRIKE_RE = re.compile(r"~~([^~]+)~~")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_ITALIC_RE = re.compile(r"(?<!\w)\*([^*]+)\*(?!\w)|(?<!\w)_([^_]+)_(?!\w)")


def has_jinja_template(text: Any) -> bool:
    """Return True if text contains Home Assistant Jinja2 template delimiters."""
    if not isinstance(text, str):
        return False
    return "{{" in text or "{%" in text or "{#" in text


def collect_view_markdown_templates(view: Dict[str, Any]) -> List[str]:
    """Return deduplicated list of Jinja2 template strings from markdown cards in view."""
    templates: List[str] = []
    seen = set()
    for card in iter_leaf_cards(flatten_view_cards(view)):
        if card.get("type", "") != "markdown":
            continue
        for field in ("content", "title"):
            raw = card.get(field)
            if has_jinja_template(raw) and raw not in seen:
                seen.add(raw)
                templates.append(raw)
    return templates


def _resolve_markdown_text(raw: Any, markdown_map: Optional[Dict[str, str]]) -> str:
    """Resolve a markdown card field against pre-rendered template results."""
    if raw is None:
        return ""
    s = str(raw)
    if markdown_map and s in markdown_map:
        return str(markdown_map[s])
    return s


def _split_pipe_row(line: str) -> List[str]:
    """Split a GFM table row into stripped cell strings."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _parse_table_alignments(sep_line: str) -> List[str]:
    """Parse GFM table separator cells into 'left', 'center', or 'right'."""
    aligns: List[str] = []
    for cell in _split_pipe_row(sep_line):
        c = cell.strip()
        left = c.startswith(":")
        right = c.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _parse_markdown_inline(text: str) -> List[Tuple[str, bool]]:
    """Parse inline Markdown into a list of (text, is_bold) runs."""
    s = _MD_LINK_RE.sub(r"\1", text)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = _MD_STRIKE_RE.sub(r"\1", s)
    runs: List[Tuple[str, bool]] = []
    pos = 0
    for m in _MD_BOLD_RE.finditer(s):
        if m.start() > pos:
            plain = _MD_ITALIC_RE.sub(lambda im: im.group(1) or im.group(2) or "", s[pos:m.start()])
            if plain:
                runs.append((plain, False))
        bold_txt = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        bold_txt = _MD_ITALIC_RE.sub(lambda im: im.group(1) or im.group(2) or "", bold_txt)
        if bold_txt:
            runs.append((bold_txt, True))
        pos = m.end()
    if pos < len(s):
        tail = _MD_ITALIC_RE.sub(lambda im: im.group(1) or im.group(2) or "", s[pos:])
        if tail:
            runs.append((tail, False))
    return runs or [("", False)]


def _parse_markdown_blocks(text: str) -> List[Dict[str, Any]]:
    """Parse Markdown text into structured blocks (tables, headings, lists, rules, paragraphs)."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: List[Dict[str, Any]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # GFM pipe table: header row + separator row
        if (
            "|" in line
            and i + 1 < n
            and (_MD_TABLE_SEP_RE.match(lines[i + 1]) or _MD_TABLE_SEP_1COL_RE.match(lines[i + 1]))
        ):
            header_cells = _split_pipe_row(line)
            aligns = _parse_table_alignments(lines[i + 1])
            n_cols = max(len(header_cells), len(aligns))
            while len(aligns) < n_cols:
                aligns.append("left")
            while len(header_cells) < n_cols:
                header_cells.append("")
            header = header_cells if any(c.strip() for c in header_cells) else None
            rows: List[List[str]] = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                row_cells = _split_pipe_row(lines[i])
                while len(row_cells) < n_cols:
                    row_cells.append("")
                rows.append(row_cells[:n_cols])
                i += 1
            blocks.append({
                "kind": "table",
                "alignments": aligns[:n_cols],
                "header": header,
                "rows": rows,
            })
            continue

        if _MD_HR_RE.match(stripped):
            blocks.append({"kind": "hr"})
            i += 1
            continue

        m_h = _MD_HEADING_RE.match(line)
        if m_h:
            blocks.append({
                "kind": "heading",
                "level": len(m_h.group(1)),
                "text": m_h.group(2).strip(),
            })
            i += 1
            continue

        m_ul = _MD_UL_RE.match(line)
        if m_ul:
            blocks.append({
                "kind": "list_item",
                "bullet": "•",
                "text": m_ul.group(1).strip(),
            })
            i += 1
            continue

        m_ol = _MD_OL_RE.match(line)
        if m_ol:
            blocks.append({
                "kind": "list_item",
                "bullet": m_ol.group(1),
                "text": m_ol.group(2).strip(),
            })
            i += 1
            continue

        blocks.append({"kind": "paragraph", "text": stripped})
        i += 1

    return blocks


def _parse_aspect_ratio(raw: Any) -> Optional[float]:
    """Parse Lovelace aspect_ratio ('16:9', '4:3', '50%', or float) into height/width ratio."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0.05 else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if s.endswith("%"):
            val = float(s[:-1].strip()) / 100.0
            return val if val > 0.05 else None
        if ":" in s:
            w_s, h_s = s.split(":", 1)
            w_v, h_v = float(w_s.strip()), float(h_s.strip())
            if w_v > 0 and h_v > 0:
                return h_v / w_v
            return None
        val = float(s)
        return val if val > 0.05 else None
    except (TypeError, ValueError):
        return None


def _prepare_grayscale_image(
    raw_bytes: bytes,
    box_w: int,
    box_h: int,
    fit_mode: str = "contain",
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> Image.Image:
    """Decode raw image bytes safely within pixel bounds, composite alpha onto white, convert to 'L', and resize."""
    with Image.open(io.BytesIO(raw_bytes)) as src:
        sw, sh = src.size
        if sw <= 0 or sh <= 0:
            raise ValueError(f"Invalid image dimensions: {sw}x{sh}")
        if max_pixels > 0 and (sw * sh) > max_pixels:
            raise ValueError(f"Image exceeds max pixel limit ({sw}x{sh} = {sw * sh} > {max_pixels})")

        if src.format == "JPEG" and box_w > 0 and box_h > 0:
            try:
                src.draft("L", (max(1, box_w * 2), max(1, box_h * 2)))
            except Exception:
                pass

        src.load()
        if src.mode in ("RGBA", "LA") or (src.mode == "P" and "transparency" in src.info):
            la = src.convert("LA")
            try:
                gray = Image.new("L", la.size, 255)
                l_band, a_band = la.split()
                try:
                    gray.paste(l_band, mask=a_band)
                finally:
                    l_band.close()
                    a_band.close()
            finally:
                la.close()
        else:
            gray = src.convert("L")

    try:
        sw, sh = gray.size
        if sw <= 0 or sh <= 0 or box_w <= 0 or box_h <= 0:
            return Image.new("L", (max(1, box_w), max(1, box_h)), 255)

        mode = str(fit_mode or "contain").strip().lower()
        if mode == "fill":
            return gray.resize((box_w, box_h), _RESAMPLE_LANCZOS)

        if mode == "cover":
            scale = max(box_w / float(sw), box_h / float(sh))
            nw = max(box_w, int(round(sw * scale)))
            nh = max(box_h, int(round(sh * scale)))
            resized = gray.resize((nw, nh), _RESAMPLE_LANCZOS)
            try:
                left = max(0, (nw - box_w) // 2)
                top = max(0, (nh - box_h) // 2)
                return resized.crop((left, top, left + box_w, top + box_h))
            finally:
                resized.close()

        # Default: contain (preserve aspect ratio without cropping)
        scale = min(box_w / float(sw), box_h / float(sh))
        nw = max(1, min(box_w, int(round(sw * scale))))
        nh = max(1, min(box_h, int(round(sh * scale))))
        return gray.resize((nw, nh), _RESAMPLE_LANCZOS)
    finally:
        gray.close()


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
        images_map: Optional[Dict[str, bytes]] = None,
        markdown_map: Optional[Dict[str, str]] = None,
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
        self._render_card_list(
            img=img,
            draw=draw,
            cards=cards,
            y=y,
            max_y=max_y,
            x0=margin_c,
            x1=self.width - margin_c,
            states=states,
            history_map=history_map,
            chart_hours_overrides=chart_hours_overrides,
            hit_boxes=hit_boxes,
            images_map=images_map or {},
            markdown_map=markdown_map or {},
            leaf_counter=[0],
            is_top_level=True,
        )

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

    def _card_contains_flex_block(self, card: Dict[str, Any]) -> bool:
        """Return True if card is (or contains) a flexible-height chart or picture block."""
        if not isinstance(card, dict):
            return False
        if is_chart_card(card) or is_picture_card(card):
            return True
        if card.get("type", "") in CONTAINER_CARD_TYPES:
            return any(self._card_contains_flex_block(c) for c in (card.get("cards") or []) if isinstance(c, dict))
        return False

    def _estimate_card_min_height(
        self,
        card: Dict[str, Any],
        width_px: int,
        markdown_map: Optional[Dict[str, str]] = None,
    ) -> int:
        """Estimate minimum vertical space (including bottom gap) required by a card."""
        if not isinstance(card, dict):
            return 0
        ctype = card.get("type", "")
        if ctype == "heading":
            return self._sy(30) if card.get("heading") else 0
        if ctype == "entities":
            items = card.get("entities") or []
            if not items:
                return 0
            hdr_h = self._sy(32) if card.get("title") else self._sy(8)
            return hdr_h + len(items) * self._sy(28) + self._sy(16) + self._sy(10)
        if ctype == "markdown":
            title_txt = _resolve_markdown_text(card.get("title"), markdown_map).strip()
            content_txt = _resolve_markdown_text(card.get("content"), markdown_map)
            blocks = _parse_markdown_blocks(content_txt)
            if not blocks and not title_txt:
                return 0
            text_only = bool(card.get("text_only"))
            hdr_h = self._sy(32) if (title_txt and not text_only) else self._sy(8)
            body_h = 0
            for blk in blocks:
                kind = blk["kind"]
                if kind == "table":
                    n_rows = len(blk["rows"]) + (1 if blk["header"] else 0)
                    body_h += n_rows * self._sy(28)
                elif kind == "heading":
                    body_h += self._sy(26)
                elif kind == "hr":
                    body_h += self._sy(10)
                else:
                    body_h += self._sy(22)
            return hdr_h + max(self._sy(28), body_h) + self._sy(16) + self._sy(10)
        if ctype == "glance":
            items = card.get("entities") or []
            if not items:
                return 0
            raw_cols = int(card.get("columns") or min(len(items), 5))
            max_cols = max(1, width_px // self._sx(95))
            cols = max(1, min(raw_cols, max_cols, len(items)))
            rows = (len(items) + cols - 1) // cols
            hdr_h = self._sy(30) if card.get("title") else 0
            return hdr_h + rows * self._sy(54) + self._sy(10)
        if ctype in ("tile", "button", "light", "entity"):
            return self._sy(84) + self._sy(10)
        if ctype == "gauge":
            return self._sy(104) + self._sy(10)
        if is_chart_card(card):
            return self._sy(180) + self._sy(10)
        if is_picture_card(card):
            return self._sy(150) + self._sy(10)
        if ctype == "horizontal-stack":
            sub = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
            if not sub:
                return 0
            gap_x = self._sx(14)
            col_w = max(self._sx(80), (width_px - gap_x * (len(sub) - 1)) // len(sub))
            return max(self._estimate_card_min_height(c, col_w, markdown_map) for c in sub)
        if ctype == "vertical-stack":
            sub = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
            return sum(self._estimate_card_min_height(c, width_px, markdown_map) for c in sub)
        if ctype == "grid":
            sub = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
            if not sub:
                return 0
            cols = max(1, int(card.get("columns") or 2))
            gap_x = self._sx(14)
            col_w = max(self._sx(80), (width_px - gap_x * (cols - 1)) // cols)
            total = 0
            for idx_r in range(0, len(sub), cols):
                row = sub[idx_r:idx_r + cols]
                total += max(self._estimate_card_min_height(c, col_w, markdown_map) for c in row)
            return total
        return 0

    def _estimate_remaining_nonblock_height(
        self,
        rem_cards: Sequence[Dict[str, Any]],
        width_px: int,
        markdown_map: Optional[Dict[str, str]] = None,
    ) -> int:
        """Estimate vertical space needed by trailing non-flex cards so charts/pictures don't crowd them out."""
        total = 0
        pending_t = 0
        pending_g = 0
        two_col = width_px >= self._sx(420)

        def flush_counts() -> None:
            nonlocal total, pending_t, pending_g
            if pending_t:
                rows = (pending_t + 1) // 2 if two_col else pending_t
                total += rows * (self._sy(84) + self._sy(10))
                pending_t = 0
            if pending_g:
                rows = (pending_g + 1) // 2 if two_col else pending_g
                total += rows * (self._sy(104) + self._sy(10))
                pending_g = 0

        for rc in rem_cards:
            if not isinstance(rc, dict):
                continue
            ct = rc.get("type", "")
            if ct in ("tile", "button", "light", "entity"):
                if pending_g:
                    flush_counts()
                pending_t += 1
                continue
            if ct == "gauge":
                if pending_t:
                    flush_counts()
                pending_g += 1
                continue
            flush_counts()
            if not self._card_contains_flex_block(rc):
                total += self._estimate_card_min_height(rc, width_px, markdown_map)
        flush_counts()
        return total

    def _render_card_list(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        cards: Sequence[Dict[str, Any]],
        y: int,
        max_y: int,
        x0: int,
        x1: int,
        states: Dict[str, Dict[str, Any]],
        history_map: Dict[str, List[Tuple[float, float]]],
        chart_hours_overrides: Dict[str, int],
        hit_boxes: List[HitBox],
        images_map: Dict[str, bytes],
        leaf_counter: List[int],
        is_top_level: bool = True,
        markdown_map: Optional[Dict[str, str]] = None,
    ) -> int:
        """Render a sequence of Lovelace cards (including multi-column stacks/grids) within [x0, x1] x [y, max_y]."""
        area_w = x1 - x0
        tile_cols = 2 if area_w >= self._sx(420) else 1
        pending_tiles: List[Dict[str, Any]] = []
        pending_gauges: List[Dict[str, Any]] = []

        def flush_tiles(is_final: bool = False) -> None:
            nonlocal y
            if not pending_tiles:
                return
            gap_y = self._sy(10)
            tile_h = self._sy(84)
            if is_final and is_top_level:
                rows = (len(pending_tiles) + tile_cols - 1) // tile_cols
                avail = max_y - y - gap_y * max(0, rows - 1)
                if rows > 0 and avail > tile_h * rows:
                    tile_h = max(tile_h, min(self._sy(148), avail // rows))
            gap_x = self._sx(18) if tile_cols > 1 else 0
            col_w = (area_w - gap_x * (tile_cols - 1)) // tile_cols
            for idx_t in range(0, len(pending_tiles), tile_cols):
                if y + tile_h > max_y:
                    break
                row_items = pending_tiles[idx_t:idx_t + tile_cols]
                for col, c in enumerate(row_items):
                    cx0 = x0 + col * (col_w + gap_x)
                    cx1 = x1 if (tile_cols == 1 or col == tile_cols - 1) else cx0 + col_w
                    self._draw_tile(draw, cx0, y, cx1, y + tile_h, c, states, hit_boxes)
                y += tile_h + gap_y
            pending_tiles.clear()

        def flush_gauges() -> None:
            nonlocal y
            if not pending_gauges:
                return
            g_h = self._sy(104)
            gap_x = self._sx(18) if tile_cols > 1 else 0
            col_w = (area_w - gap_x * (tile_cols - 1)) // tile_cols
            for idx_g in range(0, len(pending_gauges), tile_cols):
                if y + g_h > max_y:
                    break
                row_items = pending_gauges[idx_g:idx_g + tile_cols]
                for col, c in enumerate(row_items):
                    cx0 = x0 + col * (col_w + gap_x)
                    cx1 = x1 if (tile_cols == 1 or col == tile_cols - 1) else cx0 + col_w
                    self._draw_gauge(draw, cx0, y, cx1, y + g_h, c, states)
                y += g_h + self._sy(10)
            pending_gauges.clear()

        def render_row(row_cards: Sequence[Dict[str, Any]], row_max_y: int) -> int:
            n_cols = len(row_cards)
            if n_cols == 0:
                return y
            gap_x = self._sx(14) if n_cols > 1 else 0
            col_w = (area_w - gap_x * (n_cols - 1)) // n_cols
            end_y = y
            for col_idx, sub_card in enumerate(row_cards):
                cx0 = x0 + col_idx * (col_w + gap_x)
                cx1 = x1 if col_idx == n_cols - 1 else cx0 + col_w
                col_end = self._render_card_list(
                    img=img,
                    draw=draw,
                    cards=[sub_card],
                    y=y,
                    max_y=row_max_y,
                    x0=cx0,
                    x1=cx1,
                    states=states,
                    history_map=history_map,
                    chart_hours_overrides=chart_hours_overrides,
                    hit_boxes=hit_boxes,
                    images_map=images_map,
                    leaf_counter=leaf_counter,
                    is_top_level=False,
                    markdown_map=markdown_map,
                )
                if col_end > end_y:
                    end_y = col_end
            return end_y

        for c_idx, card in enumerate(cards):
            if not isinstance(card, dict):
                continue
            ctype = card.get("type", "")
            if ctype in ("tile", "button", "light", "entity"):
                flush_gauges()
                leaf_counter[0] += 1
                pending_tiles.append(card)
                continue
            if ctype == "gauge":
                flush_tiles()
                leaf_counter[0] += 1
                pending_gauges.append(card)
                continue

            flush_tiles()
            flush_gauges()

            if y >= max_y - self._sy(24):
                # Still advance leaf_counter for skipped cards so chart keys stay deterministic
                if ctype in CONTAINER_CARD_TYPES:
                    leaf_counter[0] += len(iter_leaf_cards(card.get("cards") or []))
                else:
                    leaf_counter[0] += 1
                break

            rem_cards = cards[c_idx + 1:]
            is_last_card = len(rem_cards) == 0

            if ctype == "horizontal-stack":
                sub_cards = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
                if sub_cards:
                    rem_blocks = sum(1 for rc in rem_cards if self._card_contains_flex_block(rc))
                    reserved_below = self._estimate_remaining_nonblock_height(rem_cards, area_w, markdown_map)
                    if is_last_card:
                        row_max_y = max_y
                    elif rem_blocks > 0:
                        usable = max(self._sy(160), max_y - y - reserved_below - self._sy(10))
                        row_max_y = min(max_y, y + max(self._sy(160), usable // (1 + rem_blocks)))
                    else:
                        row_max_y = min(max_y, max(y + self._sy(120), max_y - reserved_below - self._sy(10)))
                    y = render_row(sub_cards, row_max_y)
                continue

            if ctype == "vertical-stack":
                sub_cards = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
                if sub_cards:
                    reserved_below = self._estimate_remaining_nonblock_height(rem_cards, area_w, markdown_map)
                    stack_max_y = max_y if is_last_card else min(max_y, max(y + self._sy(120), max_y - reserved_below))
                    y = self._render_card_list(
                        img=img,
                        draw=draw,
                        cards=sub_cards,
                        y=y,
                        max_y=stack_max_y,
                        x0=x0,
                        x1=x1,
                        states=states,
                        history_map=history_map,
                        chart_hours_overrides=chart_hours_overrides,
                        hit_boxes=hit_boxes,
                        images_map=images_map,
                        leaf_counter=leaf_counter,
                        is_top_level=False,
                        markdown_map=markdown_map,
                    )
                continue

            if ctype == "grid":
                sub_cards = [c for c in (card.get("cards") or []) if isinstance(c, dict)]
                if sub_cards:
                    cols = max(1, int(card.get("columns") or 2))
                    rows_list = [sub_cards[i:i + cols] for i in range(0, len(sub_cards), cols)]
                    reserved_after_grid = self._estimate_remaining_nonblock_height(rem_cards, area_w, markdown_map)
                    rem_blocks_after_grid = sum(1 for rc in rem_cards if self._card_contains_flex_block(rc))
                    for r_idx, row_cards in enumerate(rows_list):
                        if y >= max_y - self._sy(24):
                            break
                        rem_rows = rows_list[r_idx + 1:]
                        rem_blocks_in_grid = sum(
                            1 for rr in rem_rows if any(self._card_contains_flex_block(c) for c in rr)
                        )
                        total_rem_blocks = rem_blocks_in_grid + rem_blocks_after_grid
                        rem_nonblock_in_grid = sum(
                            max(self._estimate_card_min_height(c, area_w // cols, markdown_map) for c in rr)
                            for rr in rem_rows
                            if not any(self._card_contains_flex_block(c) for c in rr)
                        )
                        total_reserved = reserved_after_grid + rem_nonblock_in_grid
                        is_last_row = is_last_card and (r_idx == len(rows_list) - 1)
                        if is_last_row:
                            row_max_y = max_y
                        elif total_rem_blocks > 0:
                            usable = max(self._sy(140), max_y - y - total_reserved)
                            row_max_y = min(max_y, y + max(self._sy(140), usable // (1 + total_rem_blocks)))
                        else:
                            row_max_y = min(max_y, max(y + self._sy(100), max_y - total_reserved))
                        y = render_row(row_cards, row_max_y)
                continue

            leaf_idx = leaf_counter[0]
            leaf_counter[0] += 1

            if ctype == "heading":
                txt = card.get("heading") or ""
                if txt:
                    draw.text((x0, y), truncate_px(draw, txt, self.f_sec, area_w), font=self.f_sec, fill=30)
                    draw.line([(x0, y + self._sy(24)), (x1, y + self._sy(24))], fill=160, width=1)
                    y += self._sy(30)
            elif ctype == "glance":
                y = self._draw_glance_card(
                    draw, y, max_y, card, states, hit_boxes, x0=x0, x1=x1
                )
            elif ctype == "entities":
                y = self._draw_entities_card(
                    draw, y, max_y, card, states, hit_boxes,
                    is_last_card=(is_last_card and is_top_level),
                    x0=x0, x1=x1,
                )
            elif ctype == "markdown":
                y = self._draw_markdown_card(
                    draw, y, max_y, card, markdown_map or {},
                    is_last_card=(is_last_card and is_top_level),
                    x0=x0, x1=x1,
                )
            elif is_chart_card(card):
                rem_blocks = sum(1 for rc in rem_cards if self._card_contains_flex_block(rc))
                reserved_below = self._estimate_remaining_nonblock_height(rem_cards, area_w, markdown_map)
                y = self._draw_chart_card(
                    draw,
                    y,
                    max_y,
                    leaf_idx,
                    card,
                    states,
                    history_map,
                    chart_hours_overrides,
                    hit_boxes,
                    is_last_card=is_last_card,
                    remaining_charts=rem_blocks,
                    x0=x0,
                    x1=x1,
                    reserved_below=reserved_below,
                )
            elif is_picture_card(card):
                rem_blocks = sum(1 for rc in rem_cards if self._card_contains_flex_block(rc))
                reserved_below = self._estimate_remaining_nonblock_height(rem_cards, area_w, markdown_map)
                y = self._draw_picture_card(
                    img,
                    draw,
                    y,
                    max_y,
                    card,
                    states,
                    images_map,
                    hit_boxes,
                    is_last_card=is_last_card,
                    remaining_blocks=rem_blocks,
                    x0=x0,
                    x1=x1,
                    reserved_below=reserved_below,
                )

        flush_tiles(is_final=True)
        flush_gauges()
        return y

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

    def _draw_glance_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        hit_boxes: List[HitBox],
        x0: Optional[int] = None,
        x1: Optional[int] = None,
    ) -> int:
        """Draw a compact multi-column horizontal Glance card."""
        items = card.get("entities") or []
        if not items:
            return y
        x0 = self._sx(20) if x0 is None else x0
        x1 = self.width - self._sx(20) if x1 is None else x1
        card_w = x1 - x0
        bw2 = self._s(2)

        raw_cols = int(card.get("columns") or min(len(items), 5))
        max_cols = max(1, card_w // self._sx(95))
        cols = max(1, min(raw_cols, max_cols, len(items)))
        hdr_h = self._sy(30) if card.get("title") else 0
        cell_h = self._sy(54)
        total_rows = (len(items) + cols - 1) // cols
        avail_rows = max(1, (max_y - y - hdr_h - self._sy(8)) // cell_h)
        rows = min(total_rows, avail_rows)
        if y + hdr_h + cell_h > max_y:
            return y
        h = hdr_h + rows * cell_h
        draw.rectangle([x0, y, x1, y + h], fill=255, outline=0, width=bw2)

        if hdr_h > 0:
            draw.rectangle([x0, y, x1, y + hdr_h], fill=236, outline=0, width=bw2)
            draw.text(
                (x0 + self._sx(12), y + self._sy(5)),
                truncate_px(draw, card["title"], self.f_sec, card_w - self._sx(24)),
                font=self.f_sec,
                fill=0,
            )

        show_name = card.get("show_name", True) is not False
        show_state = card.get("show_state", True) is not False
        shown = items[: rows * cols]
        for r_idx in range(rows):
            ry0 = y + hdr_h + r_idx * cell_h
            ry1 = ry0 + cell_h
            if r_idx > 0:
                draw.line([(x0 + bw2, ry0), (x1 - bw2, ry0)], fill=210, width=1)
            row_slice = shown[r_idx * cols:(r_idx + 1) * cols]
            row_cols = cols if rows > 1 else len(row_slice)
            cell_w = card_w / float(max(1, row_cols))
            for c_idx, item in enumerate(row_slice):
                cx0 = int(round(x0 + c_idx * cell_w))
                cx1 = x1 if c_idx == row_cols - 1 else int(round(x0 + (c_idx + 1) * cell_w))
                if c_idx > 0:
                    draw.line([(cx0, ry0 + self._sy(6)), (cx0, ry1 - self._sy(6))], fill=210, width=1)
                eid = item if isinstance(item, str) else item.get("entity", "")
                custom_name = None if isinstance(item, str) else item.get("name")
                st = states.get(eid)
                name = custom_name or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
                val_txt = format_state(eid, st, lang=self.lang)
                inner_w = max(self._sx(24), (cx1 - cx0) - self._sx(10))

                if show_name and show_state:
                    n_fit = truncate_px(draw, name, self.f_small, inner_w)
                    nw = draw.textlength(n_fit, font=self.f_small)
                    draw.text((cx0 + (cx1 - cx0 - nw) / 2, ry0 + self._sy(7)), n_fit, font=self.f_small, fill=70)
                    v_fit = truncate_px(draw, val_txt, self.f_row_val, inner_w)
                    vw = draw.textlength(v_fit, font=self.f_row_val)
                    draw.text((cx0 + (cx1 - cx0 - vw) / 2, ry0 + self._sy(27)), v_fit, font=self.f_row_val, fill=0)
                elif show_state:
                    v_fit = truncate_px(draw, val_txt, self.f_row_val, inner_w)
                    vw = draw.textlength(v_fit, font=self.f_row_val)
                    draw.text((cx0 + (cx1 - cx0 - vw) / 2, ry0 + self._sy(17)), v_fit, font=self.f_row_val, fill=0)
                elif show_name:
                    n_fit = truncate_px(draw, name, self.f_row, inner_w)
                    nw = draw.textlength(n_fit, font=self.f_row)
                    draw.text((cx0 + (cx1 - cx0 - nw) / 2, ry0 + self._sy(17)), n_fit, font=self.f_row, fill=20)

                domain = eid.split(".", 1)[0] if "." in eid else ""
                if domain in TOGGLE_DOMAINS and eid:
                    hit_boxes.append(("entity_toggle", (cx0, ry0, cx1, ry1), eid))

        return y + h + self._sy(10)

    def _draw_entities_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        hit_boxes: List[HitBox],
        is_last_card: bool = False,
        x0: Optional[int] = None,
        x1: Optional[int] = None,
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
        x0 = self._sx(20) if x0 is None else x0
        x1 = self.width - self._sx(20) if x1 is None else x1
        card_w = x1 - x0
        bw2 = self._s(2)

        draw.rectangle([x0, y, x1, y + h], fill=255, outline=0, width=bw2)
        cy = y + self._sy(6)
        if card.get("title"):
            draw.rectangle([x0, y, x1, y + self._sy(32)], fill=236, outline=0, width=bw2)
            draw.text((x0 + self._sx(12), y + self._sy(6)), truncate_px(draw, card["title"], self.f_sec, card_w - self._sx(24)), font=self.f_sec, fill=0)
            cy = y + self._sy(36)

        for idx, item in enumerate(shown):
            eid = item if isinstance(item, str) else item.get("entity", "")
            custom_name = None if isinstance(item, str) else item.get("name")
            st = states.get(eid)
            name = custom_name or ((st or {}).get("attributes") or {}).get("friendly_name") or eid
            val_txt = format_state(eid, st, lang=self.lang)

            max_val_w = max(self._sx(40), int(card_w * 0.68))
            val_fit = truncate_px(draw, val_txt, self.f_row_val, max_val_w)
            vw = draw.textlength(val_fit, font=self.f_row_val)
            name_max_w = max(self._sx(24), card_w - vw - self._sx(30))
            text_y = cy + max(self._sy(4), (row_h - self._sy(20)) // 2)
            draw.text((x0 + self._sx(10), text_y), truncate_px(draw, name, self.f_row, name_max_w), font=self.f_row, fill=40)
            draw.text((x1 - self._sx(10) - vw, text_y), val_fit, font=self.f_row_val, fill=0)
            if idx < len(shown) - 1:
                draw.line([(x0 + self._sx(10), cy + row_h - 1), (x1 - self._sx(10), cy + row_h - 1)], fill=220, width=1)
            domain = eid.split(".", 1)[0] if "." in eid else ""
            if domain in TOGGLE_DOMAINS and eid:
                hit_boxes.append(("entity_toggle", (x0, cy, x1, cy + row_h), eid))
            cy += row_h

        return y + h + self._sy(10)

    def _measure_inline_runs(
        self,
        draw: ImageDraw.ImageDraw,
        runs: Sequence[Tuple[str, bool]],
        reg_font: Any,
        bold_font: Any,
    ) -> float:
        """Measure total pixel width of inline (text, is_bold) runs."""
        return sum(draw.textlength(txt, font=(bold_font if is_b else reg_font)) for txt, is_b in runs if txt)

    def _draw_inline_runs(
        self,
        draw: ImageDraw.ImageDraw,
        x: float,
        y: float,
        runs: Sequence[Tuple[str, bool]],
        max_w: float,
        reg_font: Any,
        bold_font: Any,
        reg_fill: int = 40,
        bold_fill: int = 0,
        align: str = "left",
    ) -> None:
        """Draw inline (text, is_bold) runs within max_w, truncating cleanly if needed."""
        total_w = self._measure_inline_runs(draw, runs, reg_font, bold_font)
        if total_w <= max_w:
            if align == "right":
                cx = x + max_w - total_w
            elif align == "center":
                cx = x + (max_w - total_w) / 2.0
            else:
                cx = x
            for txt, is_b in runs:
                if not txt:
                    continue
                font = bold_font if is_b else reg_font
                fill = bold_fill if is_b else reg_fill
                draw.text((cx, y), txt, font=font, fill=fill)
                cx += draw.textlength(txt, font=font)
            return

        # Truncate while preserving leading run styles as much as possible
        plain_all = "".join(t for t, _ in runs)
        all_bold = all(is_b for t, is_b in runs if t)
        font = bold_font if all_bold else reg_font
        fill = bold_fill if all_bold else reg_fill
        fit = truncate_px(draw, plain_all, font, max_w)
        fw = draw.textlength(fit, font=font)
        if align == "right":
            cx = x + max_w - fw
        elif align == "center":
            cx = x + (max_w - fw) / 2.0
        else:
            cx = x
        draw.text((cx, y), fit, font=font, fill=fill)

    def _wrap_inline_runs(
        self,
        draw: ImageDraw.ImageDraw,
        runs: Sequence[Tuple[str, bool]],
        max_w: float,
        reg_font: Any,
        bold_font: Any,
    ) -> List[List[Tuple[str, bool]]]:
        """Word-wrap inline (text, is_bold) runs into lines fitting inside max_w."""
        tokens: List[Tuple[str, bool]] = []
        for txt, is_b in runs:
            for part in re.findall(r"\S+|\s+", txt):
                tokens.append((part, is_b))
        if not tokens:
            return [[("", False)]]

        lines: List[List[Tuple[str, bool]]] = []
        cur: List[Tuple[str, bool]] = []
        cur_w = 0.0
        for tok, is_b in tokens:
            font = bold_font if is_b else reg_font
            tw = draw.textlength(tok, font=font)
            if not cur and tok.isspace():
                continue
            if cur and cur_w + tw > max_w:
                while cur and cur[-1][0].isspace():
                    cur.pop()
                if cur:
                    lines.append(cur)
                cur = []
                cur_w = 0.0
                if tok.isspace():
                    continue
            cur.append((tok, is_b))
            cur_w += tw
        while cur and cur[-1][0].isspace():
            cur.pop()
        if cur:
            lines.append(cur)
        return lines or [[("", False)]]

    def _draw_markdown_card(
        self,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        markdown_map: Dict[str, str],
        is_last_card: bool = False,
        x0: Optional[int] = None,
        x1: Optional[int] = None,
    ) -> int:
        """Draw a Lovelace Markdown card (supports GFM tables, headings, lists, rules, bold)."""
        title_txt = _resolve_markdown_text(card.get("title"), markdown_map).strip()
        content_txt = _resolve_markdown_text(card.get("content"), markdown_map)
        blocks = _parse_markdown_blocks(content_txt)
        if not blocks and not title_txt:
            return y

        text_only = bool(card.get("text_only"))
        x0 = self._sx(20) if x0 is None else x0
        x1 = self.width - self._sx(20) if x1 is None else x1
        card_w = x1 - x0
        pad_x = self._sx(10)
        inner_x0 = x0 + pad_x
        inner_w = max(self._sx(40), card_w - 2 * pad_x)
        bw2 = self._s(2)

        has_hdr = bool(title_txt) and not text_only
        hdr_h = self._sy(32) if has_hdr else self._sy(8)
        avail_body_h = max(0, max_y - y - hdr_h - self._sy(14))
        if avail_body_h < self._sy(18) and not has_hdr:
            return y

        # Expand row height cleanly when the card is a single table at the bottom of the view
        single_table = len(blocks) == 1 and blocks[0]["kind"] == "table"
        table_row_h = self._sy(28)
        if single_table:
            tbl = blocks[0]
            total_rows = len(tbl["rows"]) + (1 if tbl["header"] else 0)
            if is_last_card and total_rows > 0 and avail_body_h >= total_rows * table_row_h:
                expanded = avail_body_h // total_rows
                table_row_h = max(table_row_h, min(self._sy(44), expanded))

        line_h = self._sy(22)
        h_line_h = self._sy(26)
        hr_h = self._sy(10)

        # Pre-layout renderable items so we know exact card height before drawing the border
        layout_items: List[Tuple[str, int, Any]] = []
        used_h = 0
        for blk in blocks:
            kind = blk["kind"]
            if kind == "table":
                aligns = blk["alignments"]
                all_rows: List[Tuple[List[str], bool]] = []
                if blk["header"]:
                    all_rows.append((blk["header"], True))
                for r in blk["rows"]:
                    all_rows.append((r, False))
                for r_idx, (cells, is_hdr_row) in enumerate(all_rows):
                    if used_h + table_row_h > avail_body_h:
                        break
                    is_last_row = r_idx == len(all_rows) - 1
                    layout_items.append(("table_row", table_row_h, (cells, aligns, is_hdr_row, is_last_row)))
                    used_h += table_row_h
            elif kind == "hr":
                if used_h + hr_h > avail_body_h:
                    break
                layout_items.append(("hr", hr_h, None))
                used_h += hr_h
            elif kind == "heading":
                font_h = self.f_sec if blk["level"] <= 2 else self.f_row_val
                runs = [(blk["text"], True)]
                wrapped = self._wrap_inline_runs(draw, runs, inner_w, font_h, font_h)
                for wline in wrapped:
                    if used_h + h_line_h > avail_body_h:
                        break
                    layout_items.append(("heading_line", h_line_h, (wline, font_h)))
                    used_h += h_line_h
            elif kind == "list_item":
                bullet = f"{blk['bullet']} "
                bw_px = draw.textlength(bullet, font=self.f_row_val)
                runs = _parse_markdown_inline(blk["text"])
                wrapped = self._wrap_inline_runs(draw, runs, max(self._sx(30), inner_w - bw_px), self.f_row, self.f_row_val)
                for l_idx, wline in enumerate(wrapped):
                    if used_h + line_h > avail_body_h:
                        break
                    layout_items.append(("list_line", line_h, (bullet if l_idx == 0 else "", bw_px, wline)))
                    used_h += line_h
            else:
                runs = _parse_markdown_inline(blk["text"])
                wrapped = self._wrap_inline_runs(draw, runs, inner_w, self.f_row, self.f_row_val)
                for wline in wrapped:
                    if used_h + line_h > avail_body_h:
                        break
                    layout_items.append(("para_line", line_h, wline))
                    used_h += line_h

        h = hdr_h + used_h + self._sy(8)
        if not text_only:
            draw.rectangle([x0, y, x1, y + h], fill=255, outline=0, width=bw2)
        cy = y + self._sy(6)
        if has_hdr:
            draw.rectangle([x0, y, x1, y + self._sy(32)], fill=236, outline=0, width=bw2)
            draw.text(
                (x0 + self._sx(12), y + self._sy(6)),
                truncate_px(draw, title_txt, self.f_sec, card_w - self._sx(24)),
                font=self.f_sec,
                fill=0,
            )
            cy = y + self._sy(36)

        for kind, item_h, payload in layout_items:
            if kind == "table_row":
                cells, aligns, is_hdr_row, is_last_row = payload
                n_cols = max(1, len(cells))
                text_y = cy + max(self._sy(4), (item_h - self._sy(20)) // 2)
                if n_cols == 2 and aligns[0] == "left" and aligns[1] == "right":
                    # Entities-card-like 2-column layout: right value gets up to 68% width
                    right_runs = _parse_markdown_inline(cells[1])
                    if is_hdr_row:
                        right_runs = [(t, True) for t, _ in right_runs]
                    max_val_w = max(self._sx(40), inner_w * 0.68)
                    val_w = min(max_val_w, self._measure_inline_runs(draw, right_runs, self.f_row, self.f_row_val))
                    left_max_w = max(self._sx(24), inner_w - val_w - self._sx(10))
                    left_runs = _parse_markdown_inline(cells[0])
                    if is_hdr_row:
                        left_runs = [(t, True) for t, _ in left_runs]
                    self._draw_inline_runs(
                        draw, inner_x0, text_y, left_runs, left_max_w,
                        self.f_row, self.f_row_val, reg_fill=40, bold_fill=0, align="left",
                    )
                    self._draw_inline_runs(
                        draw, inner_x0 + inner_w - max_val_w, text_y, right_runs, max_val_w,
                        self.f_row, self.f_row_val, reg_fill=0, bold_fill=0, align="right",
                    )
                else:
                    col_gap = self._sx(8)
                    col_w = max(self._sx(24), (inner_w - col_gap * (n_cols - 1)) / float(n_cols))
                    for c_i, cell_txt in enumerate(cells):
                        cx0 = inner_x0 + c_i * (col_w + col_gap)
                        runs = _parse_markdown_inline(cell_txt)
                        if is_hdr_row:
                            runs = [(t, True) for t, _ in runs]
                        al = aligns[c_i] if c_i < len(aligns) else "left"
                        self._draw_inline_runs(
                            draw, cx0, text_y, runs, col_w,
                            self.f_row, self.f_row_val, reg_fill=40, bold_fill=0, align=al,
                        )
                if is_hdr_row:
                    draw.line([(inner_x0, cy + item_h - 1), (x1 - pad_x, cy + item_h - 1)], fill=140, width=1)
                elif not is_last_row:
                    draw.line([(inner_x0, cy + item_h - 1), (x1 - pad_x, cy + item_h - 1)], fill=220, width=1)
            elif kind == "hr":
                ly = cy + item_h // 2
                draw.line([(inner_x0, ly), (x1 - pad_x, ly)], fill=180, width=1)
            elif kind == "heading_line":
                wline, font_h = payload
                self._draw_inline_runs(
                    draw, inner_x0, cy + self._sy(2), wline, inner_w,
                    font_h, font_h, reg_fill=0, bold_fill=0, align="left",
                )
            elif kind == "list_line":
                bullet, bw_px, wline = payload
                if bullet:
                    draw.text((inner_x0, cy + self._sy(2)), bullet, font=self.f_row_val, fill=0)
                self._draw_inline_runs(
                    draw, inner_x0 + bw_px, cy + self._sy(2), wline, max(self._sx(24), inner_w - bw_px),
                    self.f_row, self.f_row_val, reg_fill=40, bold_fill=0, align="left",
                )
            elif kind == "para_line":
                self._draw_inline_runs(
                    draw, inner_x0, cy + self._sy(2), payload, inner_w,
                    self.f_row, self.f_row_val, reg_fill=40, bold_fill=0, align="left",
                )
            cy += item_h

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
        x0: Optional[int] = None,
        x1: Optional[int] = None,
        reserved_below: int = 0,
    ) -> int:
        """Draw a native multi-series monochrome E-Ink line chart."""
        avail_h = max_y - y - self._sy(4)
        if avail_h < self._sy(170):
            return y
        usable_h = avail_h - reserved_below if (not is_last_card and reserved_below > 0) else avail_h
        if usable_h < self._sy(170):
            usable_h = avail_h
        if is_last_card:
            card_h = avail_h
        elif remaining_charts > 0:
            card_h = max(self._sy(180), min(self._sy(420), usable_h // (1 + remaining_charts)))
        else:
            card_h = min(self._sy(380), usable_h)
        card_h = min(card_h, avail_h)
        x0 = self._sx(20) if x0 is None else x0
        x1 = self.width - self._sx(20) if x1 is None else x1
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

    def _draw_picture_card(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        y: int,
        max_y: int,
        card: Dict[str, Any],
        states: Dict[str, Dict[str, Any]],
        images_map: Dict[str, bytes],
        hit_boxes: List[HitBox],
        is_last_card: bool = False,
        remaining_blocks: int = 0,
        x0: Optional[int] = None,
        x1: Optional[int] = None,
        reserved_below: int = 0,
    ) -> int:
        """Draw a Lovelace picture or picture-entity card in crisp E-Ink grayscale."""
        avail_h = max_y - y - self._sy(4)
        if avail_h < self._sy(120):
            return y
        usable_h = avail_h - reserved_below if (not is_last_card and reserved_below > 0) else avail_h
        if usable_h < self._sy(120):
            usable_h = avail_h

        x0 = self._sx(20) if x0 is None else x0
        x1 = self.width - self._sx(20) if x1 is None else x1
        card_w = x1 - x0
        bw2 = self._s(2)
        ctype = card.get("type", "")

        ratio = _parse_aspect_ratio(card.get("aspect_ratio"))
        if is_last_card:
            card_h = avail_h
        elif ratio is not None:
            desired_h = int(round(card_w * ratio))
            card_h = max(self._sy(120), min(usable_h, desired_h))
        elif remaining_blocks > 0:
            card_h = max(self._sy(140), min(self._sy(460), usable_h // (1 + remaining_blocks)))
        else:
            card_h = min(self._sy(400), usable_h)
        card_h = min(card_h, avail_h)

        y1 = y + card_h
        draw.rectangle([x0, y, x1, y1], fill=255, outline=0, width=bw2)

        hdr_h = 0
        footer_h = 0
        eid = str(card.get("entity") or "").strip() if ctype == "picture-entity" else ""
        st = states.get(eid) if eid else None

        if ctype == "picture":
            title = card.get("title") or card.get("name")
            if isinstance(title, str) and title.strip():
                hdr_h = self._sy(32)
                draw.rectangle([x0, y, x1, y + hdr_h], fill=236, outline=0, width=bw2)
                draw.text(
                    (x0 + self._sx(12), y + self._sy(6)),
                    truncate_px(draw, title.strip(), self.f_sec, card_w - self._sx(24)),
                    font=self.f_sec,
                    fill=0,
                )
        elif ctype == "picture-entity":
            show_name = card.get("show_name", True) is not False
            show_state = card.get("show_state", True) is not False
            if show_name or show_state:
                footer_h = self._sy(32)

        ix0 = x0 + bw2
        iy0 = y + hdr_h + (0 if hdr_h else bw2)
        ix1 = x1 - bw2
        iy1 = y1 - footer_h - bw2
        box_w = max(1, ix1 - ix0)
        box_h = max(1, iy1 - iy0)

        url = resolve_card_image_url(card, states)
        raw_bytes = images_map.get(url) if url else None
        pasted = False
        if raw_bytes:
            try:
                fit_mode = str(card.get("fit_mode") or "contain")
                with _prepare_grayscale_image(raw_bytes, box_w, box_h, fit_mode=fit_mode) as pic:
                    pw, ph = pic.size
                    px = ix0 + (box_w - pw) // 2
                    py = iy0 + (box_h - ph) // 2
                    img.paste(pic, (px, py))
                pasted = True
            except Exception as exc:
                logger.warning("Picture decode/render failed (%s): %s", url, exc)
                pasted = False

        if not pasted:
            msg = i18n.t(self.lang, "picture_unavailable")
            mw = draw.textlength(msg, font=self.f_row)
            draw.text(
                (ix0 + (box_w - mw) / 2, iy0 + (box_h - self._sy(20)) / 2),
                msg,
                font=self.f_row,
                fill=90,
            )

        if footer_h > 0:
            fy0 = y1 - footer_h
            draw.rectangle([x0, fy0, x1, y1], fill=242, outline=0, width=bw2)
            show_name = card.get("show_name", True) is not False
            show_state = card.get("show_state", True) is not False
            val_txt = format_state(eid, st, lang=self.lang) if (show_state and eid) else ""
            vw = draw.textlength(val_txt, font=self.f_row_val) if val_txt else 0.0
            if val_txt:
                draw.text((x1 - self._sx(12) - vw, fy0 + self._sy(6)), val_txt, font=self.f_row_val, fill=0)
            if show_name:
                friendly = (
                    card.get("name")
                    or ((st or {}).get("attributes") or {}).get("friendly_name")
                    or eid
                )
                name_max = card_w - self._sx(24) - (vw + self._sx(16) if val_txt else 0)
                if friendly and name_max > self._sx(20):
                    draw.text(
                        (x0 + self._sx(12), fy0 + self._sy(6)),
                        truncate_px(draw, friendly, self.f_sec, name_max),
                        font=self.f_sec,
                        fill=0,
                    )

        if ctype == "picture-entity" and eid:
            domain = eid.split(".", 1)[0] if "." in eid else ""
            if domain in TOGGLE_DOMAINS:
                hit_boxes.append(("entity_toggle", (x0, y, x1, y1), eid))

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