"""Pure Pillow Midnight Winter & Gold visual primitives + Profile Card renderer.

Zero external frame assets required: every gradient, glow, crystal snowflake,
glass panel, and gold trim is synthesized deterministically in memory so the
Winter Stadium 2026 cosmetics never suffer from missing-file fallbacks.
"""
from __future__ import annotations

import math
import random
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONT_PATH = ROOT / "assets" / "ui" / "beycbot_font.ttf"

# ── Midnight Winter & Gold Palette ────────────────────────────────────────────
BG_TOP = (6, 16, 36)
BG_MID = (13, 31, 60)
BG_BOT = (22, 44, 80)

PANEL_FILL = (11, 24, 48, 212)
PANEL_INNER = (16, 35, 66, 195)
BAR_TRACK = (20, 42, 74, 235)

FROST_CYAN = (108, 229, 255)
FROST_SOFT = (182, 240, 255)
GOLD = (242, 201, 107)
GOLD_DEEP = (196, 148, 56)
WHITE = (242, 247, 255)
SUBTEXT = (166, 192, 222)
DIM = (116, 142, 176)

STAT_COLORS = {
    "ATK": (255, 118, 125),
    "DEF": (108, 229, 255),
    "STA": (122, 235, 178),
    "HP": (242, 201, 107),
    "SP": (196, 152, 255),
}

WINTER_PROFILE_SIZE = (1400, 880)


@lru_cache(maxsize=64)
def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        if FONT_PATH.is_file():
            return ImageFont.truetype(str(FONT_PATH), size)
    except Exception:
        pass
    for fallback in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            if Path(fallback).is_file():
                return ImageFont.truetype(fallback, size)
        except Exception:
            pass
    return ImageFont.load_default()


def fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    *,
    floor: int = 14,
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, str]:
    s = str(text or "")
    for size in range(start_size, floor - 1, -1):
        f = font(size)
        if draw.textlength(s, font=f) <= max_width:
            return f, s
    f = font(floor)
    while s and draw.textlength(s + "…", font=f) > max_width:
        s = s[:-1]
    return f, (s.rstrip() + "…" if s else "")


def draw_snowflake(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int, int],
    *,
    angle_offset: float = 0.0,
    width: int = 2,
) -> None:
    """Draw a crisp 6-pointed geometric crystal snowflake."""
    for i in range(6):
        ang = angle_offset + i * (math.pi / 3.0)
        x2 = cx + math.cos(ang) * radius
        y2 = cy + math.sin(ang) * radius
        draw.line((cx, cy, x2, y2), fill=color, width=width)
        if radius >= 9:
            branch_r = radius * 0.38
            bx = cx + math.cos(ang) * (radius * 0.62)
            by = cy + math.sin(ang) * (radius * 0.62)
            for sign in (-1, 1):
                bang = ang + sign * (math.pi / 4.2)
                draw.line(
                    (bx, by, bx + math.cos(bang) * branch_r, by + math.sin(bang) * branch_r),
                    fill=color,
                    width=max(1, width - 1),
                )


