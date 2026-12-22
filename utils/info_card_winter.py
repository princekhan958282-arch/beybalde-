"""Pure Pillow Midnight Winter & Gold ;info Card renderer.

Works for ALL Beyblades regardless of ability count (1, 2, 3, or 0 abilities).
Returns an io.BytesIO PNG buffer, or None on unexpected error so the router
falls back cleanly to the standard v2 ;info card.
"""
from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from utils import bey_levels, info_card_legacy as legacy
from utils import winter_theme as W
from utils.hp_system import blade_hp_stat

log = logging.getLogger("beyblade_bot.info_card_winter")

INFO_SIZE = (1440, 1020)


def _wrap_lines(draw: ImageDraw.ImageDraw, text: str, fnt, max_width: int) -> list[str]:
    words = str(text or "").split()
    lines: list[str] = []
    cur = ""
    for word in words:
        probe = (cur + " " + word).strip()
        if draw.textlength(probe, font=fnt) <= max_width:
            cur = probe
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def _load_blade_art(blade: dict, size: int) -> Image.Image | None:
    try:
        from utils.info_card_v2 import _load_source

        path = legacy._local_art_path(str(blade.get("name", "")))
        source = str(path or blade.get("image_url") or "")
        if source and not source.startswith(("https://", "http://")):
            p = Path(source)
            if not p.is_absolute():
                p = W.ROOT / p
            source = str(p)
        img = _load_source(source) if source else None
        if img is not None:
            return img.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        log.debug("winter info card art load failed for %s", blade.get("name"))
    return None


def _collect_abilities(blade: dict) -> list[dict]:
    try:
        raw = legacy._collect_abilities(blade)
        if isinstance(raw, list):
            return [a for a in raw if isinstance(a, dict)]
    except Exception:
        pass
    out = []
    for k in ("ability", "ability_2"):
        v = blade.get(k)
        if isinstance(v, dict):
            out.append(v)
    if isinstance(blade.get("abilities"), list):
        out.extend(a for a in blade["abilities"] if isinstance(a, dict))
    return out


