"""
utils/story_card.py — Pillow renderer for Visual Story Mode dialogue scenes.
============================================================================
Renders a phone-readable 1280x720 visual-novel / two-speaker chat card as a
JPEG buffer.

Supports:
* Left & Right speaker slots (uploaded NPC photo, in-game Avatar URL, in-game
  Beyblade art, live Discord player avatar, or single-speaker / narrator).
* Active-speaker highlight vs. dimmed listener.
* Custom uploaded scene background or sleek dark stadium gradient fallback.
* Cleanly word-wrapped dialogue box with automatic font scaling.

Never raises on missing assets or network hiccups: degrades to clean initials
and returns None only on catastrophic Pillow failure.
"""

from __future__ import annotations

import io
import logging
import os
import threading
import unicodedata
import urllib.request
from collections import OrderedDict
from typing import Optional

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

log = logging.getLogger("beyblade_bot.story_card")

W, H = 1280, 720
IMAGE_QUALITY = 90

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FONT_PATHS = (
    os.path.join(_ROOT, "assets", "ui", "beycbot_font.ttf"),
    os.path.join(_ROOT, "assets", "font.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
)

_LOCK = threading.RLock()
_FONT_CACHE: dict[int, ImageFont.FreeTypeFont] = {}
_URL_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_ASSET_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_URL_CACHE_MAX = 96
_ASSET_CACHE_MAX = 96


def invalidate_asset(asset_id: Optional[str] = None) -> None:
    with _LOCK:
        if asset_id is None:
            _ASSET_CACHE.clear()
        else:
            _ASSET_CACHE.pop(str(asset_id), None)


def clear_cache() -> None:
    with _LOCK:
        _ASSET_CACHE.clear()
        _URL_CACHE.clear()


def _font(size: int) -> ImageFont.ImageFont:
    size = max(12, int(size))
    with _LOCK:
        cached = _FONT_CACHE.get(size)
        if cached is not None:
            return cached
        for path in _FONT_PATHS:
            if os.path.exists(path):
                try:
                    f = ImageFont.truetype(path, size)
                    _FONT_CACHE[size] = f
                    return f
                except Exception:
                    continue
        f = ImageFont.load_default()
        _FONT_CACHE[size] = f
        return f


def _sanitize(txt: str, *, fallback: str = "") -> str:
    txt = unicodedata.normalize("NFKC", str(txt or ""))
    out: list[str] = []
    for ch in txt:
        if ch in ("\n", "\r", "\t"):
            out.append(" " if ch == "\t" else "\n")
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N", "P", "S", "Zs")) and ord(ch) < 0x2500:
            out.append(ch)
    s = "".join(out).strip()
    return s or fallback


def _text_w(draw: ImageDraw.ImageDraw, txt: str, font: ImageFont.ImageFont) -> int:
    if not txt:
        return 0
    box = draw.textbbox((0, 0), txt, font=font)
    return int(box[2] - box[0])


def _parse_color(value, default: tuple[int, int, int] = (59, 130, 246)) -> tuple[int, int, int]:
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        return (int(value[0]) & 255, int(value[1]) & 255, int(value[2]) & 255)
    raw = str(value or "").strip().lstrip("#")
    if len(raw) == 6:
        try:
            return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
        except ValueError:
            pass
    return default


def _fetch_url_bytes(url: str) -> Optional[bytes]:
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    with _LOCK:
        hit = _URL_CACHE.get(url)
        if hit is not None:
            _URL_CACHE.move_to_end(url)
            return hit
    try:
        from cogs.story.story_store import validate_image_url_syntax
        validate_image_url_syntax(str(url))
        req = urllib.request.Request(url, headers={"User-Agent": "Beycord/1.0"})
        max_bytes = 8 * 1024 * 1024
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read(max_bytes + 1)
        if not raw or len(raw) > max_bytes:
            return None
        with _LOCK:
            _URL_CACHE[url] = raw
            _URL_CACHE.move_to_end(url)
            while len(_URL_CACHE) > _URL_CACHE_MAX:
                _URL_CACHE.popitem(last=False)
        return raw
    except Exception:
        log.debug("[story_card] failed to fetch %s", url, exc_info=True)
        return None


def _load_speaker_image(speaker: dict, size: tuple[int, int]) -> Optional[Image.Image]:
    """Load portrait image from bytes, asset_id, local Bey art, or URL."""
    raw_bytes = speaker.get("image_bytes")
    if raw_bytes:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as src:
                img = ImageOps.exif_transpose(src).convert("RGBA")
                return _fit_portrait(img, size, transparent_contain=False)
        except Exception:
            pass

    blade_name = speaker.get("blade_name")
    if blade_name:
        try:
            from utils.image_generator import _blade_art
            art = _blade_art(str(blade_name), min(size) - 24)
            if art is not None:
                return _fit_portrait(art.convert("RGBA"), size, transparent_contain=True)
        except Exception:
            pass

    url = speaker.get("avatar_url") or speaker.get("image_url")
    if url:
        data = _fetch_url_bytes(str(url))
        if data:
            try:
                with Image.open(io.BytesIO(data)) as src:
                    img = ImageOps.exif_transpose(src).convert("RGBA")
                    has_alpha = img.getextrema()[3][0] < 240
                    return _fit_portrait(img, size, transparent_contain=has_alpha)
            except Exception:
                pass
    return None


def _fit_portrait(img: Image.Image, size: tuple[int, int], *,
                  transparent_contain: bool) -> Image.Image:
    w, h = size
    if transparent_contain:
        contained = ImageOps.contain(img, (w - 24, h - 24), Image.LANCZOS)
        canvas = Image.new("RGBA", size, (18, 22, 36, 255))
        cx = (w - contained.width) // 2
        cy = (h - contained.height) // 2
        canvas.paste(contained, (cx, cy), contained)
        return canvas
    return ImageOps.fit(img, size, method=Image.LANCZOS).convert("RGBA")


def _default_backdrop(left_col: tuple[int, int, int],
                      right_col: tuple[int, int, int]) -> Image.Image:
    base = Image.new("RGBA", (W, H), (14, 17, 28, 255))
    draw = ImageDraw.Draw(base)
    # Vertical gradient
    for y in range(H):
        t = y / max(1, H - 1)
        r = int(16 + (26 - 16) * t)
        g = int(19 + (22 - 19) * t)
        b = int(32 + (46 - 32) * t)
        draw.line((0, y, W, y), fill=(r, g, b, 255))

    # Subtle side glows behind the two speaker zones
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for radius, alpha in ((290, 26), (210, 32), (140, 38)):
        gd.ellipse((248 - radius, 255 - radius, 248 + radius, 255 + radius),
                   fill=(*left_col, alpha))
        gd.ellipse((W - 248 - radius, 255 - radius, W - 248 + radius, 255 + radius),
                   fill=(*right_col, alpha))
    base.alpha_composite(glow)

    # Subtle diagonal stadium lines
    grid = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grid)
    for x in range(-H, W + H, 64):
        gdraw.line((x, 0, x + 220, H), fill=(255, 255, 255, 9), width=2)
    base.alpha_composite(grid)
    return base