def make_winter_backdrop(width: int, height: int, seed: str = "winter_stadium") -> Image.Image:
    """Create the Midnight Winter & Gold background canvas (RGBA)."""
    # Fast 1-pixel wide gradient resized smoothly across width.
    strip = Image.new("RGB", (1, height))
    px = strip.load()
    for y in range(height):
        t = y / max(1, height - 1)
        if t < 0.55:
            u = t / 0.55
            col = tuple(int(BG_TOP[i] + (BG_MID[i] - BG_TOP[i]) * u) for i in range(3))
        else:
            u = (t - 0.55) / 0.45
            col = tuple(int(BG_MID[i] + (BG_BOT[i] - BG_MID[i]) * u) for i in range(3))
        px[0, y] = col
    base = strip.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")

    # Soft aurora / frost radial glows
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-180, -160, int(width * 0.52), int(height * 0.62)), fill=(52, 168, 224, 52))
    gd.ellipse((int(width * 0.58), int(height * 0.45), width + 200, height + 220), fill=(242, 196, 98, 42))
    gd.ellipse((int(width * 0.35), -140, int(width * 0.92), int(height * 0.42)), fill=(96, 214, 255, 34))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=65))
    base = Image.alpha_composite(base, glow)

    # Subtle diagonal stadium energy lines + deterministic snowflakes
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    rng = random.Random(str(seed))

    for idx in range(5):
        x0 = -120 + idx * int(width * 0.28)
        od.line((x0, height, x0 + 360, 0), fill=(108, 229, 255, 16), width=2)

    # Snowflakes (large background crystals + medium + tiny bokeh dots)
    for _ in range(20):
        cx = rng.uniform(24, width - 24)
        cy = rng.uniform(24, height - 24)
        r = rng.uniform(12, 30)
        alpha = rng.randint(42, 86)
        col = (*FROST_SOFT, alpha) if rng.random() > 0.30 else (*GOLD, alpha)
        draw_snowflake(od, cx, cy, r, col, angle_offset=rng.uniform(0, math.pi), width=2)

    for _ in range(80):
        cx = rng.uniform(10, width - 10)
        cy = rng.uniform(10, height - 10)
        r = rng.uniform(1.4, 4.4)
        alpha = rng.randint(60, 175)
        col = (*WHITE, alpha) if rng.random() > 0.2 else (*GOLD, alpha)
        od.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)

    base = Image.alpha_composite(base, overlay)

    # Outer double frame (frost cyan + inner gold hairline)
    fd = ImageDraw.Draw(base)
    fd.rounded_rectangle((14, 14, width - 15, height - 15), radius=28, outline=(*FROST_CYAN, 155), width=3)
    fd.rounded_rectangle((24, 24, width - 25, height - 25), radius=22, outline=(*GOLD, 125), width=2)

    # Corner crystal accents
    for (cx, cy) in ((36, 36), (width - 37, 36), (36, height - 37), (width - 37, height - 37)):
        draw_snowflake(fd, cx, cy, 11, (*GOLD, 215), width=2)

    return base


def draw_glass_panel(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int = 20,
    fill: tuple[int, int, int, int] = PANEL_FILL,
    outline: tuple[int, int, int, int] = (*FROST_CYAN, 115),
    width: int = 2,
) -> None:
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)
    # Subtle top frost sheen line
    x0, y0, x1, _ = box
    ld.line((x0 + radius, y0 + 2, x1 - radius, y0 + 2), fill=(215, 245, 255, 85), width=2)
    canvas.alpha_composite(layer)