def render(blade: dict, parts: Optional[dict] = None) -> "io.BytesIO | None":
    """Render the Midnight Winter & Gold ;info card as PNG BytesIO."""
    try:
        w, h = INFO_SIZE
        name = str(blade.get("name") or "Unknown Beyblade")
        rarity = str(blade.get("rarity") or "Common")
        btype = str(blade.get("type") or "Balance")
        spin = str(blade.get("spin") or blade.get("spin_direction") or "Right")
        level = int(blade.get("level") or 1)

        canvas = W.make_winter_backdrop(w, h, seed=f"info:{name}:{rarity}")

        # ── Header Strip ──────────────────────────────────────────────────────
        W.draw_glass_panel(canvas, (46, 46, w - 46, 152), radius=20, outline=(*W.GOLD, 165))
        hd = ImageDraw.Draw(canvas)
        nf, ntxt = W.fit_text(hd, name.upper(), 900, 44, floor=20)
        hd.text((80, 99), ntxt, font=nf, fill=W.WHITE, anchor="lm")

        # Badges right-aligned
        badge = f"{rarity.upper()}  •  {btype.upper()}  •  {spin.upper()} SPIN"
        bf, btxt = W.fit_text(hd, badge, 410, 18, floor=13)
        hd.text((w - 82, 84), btxt, font=bf, fill=W.GOLD, anchor="rm")
        hd.text((w - 82, 118), f"WINTER STADIUM 2026  •  LV {level}", font=W.font(15), fill=W.FROST_CYAN, anchor="rm")

        # ── Left Panel: Blade Art + Identity ──────────────────────────────────
        W.draw_glass_panel(canvas, (46, 176, 514, 938), radius=22, outline=(*W.FROST_CYAN, 145))
        art = _load_blade_art(blade, 340)
        W.paste_circular_image(
            canvas, (280, 396), 162, art,
            fallback_text=name, ring_color=W.GOLD, outer_glow=W.FROST_CYAN,
        )

        # Stats summary under art
        stats = blade.get("stats") if isinstance(blade.get("stats"), dict) else {}
        atk = int(stats.get("attack") or 0)
        dfn = int(stats.get("defense") or 0)
        sta = int(stats.get("stamina") or 0)
        sp = int(stats.get("special") or 0)
        try:
            hp_stat = int(blade_hp_stat(blade) or 0)
        except Exception:
            hp_stat = int(stats.get("hp") or 0)
        if hp_stat <= 0:
            hp_stat = int(stats.get("hp") or 0)
        # Convert HP stat to display pool if low raw stat
        hp_display = hp_stat if hp_stat >= 1000 else hp_stat * 15

        ld = ImageDraw.Draw(canvas)
        ld.line((80, 594, 480, 594), fill=(*W.GOLD, 115), width=2)
        ld.text((280, 622), "COMBAT PROFILE", font=W.font(20), fill=W.FROST_CYAN, anchor="mm")

        bars = [
            ("ATK", str(atk), atk / 260, W.STAT_COLORS["ATK"]),
            ("DEF", str(dfn), dfn / 260, W.STAT_COLORS["DEF"]),
            ("STA", str(sta), sta / 260, W.STAT_COLORS["STA"]),
            ("SP", str(sp), sp / 260, W.STAT_COLORS["SP"]),
            ("HP", f"{hp_display:,}", hp_display / 3000, W.STAT_COLORS["HP"]),
        ]
        by = 648
        for lbl, vtxt, ratio, col in bars:
            W.draw_stat_bar(canvas, (78, by, 482, by + 44), lbl, vtxt, ratio, col)
            by += 54

        # ── Right Panel: Description, Special Move & Abilities ────────────────
        W.draw_glass_panel(canvas, (540, 176, w - 46, 938), radius=22, outline=(*W.GOLD, 135))
        rd = ImageDraw.Draw(canvas)
        ry = 208

        desc = str(blade.get("description") or "").strip()
        if desc:
            rd.text((574, ry), "LORE", font=W.font(18), fill=W.GOLD, anchor="lm")
            ry += 28
            df = W.font(17)
            for line in _wrap_lines(rd, desc, df, w - 640)[:3]:
                rd.text((574, ry), line, font=df, fill=W.SUBTEXT, anchor="lm")
                ry += 24
            ry += 16

        # Special move box
        sm = blade.get("special_move")
        if isinstance(sm, dict) and sm.get("name"):
            sm_name = str(sm.get("name"))
            sm_desc = str(sm.get("description") or "").strip()
            box_h = 118
            W.draw_glass_panel(canvas, (572, ry, w - 78, ry + box_h), radius=14, fill=W.PANEL_INNER, outline=(*W.GOLD, 155))
            sd = ImageDraw.Draw(canvas)
            sd.text((594, ry + 26), f"SPECIAL  •  {sm_name.upper()}", font=W.font(19), fill=W.GOLD, anchor="lm")
            sf = W.font(16)
            sy = ry + 56
            for line in _wrap_lines(sd, sm_desc, sf, w - 688)[:2]:
                sd.text((594, sy), line, font=sf, fill=W.WHITE, anchor="lm")
                sy += 24
            ry += box_h + 22

        # Abilities list
        rd = ImageDraw.Draw(canvas)
        abilities = _collect_abilities(blade)
        rd.text((574, ry), f"ABILITIES ({len(abilities)})", font=W.font(19), fill=W.FROST_CYAN, anchor="lm")
        ry += 28

        if not abilities:
            W.draw_glass_panel(canvas, (572, ry, w - 78, ry + 78), radius=14, fill=W.PANEL_INNER, outline=(*W.FROST_CYAN, 75))
            ImageDraw.Draw(canvas).text((594, ry + 39), "No passive abilities listed.", font=W.font(17), fill=W.DIM, anchor="lm")
        else:
            max_cards = min(len(abilities), 4)
            avail_h = max(90, 912 - ry)
            card_h = min(132, max(82, (avail_h - (max_cards - 1) * 14) // max_cards))
            for ab in abilities[:max_cards]:
                aname = str(ab.get("name") or "Ability")
                adesc = str(ab.get("description") or "").strip()
                W.draw_glass_panel(
                    canvas, (572, ry, w - 78, ry + card_h),
                    radius=14, fill=W.PANEL_INNER, outline=(*W.FROST_CYAN, 120),
                )
                ad = ImageDraw.Draw(canvas)
                af, atxt = W.fit_text(ad, aname, w - 690, 19, floor=14)
                ad.text((594, ry + 26), atxt, font=af, fill=W.FROST_SOFT, anchor="lm")
                adf = W.font(15)
                max_desc_lines = max(1, (card_h - 46) // 21)
                ay = ry + 52
                for line in _wrap_lines(ad, adesc, adf, w - 690)[:max_desc_lines]:
                    ad.text((594, ay), line, font=adf, fill=W.WHITE, anchor="lm")
                    ay += 21
                ry += card_h + 14

        # Parts note if equipped
        if isinstance(parts, dict) and parts:
            parts_str = "  •  ".join(f"{k.upper()}: {v}" for k, v in list(parts.items())[:3] if v)
            if parts_str:
                ImageDraw.Draw(canvas).text((w - 82, 968), parts_str, font=W.font(14), fill=W.GOLD, anchor="rm")

        ImageDraw.Draw(canvas).text(
            (w // 2, h - 40),
            "BEYCORD   •   WINTER STADIUM 2026   •   EXCLUSIVE ;INFO EDITION",
            font=W.font(15), fill=W.DIM, anchor="mm",
        )

        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf
    except Exception:
        log.exception("winter info card render failed")
        return None