def _backdrop(bg_bytes: Optional[bytes], left_col: tuple[int, int, int],
              right_col: tuple[int, int, int],
              bg_url: Optional[str] = None) -> Image.Image:
    if not bg_bytes and bg_url:
        bg_bytes = _fetch_url_bytes(bg_url)
    if bg_bytes:
        try:
            with Image.open(io.BytesIO(bg_bytes)) as src:
                img = ImageOps.exif_transpose(src).convert("RGBA")
                fitted = ImageOps.fit(img, (W, H), method=Image.LANCZOS)
                # Dark scrim for UI legibility
                scrim = Image.new("RGBA", (W, H), (10, 12, 22, 110))
                fitted.alpha_composite(scrim)
                return fitted
        except Exception:
            log.debug("[story_card] bg decode failed, using default", exc_info=True)
    return _default_backdrop(left_col, right_col)


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle((0, 0, size[0], size[1]), radius=radius, fill=255)
    return mask


def _draw_speaker_card(canvas: Image.Image, box: tuple[int, int, int, int],
                       speaker: dict, *, is_active: bool, is_dimmed: bool,
                       align: str) -> None:
    x0, y0, x1, y1 = box
    cw, ch = x1 - x0, y1 - y0
    accent = _parse_color(speaker.get("accent"))
    name = _sanitize(speaker.get("name") or "Speaker", fallback="Speaker")

    # Outer glow when speaking
    if is_active:
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        for pad, alpha in ((14, 42), (8, 70)):
            gd.rounded_rectangle(
                (x0 - pad, y0 - pad, x1 + pad, y1 + pad),
                radius=28, fill=(*accent, alpha),
            )
        canvas.alpha_composite(glow)

    # Portrait or fallback initial card
    portrait = _load_speaker_image(speaker, (cw, ch))
    if portrait is None:
        portrait = Image.new("RGBA", (cw, ch), (24, 29, 46, 255))
        pd = ImageDraw.Draw(portrait)
        cx, cy = cw // 2, (ch - 48) // 2
        pd.ellipse((cx - 86, cy - 86, cx + 86, cy + 86),
                   fill=(*accent, 55), outline=(*accent, 210), width=4)
        initial = name[:1].upper() or "?"
        ifont = _font(88)
        iw = _text_w(pd, initial, ifont)
        pd.text((cx - iw // 2, cy - 52), initial, font=ifont, fill=(242, 245, 252, 255))

    if is_dimmed:
        portrait = ImageEnhance.Brightness(portrait).enhance(0.50)

    # Bottom gradient inside portrait for crisp nameplate contrast
    overlay = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    bar_h = 68
    for row in range(bar_h):
        alpha = int(215 * (row / max(1, bar_h - 1)))
        od.line((0, ch - bar_h + row, cw, ch - bar_h + row),
                fill=(10, 12, 20, alpha))
    portrait.alpha_composite(overlay)

    # Mask & composite onto main canvas
    masked = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    masked.paste(portrait, (0, 0), _rounded_mask((cw, ch), 22))
    canvas.alpha_composite(masked, (x0, y0))

    # Card border & nameplate
    draw = ImageDraw.Draw(canvas)
    border_col = (*accent, 255) if is_active else (90, 98, 122, 165)
    draw.rounded_rectangle(box, radius=22, outline=border_col,
                           width=(5 if is_active else 2))

    # Nameplate text inside bottom of card
    nfont = _font(24)
    label = _truncate_text(draw, name, nfont, cw - 28)
    lw = _text_w(draw, label, nfont)
    draw.text((x0 + (cw - lw) // 2, y1 - 44), label, font=nfont,
              fill=(248, 250, 255) if is_active else (188, 194, 210))

    # "SPEAKING" badge
    if is_active:
        bfont = _font(15)
        badge = "SPEAKING"
        bw = _text_w(draw, badge, bfont) + 22
        bx0 = x0 + 16 if align == "left" else x1 - bw - 16
        by0 = y0 + 14
        draw.rounded_rectangle((bx0, by0, bx0 + bw, by0 + 28),
                               radius=14, fill=(*accent, 240))
        draw.text((bx0 + 11, by0 + 5), badge, font=bfont, fill=(255, 255, 255))


def _truncate_text(draw: ImageDraw.ImageDraw, text: str,
                   font: ImageFont.ImageFont, max_w: int) -> str:
    if _text_w(draw, text, font) <= max_w:
        return text
    cur = text
    while len(cur) > 1 and _text_w(draw, cur + "...", font) > max_w:
        cur = cur[:-1]
    return cur.rstrip() + "..."


def _wrap_dialogue(draw: ImageDraw.ImageDraw, text: str,
                   font: ImageFont.ImageFont, max_w: int) -> list[str]:
    lines: list[str] = []
    for raw_para in (text or "").splitlines() or [""]:
        words = raw_para.split()
        if not words:
            lines.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            cand = f"{cur} {w}"
            if _text_w(draw, cand, font) <= max_w:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines or [""]


def render_story_scene_card(
    *,
    chapter_title: str,
    scene_index: int,
    total_scenes: int,
    dialogue: str,
    active_side: str = "left",
    left_speaker: Optional[dict] = None,
    right_speaker: Optional[dict] = None,
    speaker_override: str = "",
    bg_bytes: Optional[bytes] = None,
    bg_url: Optional[str] = None,
    battle_label: str = "",
) -> Optional[io.BytesIO]:
    """Render a 1280x720 visual story dialogue card into a JPEG BytesIO."""
    try:
        left_col = _parse_color((left_speaker or {}).get("accent"), (59, 130, 246))
        right_col = _parse_color((right_speaker or {}).get("accent"), (239, 68, 68))

        canvas = _backdrop(bg_bytes, left_col, right_col, bg_url=bg_url)
        draw = ImageDraw.Draw(canvas)

        # ── Top header bar ────────────────────────────────────────────────────
        ch_label = _truncate_text(
            draw,
            _sanitize(chapter_title, fallback="Story Mode"),
            _font(20),
            640,
        )
        hfont = _font(20)
        ch_w = _text_w(draw, ch_label, hfont) + 32
        draw.rounded_rectangle((48, 18, 48 + ch_w, 56), radius=18,
                               fill=(14, 18, 30, 215), outline=(255, 255, 255, 45), width=2)
        draw.text((64, 26), ch_label, font=hfont, fill=(235, 240, 250))

        counter_txt = f"Scene {max(1, scene_index + 1)} / {max(1, total_scenes)}"
        cw = _text_w(draw, counter_txt, hfont) + 30
        cx0 = W - 48 - cw
        draw.rounded_rectangle((cx0, 18, W - 48, 56), radius=18,
                               fill=(14, 18, 30, 215), outline=(255, 255, 255, 45), width=2)
        draw.text((cx0 + 15, 26), counter_txt, font=hfont, fill=(210, 220, 238))

        if battle_label:
            blabel = _truncate_text(
                draw,
                f"BATTLE: {_sanitize(battle_label, fallback='Checkpoint')}",
                _font(18),
                360,
            )
            bfont = _font(18)
            bw = _text_w(draw, blabel, bfont) + 28
            bx0 = cx0 - bw - 12
            draw.rounded_rectangle((bx0, 18, bx0 + bw, 56), radius=18,
                                   fill=(185, 28, 28, 225), outline=(252, 165, 165, 180), width=2)
            draw.text((bx0 + 14, 27), blabel, font=bfont, fill=(255, 245, 245))

        # ── Two-speaker portrait stage ────────────────────────────────────────
        side = active_side if active_side in ("left", "right", "narrator") else "left"
        left_box = (72, 82, 412, 422)
        right_box = (W - 412, 82, W - 72, 422)

        if left_speaker and right_speaker:
            _draw_speaker_card(
                canvas, left_box, left_speaker,
                is_active=(side == "left"),
                is_dimmed=(side != "left"),
                align="left",
            )
            _draw_speaker_card(
                canvas, right_box, right_speaker,
                is_active=(side == "right"),
                is_dimmed=(side != "right"),
                align="right",
            )
            # Subtle center conversation indicator
            draw = ImageDraw.Draw(canvas)
            mid_col = left_col if side == "left" else (right_col if side == "right" else (148, 163, 184))
            arrow = "<<<" if side == "left" else (">>>" if side == "right" else "...")
            afont = _font(26)
            aw = _text_w(draw, arrow, afont)
            draw.rounded_rectangle((W // 2 - 52, 232, W // 2 + 52, 274), radius=21,
                                   fill=(15, 20, 34, 210), outline=(*mid_col, 190), width=2)
            draw.text((W // 2 - aw // 2, 239), arrow, font=afont, fill=(240, 245, 255))
        elif left_speaker:
            center_box = (W // 2 - 170, 82, W // 2 + 170, 422)
            _draw_speaker_card(
                canvas, center_box, left_speaker,
                is_active=(side != "narrator"),
                is_dimmed=(side == "narrator"),
                align="left",
            )
        elif right_speaker:
            center_box = (W // 2 - 170, 82, W // 2 + 170, 422)
            _draw_speaker_card(
                canvas, center_box, right_speaker,
                is_active=(side != "narrator"),
                is_dimmed=(side == "narrator"),
                align="right",
            )

        # ── Dialogue panel ────────────────────────────────────────────────────
        draw = ImageDraw.Draw(canvas)
        if side == "left" and left_speaker:
            box_accent = left_col
            default_speaker = left_speaker.get("name") or "Speaker"
        elif side == "right" and right_speaker:
            box_accent = right_col
            default_speaker = right_speaker.get("name") or "Speaker"
        else:
            box_accent = (245, 158, 11)
            default_speaker = "Narrator"

        speaker_name = _sanitize(speaker_override or default_speaker, fallback="Narrator")

        panel_box = (48, 456, W - 48, H - 26)
        panel_overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(panel_overlay)
        pd.rounded_rectangle(panel_box, radius=24, fill=(13, 17, 29, 235),
                             outline=(*box_accent, 210), width=3)
        canvas.alpha_composite(panel_overlay)
        draw = ImageDraw.Draw(canvas)

        # Speaker nameplate pill
        sfont = _font(23)
        sp_txt = _truncate_text(draw, speaker_name, sfont, 460)
        sp_w = max(140, _text_w(draw, sp_txt, sfont) + 40)
        pill_x0 = 84 if side != "right" else (W - 84 - sp_w)
        draw.rounded_rectangle((pill_x0, 434, pill_x0 + sp_w, 476),
                               radius=16, fill=(*box_accent, 255))
        tx = pill_x0 + (sp_w - _text_w(draw, sp_txt, sfont)) // 2
        draw.text((tx, 443), sp_txt, font=sfont, fill=(255, 255, 255))

        # Dialogue text with automatic fit across 30 -> 26 -> 22 -> 19
        body_raw = _sanitize(dialogue, fallback="...")
        text_x = 84
        text_y = 496
        max_text_w = W - 168
        max_text_h = (H - 42) - text_y

        chosen_font = _font(26)
        chosen_lines = [body_raw]
        for fsize in (28, 25, 22, 19):
            tf = _font(fsize)
            wrapped = _wrap_dialogue(draw, body_raw, tf, max_text_w)
            line_h = int(fsize * 1.36)
            if len(wrapped) * line_h <= max_text_h:
                chosen_font = tf
                chosen_lines = wrapped
                break
            chosen_font = tf
            chosen_lines = wrapped

        line_h = int(chosen_font.size * 1.36) if hasattr(chosen_font, "size") else 28
        max_lines = max(1, max_text_h // max(18, line_h))
        if len(chosen_lines) > max_lines:
            chosen_lines = chosen_lines[:max_lines]
            chosen_lines[-1] = _truncate_text(
                draw, chosen_lines[-1], chosen_font, max_text_w
            )

        for idx, line in enumerate(chosen_lines):
            draw.text((text_x, text_y + idx * line_h), line,
                      font=chosen_font, fill=(238, 242, 250))

        out = io.BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=IMAGE_QUALITY, optimize=True)
        out.seek(0)
        return out
    except Exception:
        log.exception("[story_card] failed to render story scene")
        return None