def draw_stat_bar(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    label: str,
    value_text: str,
    ratio: float,
    color: tuple[int, int, int],
) -> None:
    x0, y0, x1, y1 = box
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(box, radius=10, fill=BAR_TRACK, outline=(*FROST_CYAN, 70), width=1)
    ratio = max(0.0, min(1.0, float(ratio)))

    # Crisp bottom fill track keeps white labels 100% readable at every percentage.
    pad_x = 12
    track_h = 8
    ty1 = y1 - 7
    ty0 = ty1 - track_h
    draw.rounded_rectangle((x0 + pad_x, ty0, x1 - pad_x, ty1), radius=4, fill=(10, 22, 42, 230))
    inner_w = max(0, (x1 - x0 - pad_x * 2))
    fill_w = int(round(inner_w * ratio))
    if fill_w > 0:
        draw.rounded_rectangle(
            (x0 + pad_x, ty0, x0 + pad_x + max(6 if ratio > 0 else 0, fill_w), ty1),
            radius=4,
            fill=(*color, 235),
        )

    lf = font(16)
    vf = font(17)
    text_cy = y0 + max(12, (ty0 - y0) // 2)
    draw.text((x0 + pad_x, text_cy), label, font=lf, fill=SUBTEXT, anchor="lm")
    draw.text((x1 - pad_x, text_cy), value_text, font=vf, fill=WHITE, anchor="rm")


def paste_circular_image(
    canvas: Image.Image,
    center: tuple[int, int],
    radius: int,
    source: Image.Image | None,
    *,
    fallback_text: str = "?",
    ring_color: tuple[int, int, int] = GOLD,
    outer_glow: tuple[int, int, int] = FROST_CYAN,
) -> None:
    cx, cy = center
    d = ImageDraw.Draw(canvas)
    d.ellipse((cx - radius - 8, cy - radius - 8, cx + radius + 8, cy + radius + 8), outline=(*outer_glow, 115), width=3)
    d.ellipse((cx - radius - 3, cy - radius - 3, cx + radius + 3, cy + radius + 3), fill=(10, 22, 44, 255), outline=(*ring_color, 235), width=4)

    size = radius * 2
    if source is not None:
        img = source.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        canvas.paste(img, (cx - radius, cy - radius), mask)
    else:
        f = font(max(24, int(radius * 0.72)))
        ch = (fallback_text or "?").strip()[:1].upper()
        d.text((cx, cy), ch, font=f, fill=GOLD, anchor="mm")


def _safe_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def render_winter_profile_card(
    player: dict,
    profile: dict,
    blade: dict | None,
    *,
    total_beys: int | None = None,
    rank_position: int | None = None,
    avatar_url: str | None = None,
    avatar_loader=None,
    blade_loader=None,
    tier_fn=None,
    level_fn=None,
) -> Image.Image:
    """Render the complete 1400×880 Midnight Winter & Gold Profile Card (RGBA)."""
    w, h = WINTER_PROFILE_SIZE
    name = str(player.get("name") or "Blader").strip() or "Blader"
    canvas = make_winter_backdrop(w, h, seed=f"profile:{name}:{player.get('id', 0)}")

    # Header banner
    draw_glass_panel(canvas, (46, 46, w - 46, 206), radius=22, outline=(*GOLD, 165), width=2)
    draw = ImageDraw.Draw(canvas)

    # Avatar disc
    avatar_img = avatar_loader(avatar_url, 128) if (avatar_loader and avatar_url) else None
    paste_circular_image(
        canvas, (130, 126), 58, avatar_img,
        fallback_text=name, ring_color=GOLD, outer_glow=FROST_CYAN,
    )

    rank_score = max(0, _safe_int(profile.get("rank_score")))
    xp = max(0, _safe_int(profile.get("xp")))
    tier_name, tier_col = ("Rookie", FROST_CYAN)
    if tier_fn:
        try:
            t_info = tier_fn(rank_score)
            tier_name, tier_col = str(t_info[0]), t_info[1]
        except Exception:
            pass
    level, lvl_cur, lvl_span = (1, 0, 100)
    if level_fn:
        try:
            level, lvl_cur, lvl_span = level_fn(xp)
        except Exception:
            pass

    nf, ntxt = fit_text(draw, name.upper(), 710, 44, floor=22)
    draw.text((216, 98), ntxt, font=nf, fill=WHITE, anchor="lm")

    # Subtitle badge line
    badge_text = f"❄  WINTER STADIUM 2026   •   {tier_name.upper()}   •   LV {level}"
    draw.text((218, 146), badge_text, font=font(20), fill=GOLD, anchor="lm")

    # Rank pill on right side of header
    rank_label = f"#{rank_position}" if rank_position else "UNRANKED"
    draw_glass_panel(canvas, (w - 290, 74, w - 76, 178), radius=16, fill=PANEL_INNER, outline=(*FROST_CYAN, 150))
    d2 = ImageDraw.Draw(canvas)
    d2.text((w - 183, 104), "GLOBAL RANK", font=font(15), fill=FROST_SOFT, anchor="mm")
    d2.text((w - 183, 143), rank_label, font=font(34), fill=GOLD if rank_position else SUBTEXT, anchor="mm")

    # ── Left Column: Stats & Progress ─────────────────────────────────────────
    draw_glass_panel(canvas, (46, 228, 796, 804), radius=22)
    d3 = ImageDraw.Draw(canvas)
    d3.text((78, 260), "BLADER STATISTICS", font=font(22), fill=FROST_CYAN, anchor="lm")
    d3.line((78, 282, 764, 282), fill=(*GOLD, 115), width=2)

    wins = max(0, _safe_int(profile.get("wins")))
    losses = max(0, _safe_int(profile.get("losses")))
    total_matches = wins + losses
    win_rate = f"{(wins / total_matches * 100):.1f}%" if total_matches else "—"
    coins = _safe_int(profile.get("coins"))
    streak = _safe_int(profile.get("win_streak"))
    best = _safe_int(profile.get("best_streak"))
    owned = len(set(profile.get("inventory") or []))
    xmas = profile.get("xmas_2026") if isinstance(profile.get("xmas_2026"), dict) else {}
    snowflakes = _safe_int(xmas.get("snowflakes"))

    tiles = [
        ("WINS", f"{wins:,}", FROST_CYAN),
        ("LOSSES", f"{losses:,}", (255, 130, 140)),
        ("WIN RATE", win_rate, (122, 235, 178)),
        ("BEYCOINS", f"{coins:,}", GOLD),
        ("RANK SCORE", f"{rank_score:,}", tier_col if isinstance(tier_col, tuple) else FROST_CYAN),
        ("SNOWFLAKES", f"{snowflakes:,}", FROST_SOFT),
    ]
    tx0, ty0 = 78, 306
    tw, th = 216, 108
    gap_x, gap_y = 18, 16
    for idx, (lbl, val, col) in enumerate(tiles):
        r, c = divmod(idx, 3)
        bx0 = tx0 + c * (tw + gap_x)
        by0 = ty0 + r * (th + gap_y)
        draw_glass_panel(canvas, (bx0, by0, bx0 + tw, by0 + th), radius=14, fill=PANEL_INNER, outline=(*col, 135))
        td = ImageDraw.Draw(canvas)
        td.text((bx0 + 18, by0 + 30), lbl, font=font(15), fill=SUBTEXT, anchor="lm")
        vf, vtxt = fit_text(td, val, tw - 34, 30, floor=16)
        td.text((bx0 + 18, by0 + 70), vtxt, font=vf, fill=col, anchor="lm")

    # Progress bars
    lvl_ratio = (lvl_cur / max(1, lvl_span)) if lvl_span else 1.0
    draw_stat_bar(canvas, (78, 566, 764, 610), "TRAINER XP", f"LV {level}  ({lvl_cur:,} / {lvl_span:,})", lvl_ratio, FROST_CYAN)
    coll_total = max(owned, total_beys or owned or 1)
    draw_stat_bar(canvas, (78, 628, 764, 672), "COLLECTION", f"{owned} / {total_beys or owned} BEYS", owned / coll_total, GOLD)

    # Extra info row
    draw_glass_panel(canvas, (78, 694, 764, 774), radius=14, fill=PANEL_INNER, outline=(*GOLD, 95))
    rd = ImageDraw.Draw(canvas)
    extra = f"STREAK: {streak}   •   BEST STREAK: {best}"
    if player.get("guild_name"):
        extra += f"   •   CLAN: {str(player['guild_name']).upper()}"
    ef, etxt = fit_text(rd, extra, 646, 20, floor=14)
    rd.text((421, 734), etxt, font=ef, fill=FROST_SOFT, anchor="mm")

    # ── Right Column: Equipped Beyblade ───────────────────────────────────────
    draw_glass_panel(canvas, (820, 228, w - 46, 804), radius=22, outline=(*GOLD, 145))
    bd = ImageDraw.Draw(canvas)
    bd.text((852, 260), "EQUIPPED BEYBLADE", font=font(22), fill=GOLD, anchor="lm")
    bd.line((852, 282, w - 78, 282), fill=(*FROST_CYAN, 115), width=2)

    cx = (820 + w - 46) // 2
    if not blade:
        paste_circular_image(canvas, (cx, 412), 92, None, fallback_text="?", ring_color=FROST_CYAN, outer_glow=GOLD)
        d_empty = ImageDraw.Draw(canvas)
        d_empty.text((cx, 540), "NO BEY EQUIPPED", font=font(26), fill=DIM, anchor="mm")
        d_empty.text((cx, 582), "USE  ;equip <name>", font=font(18), fill=SUBTEXT, anchor="mm")
    else:
        bname = str(blade.get("name") or "Unknown")
        brarity = str(blade.get("rarity") or "Common").upper()
        btype = str(blade.get("type") or "—").upper()
        blvl = _safe_int(blade.get("level"), 1) or 1
        bart = blade_loader(bname, 184) if blade_loader else None
        paste_circular_image(canvas, (cx, 404), 92, bart, fallback_text=bname, ring_color=GOLD, outer_glow=FROST_CYAN)

        d_bey = ImageDraw.Draw(canvas)
        bf, btxt = fit_text(d_bey, bname.upper(), 470, 30, floor=16)
        d_bey.text((cx, 526), btxt, font=bf, fill=WHITE, anchor="mm")
        d_bey.text((cx, 558), f"{brarity}  •  {btype}  •  LV {blvl}", font=font(16), fill=GOLD, anchor="mm")

        stats = blade.get("stats") if isinstance(blade.get("stats"), dict) else {}
        raw_hp = _safe_int(stats.get("hp"))
        hp_display = raw_hp if raw_hp >= 1000 else raw_hp * 15
        s_rows = (
            ("ATK", _safe_int(stats.get("attack")), 260),
            ("DEF", _safe_int(stats.get("defense")), 260),
            ("STA", _safe_int(stats.get("stamina")), 260),
            ("HP", hp_display, 3000),
        )
        sy = 588
        for slbl, sval, smax in s_rows:
            draw_stat_bar(canvas, (858, sy, w - 84, sy + 40), slbl, str(sval), sval / max(1, smax), STAT_COLORS[slbl])
            sy += 50

    # Footer
    fd = ImageDraw.Draw(canvas)
    fd.text((w // 2, h - 42), "BEYCORD   •   WINTER STADIUM 2026   •   EXCLUSIVE EDITION", font=font(15), fill=DIM, anchor="mm")
    return canvas
