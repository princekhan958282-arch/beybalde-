"""
cogs/story/story_studio.py — Zero-code in-Discord Story Studio.

Allows Bot Admins and Storywriters to:
* Upload custom NPC photos and scene backgrounds (stored durably in DB).
* Pick any existing in-game Avatar or Beyblade as a speaker, battle opponent,
  or chapter reward.
* Build, reorder, preview (live Pillow render), and publish multi-scene stories
  with optional dialogue choices and real BattleSession checkpoints.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import logging
import socket
import urllib.parse
from typing import Optional

import aiohttp
import discord

from . import story_permissions as SP
from . import story_reader as SR
from . import story_store as SS

log = logging.getLogger("beyblade_bot.story.studio")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_BYTES = SS.MAX_UPLOAD_BYTES


async def _validate_public_image_url(url_str: str) -> str:
    """Validate URL syntax and reject localhost, private, or link-local hosts."""
    clean = SS.validate_image_url_syntax(url_str)
    parsed = urllib.parse.urlparse(clean)
    host = (parsed.hostname or "").strip().lower()
    try:
        ipaddress.ip_address(host)
        return clean
    except ValueError:
        pass

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError:
        return clean

    for _fam, _type, _proto, _canon, sockaddr in infos:
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if SS.is_disallowed_ip(resolved):
            raise SS.ImageIngestError("Private or local network image URLs are not allowed.")
    return clean


async def _verify_image_url(url_str: str) -> str:
    """Confirm an external URL serves a readable image without storing its bytes."""
    from PIL import Image
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        cur_url = str(url_str or "").strip()
        for _ in range(4):
            cur_url = await _validate_public_image_url(cur_url)
            async with session.get(cur_url, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise SS.ImageIngestError("Invalid redirect when checking image URL.")
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
                if resp.status != 200:
                    raise SS.ImageIngestError(f"Could not reach image URL (HTTP {resp.status}).")
                if resp.content_length and resp.content_length > MAX_BYTES:
                    raise SS.ImageIngestError("Image is too large (max 8 MB).")
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_BYTES:
                        raise SS.ImageIngestError("Image is too large (max 8 MB).")
                try:
                    with Image.open(io.BytesIO(bytes(buf))) as img:
                        img.verify()
                except Exception as exc:
                    raise SS.ImageIngestError(
                        "URL did not return a valid image (PNG, JPG, WEBP, or GIF)."
                    ) from exc
                return cur_url
    raise SS.ImageIngestError("Too many redirects while checking image URL.")


async def _read_attachment_bytes(att) -> bytes:
    if getattr(att, "size", 0) and att.size > MAX_BYTES:
        raise SS.ImageIngestError("Image is too large (max 8 MB).")
    ctype = str(getattr(att, "content_type", "") or "").lower()
    if ctype and not ctype.startswith("image/"):
        raise SS.ImageIngestError("Uploaded file must be an image (PNG/JPG/WEBP).")
    try:
        return await att.read()
    except Exception as exc:
        raise SS.ImageIngestError("Could not read uploaded attachment from Discord.") from exc


def _modal_field(label_text: str, component, *, description: Optional[str] = None):
    """Wrap modal components in `discord.ui.Label` when available (discord.py >= 2.6)."""
    label_cls = getattr(discord.ui, "Label", None)
    if label_cls is not None:
        return label_cls(
            text=label_text[:45],
            description=(description[:100] if description else None),
            component=component,
        )
    if isinstance(component, discord.ui.TextInput):
        component.label = label_text[:45]
    return component


def _build_image_inputs(upload_label: str, url_label: str, *, default_url: str = ""):
    """Build optional FileUpload + optional Image URL fields for a modal."""
    file_upload_cls = getattr(discord.ui, "FileUpload", None)
    label_cls = getattr(discord.ui, "Label", None)
    url_input = discord.ui.TextInput(
        placeholder="https://... (stores URL only — saves DB space)",
        default=default_url,
        required=False,
        max_length=500,
    )
    url_item = _modal_field(url_label, url_input)
    if file_upload_cls is not None and label_cls is not None:
        upload = file_upload_cls(required=False, min_values=0, max_values=1)
        upload_item = label_cls(
            text=upload_label[:45],
            description="Upload PNG/JPG/WEBP, or leave empty & paste URL below",
            component=upload,
        )
        return upload, upload_item, url_input, url_item
    return None, None, url_input, url_item


async def _save_modal_asset(kind: str, name: str, upload_field, url_field, *,
                            created_by: int, existing_asset: Optional[dict] = None) -> str:
    """Persist either an uploaded file (compressed WebP) or a lightweight URL asset."""
    vals = getattr(upload_field, "values", None) or []
    url_str = str(getattr(url_field, "value", "") or "").strip()
    existing_id = existing_asset["asset_id"] if existing_asset else None

    if vals:
        raw = await _read_attachment_bytes(vals[0])
        asset = SS.save_asset(kind, name, raw, created_by=created_by, asset_id=existing_id)
        return asset["asset_id"]

    if url_str:
        if existing_asset and existing_asset.get("image_url") == url_str:
            return existing_asset["asset_id"]
        verified_url = await _verify_image_url(url_str)
        asset = SS.save_url_asset(
            kind, name, verified_url, created_by=created_by, asset_id=existing_id
        )
        return asset["asset_id"]

    if existing_id:
        return existing_id
    raise SS.ImageIngestError("Please upload an image file OR paste an Image URL.")


# ══════════════════════════════════════════════════════════════════════════════
#  Modals
# ══════════════════════════════════════════════════════════════════════════════

class CharacterModal(discord.ui.Modal):
    def __init__(self, studio: "StoryStudioView", char: Optional[dict] = None,
                 require_photo: bool = True) -> None:
        title = "Add Story Character" if char is None else f"Edit: {char['name'][:30]}"
        super().__init__(title=title, timeout=300)
        self.studio = studio
        self.char = char
        self.require_photo = require_photo
        self.existing_asset = (
            SS.get_asset(char.get("asset_id") or "") if char and char.get("asset_id") else None
        )

        self.name_input = discord.ui.TextInput(
            placeholder="e.g. Valt Aoi, Mystery Blader",
            default=(char.get("name", "") if char else ""),
            max_length=80,
            required=True,
        )
        self.tagline_input = discord.ui.TextInput(
            placeholder="e.g. Rival from Xender Dojo",
            default=(char.get("tagline", "") if char else ""),
            max_length=160,
            required=False,
        )
        self.color_input = discord.ui.TextInput(
            placeholder="#3B82F6, red, gold, purple, cyan",
            default=(char.get("accent_color", "#3B82F6") if char else "#3B82F6"),
            max_length=20,
            required=False,
        )
        self.add_item(_modal_field("Character Name", self.name_input))
        self.add_item(_modal_field("Short Note / Role (optional)", self.tagline_input))
        self.add_item(_modal_field("Accent Color (hex or name)", self.color_input))

        self.photo_upload = None
        self.photo_url = None
        if require_photo:
            default_url = (
                str(self.existing_asset.get("image_url") or "")
                if self.existing_asset else ""
            )
            self.photo_upload, upload_item, self.photo_url, url_item = _build_image_inputs(
                "Character Photo (Upload)",
                "OR Image URL (saves DB space)",
                default_url=default_url,
            )
            if upload_item is not None:
                self.add_item(upload_item)
            self.add_item(url_item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not SP.is_storywriter(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)

        asset_id = self.char.get("asset_id") if self.char else None
        if self.require_photo:
            try:
                asset_id = await _save_modal_asset(
                    "avatar", self.name_input.value, self.photo_upload, self.photo_url,
                    created_by=interaction.user.id, existing_asset=self.existing_asset,
                )
            except SS.ImageIngestError as exc:
                return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            except Exception:
                log.exception("[story.studio] character image save failed")
                return await interaction.followup.send(
                    "❌ Failed to process that character image.", ephemeral=True
                )

        saved = SS.save_character(
            name=self.name_input.value,
            tagline=self.tagline_input.value,
            accent_color=self.color_input.value,
            asset_id=asset_id,
            created_by=interaction.user.id,
            char_id=(self.char["char_id"] if self.char else None),
        )
        self.studio.selected_char_id = saved["char_id"]
        await self.studio.refresh_host_message()
        await interaction.followup.send(
            f"✅ Saved character **{saved['name']}**.", ephemeral=True
        )


class BackgroundModal(discord.ui.Modal, title="Add Scene Background"):
    def __init__(self, studio: "StoryStudioView") -> None:
        super().__init__(timeout=300)
        self.studio = studio
        self.name_input = discord.ui.TextInput(
            placeholder="e.g. School Rooftop, Dark Stadium",
            max_length=80,
            required=True,
        )
        self.add_item(_modal_field("Background Name", self.name_input))
        self.bg_upload, upload_item, self.bg_url, url_item = _build_image_inputs(
            "Upload Background Image",
            "OR Background Image URL (saves space)",
        )
        if upload_item is not None:
            self.add_item(upload_item)
        self.add_item(url_item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not SP.is_storywriter(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            asset_id = await _save_modal_asset(
                "bg", self.name_input.value, self.bg_upload, self.bg_url,
                created_by=interaction.user.id,
            )
            asset = SS.get_asset(asset_id) or {"asset_id": asset_id, "name": self.name_input.value}
        except SS.ImageIngestError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        except Exception:
            log.exception("[story.studio] background image save failed")
            return await interaction.followup.send(
                "❌ Failed to process that background image.", ephemeral=True
            )

        self.studio.selected_bg_id = asset["asset_id"]
        await self.studio.refresh_host_message()
        kind_note = " (linked by URL)" if asset.get("image_url") else ""
        await interaction.followup.send(
            f"✅ Saved background **{asset['name']}**{kind_note}.", ephemeral=True
        )


class ChapterModal(discord.ui.Modal):
    def __init__(self, studio: "StoryStudioView", user,
                 chapter: Optional[dict] = None) -> None:
        super().__init__(
            title=("New Story Chapter" if chapter is None else "Edit Story Chapter"),
            timeout=300,
        )
        self.studio = studio
        self.chapter = chapter
        self.allow_rewards = SP.can_edit_rewards(user)

        self.title_input = discord.ui.TextInput(
            label="Chapter Title",
            placeholder="e.g. Chapter 1: Rooftop Challenge",
            default=(chapter.get("title", "") if chapter else ""),
            max_length=100,
            required=True,
        )
        self.desc_input = discord.ui.TextInput(
            label="Short Description",
            style=discord.TextStyle.paragraph,
            placeholder="What happens in this chapter?",
            default=(chapter.get("description", "") if chapter else ""),
            max_length=500,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)

        if self.allow_rewards:
            self.coins_input = discord.ui.TextInput(
                label="Completion Coins Reward (0 for none)",
                default=str(chapter.get("reward_coins", 0) if chapter else 0),
                max_length=10,
                required=False,
            )
            self.xp_input = discord.ui.TextInput(
                label="Completion Trainer XP Reward (0 for none)",
                default=str(chapter.get("reward_xp", 0) if chapter else 0),
                max_length=10,
                required=False,
            )
            self.add_item(self.coins_input)
            self.add_item(self.xp_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not SP.is_storywriter(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        fresh = (SS.get_chapter(self.chapter["chapter_id"]) or self.chapter) if self.chapter else None
        coins = int(fresh.get("reward_coins", 0)) if fresh else 0
        xp = int(fresh.get("reward_xp", 0)) if fresh else 0
        if self.allow_rewards:
            try:
                coins = max(0, int((self.coins_input.value or "0").strip()))
            except ValueError:
                coins = 0
            try:
                xp = max(0, int((self.xp_input.value or "0").strip()))
            except ValueError:
                xp = 0

        try:
            saved = SS.save_chapter(
                title=self.title_input.value,
                description=self.desc_input.value,
                chapter_id=(fresh["chapter_id"] if fresh else None),
                published=(fresh.get("published", False) if fresh else False),
                unlock_chapter_id=(fresh.get("unlock_chapter_id") if fresh else None),
                reward_coins=coins,
                reward_xp=xp,
                reward_blade=(fresh.get("reward_blade") if fresh else None),
                reward_avatar_id=(fresh.get("reward_avatar_id") if fresh else None),
                created_by=interaction.user.id,
                edited_by=interaction.user,
            )
        except PermissionError as exc:
            return await interaction.followup.send(f"🔒 {exc}", ephemeral=True)
        self.studio.selected_chapter_id = saved["chapter_id"]
        await self.studio.refresh_host_message()
        await interaction.followup.send(
            f"✅ Saved chapter **{saved['title']}**.", ephemeral=True
        )


class SceneTextModal(discord.ui.Modal):
    def __init__(self, studio: "StoryStudioView", chapter_id: str,
                 scene: Optional[dict] = None) -> None:
        super().__init__(
            title=("Add Scene Dialogue" if scene is None else "Edit Scene Dialogue"),
            timeout=300,
        )
        self.studio = studio
        self.chapter_id = chapter_id
        self.scene = scene

        choices_str = ""
        if scene and scene.get("choices_json"):
            choices_str = " | ".join(
                str(c.get("label", "")) for c in scene["choices_json"] if c.get("label")
            )

        self.dialogue_input = discord.ui.TextInput(
            label="Dialogue / Narration Text",
            style=discord.TextStyle.paragraph,
            placeholder="Write what the character says here...",
            default=(scene.get("dialogue", "") if scene else ""),
            max_length=1000,
            required=True,
        )
        self.override_input = discord.ui.TextInput(
            label="Custom Speaker Name Override (optional)",
            placeholder="Leave blank to use slot character's name",
            default=(scene.get("speaker_override") or "" if scene else ""),
            max_length=80,
            required=False,
        )
        self.choices_input = discord.ui.TextInput(
            label="Optional Choice Buttons (separate with | )",
            placeholder="e.g. Accept Challenge | Ask Question",
            default=choices_str,
            max_length=160,
            required=False,
        )
        self.add_item(self.dialogue_input)
        self.add_item(self.override_input)
        self.add_item(self.choices_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not SP.is_storywriter(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        raw_choices = [
            c.strip()[:60]
            for c in str(self.choices_input.value or "").split("|")
            if c.strip()
        ][:3]
        choices = [{"label": lbl, "target_order": None} for lbl in raw_choices]

        if self.scene is None:
            # Sensible default for a new scene: if there is an existing scene in the
            # chapter, carry over its left/right cast so writing dialogue is instant!
            prev_scenes = SS.list_scenes(self.chapter_id)
            if prev_scenes:
                last = prev_scenes[-1]
                ltype, lref = last.get("left_type", "player"), last.get("left_ref")
                rtype, rref = last.get("right_type", "none"), last.get("right_ref")
                side = last.get("active_side", "left")
                bg_id = last.get("bg_asset_id")
            else:
                ltype, lref = "player", None
                chars = SS.list_characters()
                rtype, rref = ("npc", chars[0]["char_id"]) if chars else ("none", None)
                side = "right" if rtype != "none" else "left"
                bg_id = None
            saved = SS.save_scene(
                self.chapter_id,
                left_type=ltype,
                left_ref=lref,
                right_type=rtype,
                right_ref=rref,
                active_side=side,
                speaker_override=self.override_input.value,
                dialogue=self.dialogue_input.value,
                bg_asset_id=bg_id,
                choices_json=choices,
            )
        else:
            saved = SS.save_scene(
                self.chapter_id,
                scene_id=self.scene["scene_id"],
                scene_order=self.scene["scene_order"],
                left_type=self.scene.get("left_type", "none"),
                left_ref=self.scene.get("left_ref"),
                right_type=self.scene.get("right_type", "none"),
                right_ref=self.scene.get("right_ref"),
                active_side=self.scene.get("active_side", "left"),
                speaker_override=self.override_input.value,
                dialogue=self.dialogue_input.value,
                bg_asset_id=self.scene.get("bg_asset_id"),
                battle_json=self.scene.get("battle_json"),
                choices_json=choices,
            )

        self.studio.selected_scene_id = saved["scene_id"]
        await self.studio.refresh_host_message()
        await interaction.followup.send("✅ Scene saved.", ephemeral=True)


class CatalogSearchModal(discord.ui.Modal, title="Search In-Game Catalog"):
    def __init__(self, picker_view, kind: str) -> None:
        super().__init__(timeout=180)
        self.picker_view = picker_view
        self.kind = kind
        self.query_input = discord.ui.TextInput(
            label=f"Search {kind} by name",
            placeholder="e.g. Valkyrie, Valt, Spriggan, Shu (blank = all)",
            max_length=60,
            required=False,
        )
        self.add_item(self.query_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.picker_view.apply_search(interaction, self.kind, self.query_input.value)


class BattleTuneModal(discord.ui.Modal, title="Tune Battle Checkpoint"):
    def __init__(self, setup_view: "BattleSetupView") -> None:
        super().__init__(timeout=180)
        self.setup_view = setup_view
        cfg = setup_view.cfg
        self.opp_input = discord.ui.TextInput(
            label="Opponent Display Name (optional)",
            default=str(cfg.get("opponent_name") or ""),
            placeholder="Leave blank to use Blade name",
            max_length=80,
            required=False,
        )
        self.level_input = discord.ui.TextInput(
            label="Opponent Blade Level (1-250)",
            default=str(cfg.get("level") or 100),
            max_length=5,
            required=True,
        )
        self.diff_input = discord.ui.TextInput(
            label="AI Difficulty (rookie/amateur/pro/elite/nightmare)",
            default=str(cfg.get("difficulty") or "elite"),
            max_length=20,
            required=True,
        )
        self.vp_input = discord.ui.TextInput(
            label="Victory Points Target (1-5)",
            default=str(cfg.get("victory_target") or 3),
            max_length=2,
            required=True,
        )
        self.add_item(self.opp_input)
        self.add_item(self.level_input)
        self.add_item(self.diff_input)
        self.add_item(self.vp_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from cogs.battle.boss import boss_ai as ai
        try:
            lvl = max(1, min(250, int((self.level_input.value or "100").strip())))
        except ValueError:
            lvl = 100
        try:
            vp = max(1, min(5, int((self.vp_input.value or "3").strip())))
        except ValueError:
            vp = 3
        diff = str(self.diff_input.value or "elite").strip().lower()
        if diff not in ai.DIFFICULTY:
            diff = "elite"

        self.setup_view.cfg["opponent_name"] = str(self.opp_input.value or "").strip() or None
        self.setup_view.cfg["level"] = lvl
        self.setup_view.cfg["difficulty"] = diff
        self.setup_view.cfg["victory_target"] = vp
        await self.setup_view.save_and_refresh(interaction)


# ══════════════════════════════════════════════════════════════════════════════
#  Ephemeral Sub-Pickers (Slots, Backgrounds, Battles, Rewards)
# ══════════════════════════════════════════════════════════════════════════════

class _StudioSubView(discord.ui.View):
    """Shared authorization check for Story Studio sub-picker views."""

    requires_reward_perm: bool = False

    def __init__(self, studio: "StoryStudioView", *, timeout: float = 180) -> None:
        super().__init__(timeout=timeout)
        self.studio = studio

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.studio.user.id:
            await interaction.response.send_message(
                "Open your own Studio with `;storystudio`.", ephemeral=True
            )
            return False
        if not SP.is_storywriter(interaction.user):
            await interaction.response.send_message(
                "🔒 Only Admins and Storywriters can use the Story Studio.",
                ephemeral=True,
            )
            return False
        if self.requires_reward_perm and not SP.can_edit_rewards(interaction.user):
            await interaction.response.send_message(
                "🔒 Chapter completion rewards are currently restricted to Bot Admins.",
                ephemeral=True,
            )
            return False
        return True


class SlotPickerView(_StudioSubView):
    """Assign Left or Right slot to None, Player, NPC photo, any Avatar, or any Bey."""

    def __init__(self, studio: "StoryStudioView", scene: dict, side: str) -> None:
        super().__init__(studio, timeout=180)
        self.scene = scene
        self.side = side  # "left" | "right"
        self.mode: Optional[str] = None
        self.query = ""
        self._build()

    def _build(self) -> None:
        self.clear_items()
        none_btn = discord.ui.Button(label="None", emoji="🚫", style=discord.ButtonStyle.secondary, row=0)
        none_btn.callback = self._pick_none
        player_btn = discord.ui.Button(label="Player (You)", emoji="👤", style=discord.ButtonStyle.primary, row=0)
        player_btn.callback = self._pick_player
        npc_btn = discord.ui.Button(label="Uploaded NPC", emoji="🎭", style=discord.ButtonStyle.secondary, row=0)
        npc_btn.callback = self._show_npcs
        av_btn = discord.ui.Button(label="In-Game Avatar", emoji="🃏", style=discord.ButtonStyle.secondary, row=0)
        av_btn.callback = self._search_avatars
        bey_btn = discord.ui.Button(label="In-Game Beyblade", emoji="🌀", style=discord.ButtonStyle.secondary, row=0)
        bey_btn.callback = self._search_beys

        for b in (none_btn, player_btn, npc_btn, av_btn, bey_btn):
            self.add_item(b)

        if self.mode == "npc":
            chars = SS.list_characters()[:25]
            if chars:
                opts = [
                    discord.SelectOption(label=c["name"][:100], value=c["char_id"],
                                         description=(c.get("tagline") or "Uploaded NPC")[:100])
                    for c in chars
                ]
                sel = discord.ui.Select(placeholder="Pick an uploaded NPC…", options=opts, row=1)
                sel.callback = self._on_select_value("npc")
                self.add_item(sel)
        elif self.mode == "avatar":
            cards = SS.search_avatars(self.query, limit=25)
            if cards:
                opts = [
                    discord.SelectOption(
                        label=str(c.get("name") or c["id"])[:100],
                        value=str(c["id"]),
                        description=f"{c.get('rarity', '?')} · {c.get('type', '?')}"[:100],
                    )
                    for c in cards
                ]
                sel = discord.ui.Select(placeholder="Pick an Avatar…", options=opts, row=1)
                sel.callback = self._on_select_value("avatar")
                self.add_item(sel)
        elif self.mode == "bey":
            beys = SS.search_beys(self.query, limit=25)
            if beys:
                opts = [
                    discord.SelectOption(
                        label=b["name"][:100],
                        value=b["name"],
                        description=f"{b['rarity'] or '?'} · {b['type'] or '?'}"[:100],
                    )
                    for b in beys
                ]
                sel = discord.ui.Select(placeholder="Pick a Beyblade…", options=opts, row=1)
                sel.callback = self._on_select_value("bey")
                self.add_item(sel)

    async def _assign(self, interaction: discord.Interaction, stype: str, ref: Optional[str]) -> None:
        sc = SS.get_scene(self.scene["scene_id"]) or self.scene
        kwargs = {
            "scene_id": sc["scene_id"],
            "scene_order": sc["scene_order"],
            "left_type": sc.get("left_type", "none"),
            "left_ref": sc.get("left_ref"),
            "right_type": sc.get("right_type", "none"),
            "right_ref": sc.get("right_ref"),
            "active_side": sc.get("active_side", "left"),
            "speaker_override": sc.get("speaker_override"),
            "dialogue": sc.get("dialogue", ""),
            "bg_asset_id": sc.get("bg_asset_id"),
            "battle_json": sc.get("battle_json"),
            "choices_json": sc.get("choices_json"),
        }
        kwargs[f"{self.side}_type"] = stype
        kwargs[f"{self.side}_ref"] = ref
        SS.save_scene(sc["chapter_id"], **kwargs)
        await self.studio.refresh_host_message()
        label = SS.speaker_label(stype, ref, player_name=interaction.user.display_name)
        await interaction.response.edit_message(
            content=f"✅ Set **{self.side.title()}** slot to **{label}**.",
            view=None,
        )

    async def _pick_none(self, interaction: discord.Interaction) -> None:
        await self._assign(interaction, "none", None)

    async def _pick_player(self, interaction: discord.Interaction) -> None:
        await self._assign(interaction, "player", None)

    async def _show_npcs(self, interaction: discord.Interaction) -> None:
        chars = SS.list_characters()
        if not chars:
            return await interaction.response.send_message(
                "No custom NPCs uploaded yet — add one in **Cast & Photos** first.",
                ephemeral=True,
            )
        self.mode = "npc"
        self._build()
        await interaction.response.edit_message(
            content=f"Pick an uploaded NPC for the **{self.side.title()}** slot:",
            view=self,
        )

    async def _search_avatars(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "avatar"))

    async def _search_beys(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "bey"))

    async def apply_search(self, interaction: discord.Interaction, kind: str, query: str) -> None:
        self.mode = kind
        self.query = query or ""
        self._build()
        found = (len(SS.search_avatars(self.query, 25)) if kind == "avatar"
                 else len(SS.search_beys(self.query, 25)))
        msg = (f"Matching **{kind}** results ({found} shown) for `{self.query or 'all'}`:"
               if found else f"No {kind} matched `{self.query}`. Search again:")
        await interaction.edit_original_response(content=msg, view=self)

    def _on_select_value(self, stype: str):
        async def _cb(interaction: discord.Interaction) -> None:
            val = interaction.data["values"][0]
            await self._assign(interaction, stype, val)
        return _cb


class BgPickerView(_StudioSubView):
    def __init__(self, studio: "StoryStudioView", scene: dict) -> None:
        super().__init__(studio, timeout=180)
        self.scene = scene
        opts = [discord.SelectOption(label="Default Arena Gradient", value="__none__")]
        for bg in SS.list_assets("bg")[:24]:
            opts.append(discord.SelectOption(label=bg["name"][:100], value=bg["asset_id"]))
        sel = discord.ui.Select(placeholder="Choose scene background…", options=opts, row=0)
        sel.callback = self._on_pick
        self.add_item(sel)

    async def _on_pick(self, interaction: discord.Interaction) -> None:
        val = interaction.data["values"][0]
        bg_id = None if val == "__none__" else val
        sc = SS.get_scene(self.scene["scene_id"]) or self.scene
        SS.save_scene(
            sc["chapter_id"],
            scene_id=sc["scene_id"],
            scene_order=sc["scene_order"],
            left_type=sc.get("left_type", "none"),
            left_ref=sc.get("left_ref"),
            right_type=sc.get("right_type", "none"),
            right_ref=sc.get("right_ref"),
            active_side=sc.get("active_side", "left"),
            speaker_override=sc.get("speaker_override"),
            dialogue=sc.get("dialogue", ""),
            bg_asset_id=bg_id,
            battle_json=sc.get("battle_json"),
            choices_json=sc.get("choices_json"),
        )
        await self.studio.refresh_host_message()
        await interaction.response.edit_message(content="✅ Background updated.", view=None)


class BattleSetupView(_StudioSubView):
    """Configure a scene's Battle Checkpoint using any Blade & any Avatar."""

    def __init__(self, studio: "StoryStudioView", scene: dict) -> None:
        super().__init__(studio, timeout=240)
        self.scene = scene
        existing = scene.get("battle_json")
        self.cfg: dict = dict(existing) if isinstance(existing, dict) else {
            "blade": None,
            "avatar_id": None,
            "opponent_name": None,
            "level": 100,
            "difficulty": "elite",
            "victory_target": 3,
        }
        self.mode: Optional[str] = None
        self.query = ""
        self._build()

    def summary(self) -> str:
        blade = self.cfg.get("blade") or "*None (no battle)*"
        av_id = self.cfg.get("avatar_id")
        av_label = SS.speaker_label("avatar", av_id) if av_id else "None"
        return (
            f"⚔️ **Battle Checkpoint Setup**\n"
            f"• Blade: **{blade}**\n"
            f"• Opponent Avatar: **{av_label}**\n"
            f"• Name: **{self.cfg.get('opponent_name') or blade}**\n"
            f"• Level: **{self.cfg.get('level', 100)}** · "
            f"AI: **{self.cfg.get('difficulty', 'elite')}** · "
            f"First to **{self.cfg.get('victory_target', 3)}** VP"
        )

    def _build(self) -> None:
        self.clear_items()
        b_btn = discord.ui.Button(label="Pick Beyblade", emoji="🌀", style=discord.ButtonStyle.primary, row=0)
        b_btn.callback = self._search_bey
        a_btn = discord.ui.Button(label="Pick Avatar", emoji="🃏", style=discord.ButtonStyle.secondary, row=0)
        a_btn.callback = self._search_avatar
        t_btn = discord.ui.Button(label="Level / AI / Name", emoji="⚙️", style=discord.ButtonStyle.secondary, row=0)
        t_btn.callback = self._open_tune
        clr_btn = discord.ui.Button(label="Clear Battle", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
        clr_btn.callback = self._clear_battle
        for btn in (b_btn, a_btn, t_btn, clr_btn):
            self.add_item(btn)

        if self.mode == "bey":
            beys = SS.search_beys(self.query, limit=25)
            if beys:
                opts = [
                    discord.SelectOption(
                        label=b["name"][:100], value=b["name"],
                        description=f"{b['rarity'] or '?'} · {b['type'] or '?'}"[:100],
                    )
                    for b in beys
                ]
                sel = discord.ui.Select(placeholder="Select opponent Beyblade…", options=opts, row=1)
                sel.callback = self._on_pick_bey
                self.add_item(sel)
        elif self.mode == "avatar":
            cards = SS.search_avatars(self.query, limit=24)
            opts = [discord.SelectOption(label="No Avatar Skills", value="__none__")]
            for c in cards:
                opts.append(discord.SelectOption(
                    label=str(c.get("name") or c["id"])[:100],
                    value=str(c["id"]),
                    description=f"{c.get('rarity', '?')} · {c.get('type', '?')}"[:100],
                ))
            sel = discord.ui.Select(placeholder="Select opponent Avatar…", options=opts[:25], row=1)
            sel.callback = self._on_pick_avatar
            self.add_item(sel)

    async def save_and_refresh(self, interaction: discord.Interaction, *,
                               clear: bool = False) -> None:
        sc = SS.get_scene(self.scene["scene_id"]) or self.scene
        battle_payload = None if (clear or not self.cfg.get("blade")) else dict(self.cfg)
        SS.save_scene(
            sc["chapter_id"],
            scene_id=sc["scene_id"],
            scene_order=sc["scene_order"],
            left_type=sc.get("left_type", "none"),
            left_ref=sc.get("left_ref"),
            right_type=sc.get("right_type", "none"),
            right_ref=sc.get("right_ref"),
            active_side=sc.get("active_side", "left"),
            speaker_override=sc.get("speaker_override"),
            dialogue=sc.get("dialogue", ""),
            bg_asset_id=sc.get("bg_asset_id"),
            battle_json=battle_payload,
            choices_json=sc.get("choices_json"),
        )
        await self.studio.refresh_host_message()
        self._build()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=self.summary(), view=self)
        else:
            await interaction.response.edit_message(content=self.summary(), view=self)

    async def _search_bey(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "bey"))

    async def _search_avatar(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "avatar"))

    async def _open_tune(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BattleTuneModal(self))

    async def _clear_battle(self, interaction: discord.Interaction) -> None:
        self.cfg["blade"] = None
        self.cfg["avatar_id"] = None
        await self.save_and_refresh(interaction, clear=True)

    async def apply_search(self, interaction: discord.Interaction, kind: str, query: str) -> None:
        self.mode = kind
        self.query = query or ""
        self._build()
        await interaction.edit_original_response(content=self.summary(), view=self)

    async def _on_pick_bey(self, interaction: discord.Interaction) -> None:
        self.cfg["blade"] = interaction.data["values"][0]
        self.mode = None
        await self.save_and_refresh(interaction)

    async def _on_pick_avatar(self, interaction: discord.Interaction) -> None:
        val = interaction.data["values"][0]
        self.cfg["avatar_id"] = None if val == "__none__" else val
        self.mode = None
        await self.save_and_refresh(interaction)


class ChapterRewardPickerView(_StudioSubView):
    """Pick an optional Blade or Avatar completion reward for a chapter."""

    requires_reward_perm = True

    def __init__(self, studio: "StoryStudioView", chapter: dict) -> None:
        super().__init__(studio, timeout=180)
        self.chapter = chapter
        self.mode: Optional[str] = None
        self.query = ""
        self._last_result_count: Optional[int] = None
        self._build()

    def summary(self) -> str:
        ch = SS.get_chapter(self.chapter["chapter_id"]) or self.chapter
        blade_name = ch.get("reward_blade")
        blade = blade_name or "None"
        if (
            blade_name
            and SS.is_restricted_reward_blade(blade_name)
            and not SS.is_restricted_reward_blade_approved(
                ch["chapter_id"], blade_name, created_by=ch.get("created_by")
            )
        ):
            blade = f"{blade_name} *(blocked — Admin must re-pick)*"
        av = (SS.speaker_label("avatar", ch["reward_avatar_id"])
              if ch.get("reward_avatar_id") else "None")
        note = ""
        if not SP.is_admin(self.studio.user):
            tiers = "Exclusive" if SP.is_developer(self.studio.user) else "Exclusive and Ultimate"
            note = f"\n*Note: {tiers} Beyblades are Bot Admin-only rewards.*"
        return (
            f"🎁 **Chapter Completion Item Rewards — {ch['title']}**\n"
            f"• Reward Beyblade: **{blade}**\n"
            f"• Reward Avatar: **{av}**"
            f"{note}"
        )

    def _build(self) -> None:
        self.clear_items()
        self._last_result_count = None
        b_btn = discord.ui.Button(label="Set Reward Beyblade", emoji="🌀", style=discord.ButtonStyle.primary, row=0)
        b_btn.callback = self._search_bey
        a_btn = discord.ui.Button(label="Set Reward Avatar", emoji="🃏", style=discord.ButtonStyle.secondary, row=0)
        a_btn.callback = self._search_avatar
        clr_btn = discord.ui.Button(label="Clear Item Rewards", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
        clr_btn.callback = self._clear
        for btn in (b_btn, a_btn, clr_btn):
            self.add_item(btn)

        if self.mode == "bey":
            beys = SS.search_beys(
                self.query,
                limit=24,
                exclude_rarities=SP.excluded_reward_rarities(self.studio.user),
                exclude_owner_bound=not SP.is_admin(self.studio.user),
            )
            self._last_result_count = len(beys)
            opts = [discord.SelectOption(label="None", value="__none__")] + [
                discord.SelectOption(
                    label=b["name"][:100],
                    value=b["name"],
                    description=f"{b['rarity'] or '?'} · {b['type'] or '?'}"[:100],
                )
                for b in beys
            ]
            sel = discord.ui.Select(placeholder="Select reward Beyblade…", options=opts[:25], row=1)
            sel.callback = self._on_pick("bey")
            self.add_item(sel)
        elif self.mode == "avatar":
            cards = SS.search_avatars(self.query, limit=24)
            self._last_result_count = len(cards)
            opts = [discord.SelectOption(label="None", value="__none__")] + [
                discord.SelectOption(label=str(c.get("name") or c["id"])[:100], value=str(c["id"]))
                for c in cards
            ]
            sel = discord.ui.Select(placeholder="Select reward Avatar…", options=opts[:25], row=1)
            sel.callback = self._on_pick("avatar")
            self.add_item(sel)

    async def _search_bey(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "bey"))

    async def _search_avatar(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CatalogSearchModal(self, "avatar"))

    async def apply_search(self, interaction: discord.Interaction, kind: str, query: str) -> None:
        self.mode = kind
        self.query = query or ""
        self._build()
        extra = ""
        if kind == "bey" and self._last_result_count == 0 and not SP.is_admin(self.studio.user):
            tiers = "Exclusive" if SP.is_developer(self.studio.user) else "Exclusive and Ultimate"
            extra = (
                f"\n⚠️ No eligible Beyblades matched `{self.query}` "
                f"({tiers} Beyblades are Bot Admin-only)."
            )
        await interaction.edit_original_response(content=self.summary() + extra, view=self)

    def _on_pick(self, kind: str):
        async def _cb(interaction: discord.Interaction) -> None:
            val = interaction.data["values"][0]
            chosen = None if val == "__none__" else val
            if kind == "bey" and chosen and not SP.can_set_reward_blade(interaction.user, chosen):
                tiers = "Exclusive" if SP.is_developer(interaction.user) else "Exclusive or Ultimate"
                return await interaction.response.send_message(
                    f"🔒 Only Bot Admins can set {tiers} Beyblades as chapter rewards.",
                    ephemeral=True,
                )
            ch = SS.get_chapter(self.chapter["chapter_id"]) or self.chapter
            SS.save_chapter(
                ch["title"], ch.get("description", ""),
                chapter_id=ch["chapter_id"],
                sort_order=ch.get("sort_order"),
                cover_asset_id=ch.get("cover_asset_id"),
                published=ch.get("published", False),
                unlock_chapter_id=ch.get("unlock_chapter_id"),
                reward_coins=ch.get("reward_coins", 0),
                reward_xp=ch.get("reward_xp", 0),
                reward_blade=(chosen if kind == "bey" else ch.get("reward_blade")),
                reward_avatar_id=(chosen if kind == "avatar" else ch.get("reward_avatar_id")),
                edited_by=interaction.user,
                allow_restricted_blade=(
                    SP.can_set_reward_blade(interaction.user, chosen)
                    if kind == "bey" and chosen else None
                ),
            )
            self.mode = None
            self._build()
            await self.studio.refresh_host_message()
            await interaction.response.edit_message(content=self.summary(), view=self)
        return _cb

    async def _clear(self, interaction: discord.Interaction) -> None:
        ch = SS.get_chapter(self.chapter["chapter_id"]) or self.chapter
        SS.save_chapter(
            ch["title"], ch.get("description", ""),
            chapter_id=ch["chapter_id"],
            sort_order=ch.get("sort_order"),
            cover_asset_id=ch.get("cover_asset_id"),
            published=ch.get("published", False),
            unlock_chapter_id=ch.get("unlock_chapter_id"),
            reward_coins=ch.get("reward_coins", 0),
            reward_xp=ch.get("reward_xp", 0),
            reward_blade=None,
            reward_avatar_id=None,
            edited_by=interaction.user,
        )
        self.mode = None
        self._build()
        await self.studio.refresh_host_message()
        await interaction.response.edit_message(content=self.summary(), view=self)


# ══════════════════════════════════════════════════════════════════════════════
#  Main Studio View
# ══════════════════════════════════════════════════════════════════════════════

class StoryStudioView(discord.ui.View):
    """Main in-Discord Story Studio panel."""

    def __init__(self, cog, user: discord.Member, *, tab: str = "chapters") -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.user = user
        self.tab = tab  # "chapters" | "scenes" | "cast" | "bgs" | "role"
        self.selected_char_id: Optional[str] = None
        self.selected_bg_id: Optional[str] = None
        self.selected_chapter_id: Optional[str] = None
        self.selected_scene_id: Optional[str] = None
        self.message: Optional[discord.Message] = None
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                "Open your own Studio with `;storystudio`.", ephemeral=True
            )
            return False
        if not SP.is_storywriter(interaction.user):
            await interaction.response.send_message(
                "🔒 Only Admins and Storywriters can use the Story Studio.",
                ephemeral=True,
            )
            return False
        return True

    async def refresh_host_message(self) -> None:
        self._build()
        if self.message is not None:
            try:
                await self.message.edit(embed=self.embed(), view=self, attachments=[])
            except Exception:
                pass

    def _selected_chapter(self) -> Optional[dict]:
        if not self.selected_chapter_id:
            return None
        return SS.get_chapter(self.selected_chapter_id)

    def _selected_scene(self) -> Optional[dict]:
        if not self.selected_scene_id:
            return None
        return SS.get_scene(self.selected_scene_id)

    def _add_tab_bar(self) -> None:
        tabs = [
            ("chapters", "Chapters", "📖"),
            ("cast", "Cast & Photos", "🎭"),
            ("bgs", "Backgrounds", "🖼️"),
            ("role", "Storywriter Role", "⚙️"),
        ]
        for key, label, emoji in tabs:
            active = self.tab == key
            btn = discord.ui.Button(
                label=label, emoji=emoji, row=0,
                style=(discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary),
                disabled=active,
            )
            btn.callback = self._make_tab_cb(key)
            self.add_item(btn)

    def _make_tab_cb(self, key: str):
        async def _cb(interaction: discord.Interaction) -> None:
            self.tab = key
            self._build()
            await interaction.response.edit_message(embed=self.embed(), view=self)
        return _cb

    def _build(self) -> None:
        self.clear_items()
        if self.tab == "scenes":
            self._build_scenes_tab()
            return

        self._add_tab_bar()
        if self.tab == "cast":
            self._build_cast_tab()
        elif self.tab == "bgs":
            self._build_bgs_tab()
        elif self.tab == "role":
            self._build_role_tab()
        else:
            self._build_chapters_tab()

    # ── Cast Tab ──────────────────────────────────────────────────────────────
    def _build_cast_tab(self) -> None:
        chars = SS.list_characters()
        if chars:
            if not any(c["char_id"] == self.selected_char_id for c in chars):
                self.selected_char_id = chars[0]["char_id"]
            opts = [
                discord.SelectOption(
                    label=c["name"][:100],
                    value=c["char_id"],
                    description=(c.get("tagline") or c["accent_color"])[:100],
                    default=(c["char_id"] == self.selected_char_id),
                )
                for c in chars[:25]
            ]
            sel = discord.ui.Select(placeholder="Select character…", options=opts, row=1)
            sel.callback = self._on_select_char
            self.add_item(sel)
        else:
            self.selected_char_id = None

        add_btn = discord.ui.Button(label="Add Character", emoji="➕", style=discord.ButtonStyle.success, row=2)
        add_btn.callback = self._on_add_char
        self.add_item(add_btn)

        if self.selected_char_id:
            ed_btn = discord.ui.Button(label="Edit / Photo", emoji="✏️", style=discord.ButtonStyle.primary, row=2)
            ed_btn.callback = self._on_edit_char
            pv_btn = discord.ui.Button(label="Preview Photo", emoji="👁️", style=discord.ButtonStyle.secondary, row=2)
            pv_btn.callback = self._on_preview_char
            dl_btn = discord.ui.Button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=2)
            dl_btn.callback = self._on_delete_char
            for b in (ed_btn, pv_btn, dl_btn):
                self.add_item(b)

    # ── Backgrounds Tab ───────────────────────────────────────────────────────
    def _build_bgs_tab(self) -> None:
        bgs = SS.list_assets("bg")
        if bgs:
            if not any(b["asset_id"] == self.selected_bg_id for b in bgs):
                self.selected_bg_id = bgs[0]["asset_id"]
            opts = [
                discord.SelectOption(
                    label=b["name"][:100],
                    value=b["asset_id"],
                    default=(b["asset_id"] == self.selected_bg_id),
                )
                for b in bgs[:25]
            ]
            sel = discord.ui.Select(placeholder="Select background…", options=opts, row=1)
            sel.callback = self._on_select_bg
            self.add_item(sel)
        else:
            self.selected_bg_id = None

        add_btn = discord.ui.Button(label="Upload Background", emoji="➕", style=discord.ButtonStyle.success, row=2)
        add_btn.callback = self._on_add_bg
        self.add_item(add_btn)

        if self.selected_bg_id:
            pv_btn = discord.ui.Button(label="Preview", emoji="👁️", style=discord.ButtonStyle.secondary, row=2)
            pv_btn.callback = self._on_preview_bg
            dl_btn = discord.ui.Button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=2)
            dl_btn.callback = self._on_delete_bg
            self.add_item(pv_btn)
            self.add_item(dl_btn)

    # ── Chapters Tab ──────────────────────────────────────────────────────────
    def _build_chapters_tab(self) -> None:
        chapters = SS.list_chapters(published_only=False)
        if chapters:
            if not any(c["chapter_id"] == self.selected_chapter_id for c in chapters):
                self.selected_chapter_id = chapters[0]["chapter_id"]
            opts = []
            for ch in chapters[:25]:
                sc_count = len(SS.list_scenes(ch["chapter_id"]))
                icon = "🟢" if ch.get("published") else "📝"
                opts.append(discord.SelectOption(
                    label=f"{icon} {ch['title']}"[:100],
                    value=ch["chapter_id"],
                    description=f"{sc_count} scene(s) · 🪙{ch.get('reward_coins', 0)}"[:100],
                    default=(ch["chapter_id"] == self.selected_chapter_id),
                ))
            sel = discord.ui.Select(placeholder="Select chapter…", options=opts, row=1)
            sel.callback = self._on_select_chapter
            self.add_item(sel)
        else:
            self.selected_chapter_id = None

        new_btn = discord.ui.Button(label="New Chapter", emoji="➕", style=discord.ButtonStyle.success, row=2)
        new_btn.callback = self._on_new_chapter
        self.add_item(new_btn)

        ch = self._selected_chapter()
        if ch:
            sc_btn = discord.ui.Button(label="Edit Scenes", emoji="🎬", style=discord.ButtonStyle.primary, row=2)
            sc_btn.callback = self._on_open_scenes
            ed_btn = discord.ui.Button(label="Edit Info", emoji="✏️", style=discord.ButtonStyle.secondary, row=2)
            ed_btn.callback = self._on_edit_chapter
            pub_lbl = "Unpublish" if ch.get("published") else "Publish"
            pub_emoji = "📥" if ch.get("published") else "🚀"
            pub_style = discord.ButtonStyle.secondary if ch.get("published") else discord.ButtonStyle.success
            pub_btn = discord.ui.Button(label=pub_lbl, emoji=pub_emoji, style=pub_style, row=2)
            pub_btn.callback = self._on_toggle_publish
            dl_btn = discord.ui.Button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=2)
            dl_btn.callback = self._on_delete_chapter
            for b in (sc_btn, ed_btn, pub_btn, dl_btn):
                self.add_item(b)

            if SP.can_edit_rewards(self.user):
                rw_btn = discord.ui.Button(
                    label="Reward Blade / Avatar", emoji="🎁",
                    style=discord.ButtonStyle.secondary, row=3,
                )
                rw_btn.callback = self._on_chapter_rewards
                self.add_item(rw_btn)

            if len(chapters) > 1:
                req_opts = [discord.SelectOption(label="No prerequisite (always open)", value="__none__")]
                for other in chapters[:24]:
                    if other["chapter_id"] != ch["chapter_id"]:
                        req_opts.append(discord.SelectOption(
                            label=f"Requires: {other['title']}"[:100],
                            value=other["chapter_id"],
                            default=(ch.get("unlock_chapter_id") == other["chapter_id"]),
                        ))
                req_sel = discord.ui.Select(placeholder="Unlock requirement…", options=req_opts[:25], row=4)
                req_sel.callback = self._on_set_prereq
                self.add_item(req_sel)

    # ── Scene Workbench Tab ───────────────────────────────────────────────────
    def _build_scenes_tab(self) -> None:
        ch = self._selected_chapter()
        if ch is None:
            self.tab = "chapters"
            self._build()
            return

        scenes = SS.list_scenes(ch["chapter_id"])
        if scenes:
            if not any(s["scene_id"] == self.selected_scene_id for s in scenes):
                self.selected_scene_id = scenes[0]["scene_id"]
            opts = []
            for idx, sc in enumerate(scenes[:25]):
                side = sc.get("active_side", "left")
                if side == "left":
                    sp = SS.speaker_label(sc.get("left_type", "none"), sc.get("left_ref"))
                elif side == "right":
                    sp = SS.speaker_label(sc.get("right_type", "none"), sc.get("right_ref"))
                else:
                    sp = "Narrator"
                preview = (sc.get("dialogue") or "").replace("\n", " ")[:48]
                b_mark = " ⚔️" if sc.get("battle_json") else ""
                opts.append(discord.SelectOption(
                    label=f"{idx + 1}. [{sp}]{b_mark}"[:100],
                    value=sc["scene_id"],
                    description=(preview or "Empty dialogue")[:100],
                    default=(sc["scene_id"] == self.selected_scene_id),
                ))
            sel = discord.ui.Select(placeholder="Select scene…", options=opts, row=0)
            sel.callback = self._on_select_scene
            self.add_item(sel)
        else:
            self.selected_scene_id = None

        add_btn = discord.ui.Button(label="Add Scene", emoji="➕", style=discord.ButtonStyle.success, row=1)
        add_btn.callback = self._on_add_scene
        back_btn = discord.ui.Button(label="Chapters", emoji="◀️", style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._make_tab_cb("chapters")
        self.add_item(add_btn)

        sc = self._selected_scene()
        if sc:
            txt_btn = discord.ui.Button(label="Edit Text", emoji="✏️", style=discord.ButtonStyle.primary, row=1)
            txt_btn.callback = self._on_edit_scene_text
            pv_btn = discord.ui.Button(label="Live Preview", emoji="👁️", style=discord.ButtonStyle.secondary, row=1)
            pv_btn.callback = self._on_preview_scene
            self.add_item(txt_btn)
            self.add_item(pv_btn)
        self.add_item(back_btn)

        if sc:
            l_btn = discord.ui.Button(label="Left Slot", emoji="◀️", style=discord.ButtonStyle.secondary, row=2)
            l_btn.callback = self._on_pick_slot("left")
            r_btn = discord.ui.Button(label="Right Slot", emoji="▶️", style=discord.ButtonStyle.secondary, row=2)
            r_btn.callback = self._on_pick_slot("right")
            sp_btn = discord.ui.Button(
                label=f"Speaking: {sc.get('active_side', 'left').title()}",
                emoji="🗣️", style=discord.ButtonStyle.primary, row=2,
            )
            sp_btn.callback = self._on_cycle_speaker
            bg_btn = discord.ui.Button(label="Background", emoji="🖼️", style=discord.ButtonStyle.secondary, row=2)
            bg_btn.callback = self._on_pick_bg
            bt_btn = discord.ui.Button(label="Battle", emoji="⚔️", style=discord.ButtonStyle.secondary, row=2)
            bt_btn.callback = self._on_setup_battle
            for b in (l_btn, r_btn, sp_btn, bg_btn, bt_btn):
                self.add_item(b)

            up_btn = discord.ui.Button(label="Move Up", emoji="⬆️", style=discord.ButtonStyle.secondary, row=3)
            up_btn.callback = self._on_move_scene(-1)
            dn_btn = discord.ui.Button(label="Move Down", emoji="⬇️", style=discord.ButtonStyle.secondary, row=3)
            dn_btn.callback = self._on_move_scene(1)
            dup_btn = discord.ui.Button(label="Duplicate", emoji="📋", style=discord.ButtonStyle.secondary, row=3)
            dup_btn.callback = self._on_duplicate_scene
            del_btn = discord.ui.Button(label="Delete Scene", emoji="🗑️", style=discord.ButtonStyle.danger, row=3)
            del_btn.callback = self._on_delete_scene
            for b in (up_btn, dn_btn, dup_btn, del_btn):
                self.add_item(b)

    # ── Role Tab ──────────────────────────────────────────────────────────────
    def _build_role_tab(self) -> None:
        if SP.is_admin(self.user):
            allowed = SP.storywriter_rewards_allowed()
            btn = discord.ui.Button(
                label=("Writer Rewards: ON" if allowed else "Writer Rewards: OFF"),
                emoji="🎁",
                style=(discord.ButtonStyle.success if allowed else discord.ButtonStyle.secondary),
                row=1,
            )
            btn.callback = self._on_toggle_writer_rewards
            self.add_item(btn)

    # ── Embeds ────────────────────────────────────────────────────────────────
    def embed(self) -> discord.Embed:
        if self.tab == "cast":
            chars = SS.list_characters()
            e = discord.Embed(
                title="🎭 Story Studio — Cast & Uploaded Photos",
                description=(
                    "Upload custom NPC photos here. Remember: in any scene you can "
                    "also pick **Player (You)**, **any in-game Avatar**, or **any Beyblade**!"
                ),
                colour=0x9B59B6,
            )
            ch = next((c for c in chars if c["char_id"] == self.selected_char_id), None)
            if ch:
                asset = SS.get_asset(ch.get("asset_id") or "") if ch.get("asset_id") else None
                if asset and asset.get("image_url"):
                    photo_txt = "🔗 Linked URL"
                elif asset and asset.get("data"):
                    photo_txt = "✅ Uploaded"
                else:
                    photo_txt = "❌ None"
                e.add_field(
                    name=f"Selected: {ch['name']}",
                    value=(
                        f"Tagline: {ch.get('tagline') or '*None*'}\n"
                        f"Accent: `{ch.get('accent_color', '#3B82F6')}` · "
                        f"Photo: {photo_txt}"
                    ),
                    inline=False,
                )
            else:
                e.add_field(name="No Custom NPCs Yet", value="Click **Add Character** to upload a photo.", inline=False)
            return e

        if self.tab == "bgs":
            bgs = SS.list_assets("bg")
            e = discord.Embed(
                title="🖼️ Story Studio — Scene Backgrounds",
                description="Upload arena, school, or street backgrounds (or link by URL) to reuse across any scene.",
                colour=0x1ABC9C,
            )
            if bgs:
                e.add_field(
                    name=f"Scene Backgrounds ({len(bgs)})",
                    value="\n".join(
                        f"• {'🔗' if b.get('image_url') else '💾'} **{b['name']}**"
                        for b in bgs[:15]
                    ),
                    inline=False,
                )
            else:
                e.add_field(name="No Backgrounds Yet", value="Click **Upload Background** to add one.", inline=False)
            return e

        if self.tab == "role":
            rid = SP.get_storywriter_role_id()
            uids = SP.get_storywriter_user_ids()
            role_txt = f"<@&{rid}>" if rid else "Any role named `Storywriter` (default)"
            users_txt = ", ".join(f"<@{u}>" for u in uids) if uids else "*None*"
            e = discord.Embed(
                title="⚙️ Story Studio — Storywriter Permissions",
                description="Bot Admins always have Story Studio access. Manage Storywriter access with `;storywriter`:",
                colour=0x5865F2,
            )
            e.add_field(name="Storywriter Role", value=role_txt, inline=False)
            e.add_field(name="Extra Storywriters", value=users_txt, inline=False)
            e.add_field(
                name="Admin Commands",
                value=(
                    "`;storywriter role @Role` — set the Storywriter role\n"
                    "`;storywriter add @User` / `remove @User` — grant/revoke a writer\n"
                    "`;storywriter list` — inspect current permissions"
                ),
                inline=False,
            )
            return e

        if self.tab == "scenes":
            ch = self._selected_chapter() or {"title": "Chapter", "chapter_id": ""}
            scenes = SS.list_scenes(ch["chapter_id"])
            sc = self._selected_scene()
            e = discord.Embed(
                title=f"🎬 Scene Workbench — {ch['title']}",
                description=f"**{len(scenes)}** scene(s) in this chapter.",
                colour=0xE67E22,
            )
            if sc:
                l_lbl = SS.speaker_label(sc.get("left_type", "none"), sc.get("left_ref"),
                                         player_name=self.user.display_name)
                r_lbl = SS.speaker_label(sc.get("right_type", "none"), sc.get("right_ref"),
                                         player_name=self.user.display_name)
                bg = SS.get_asset(sc.get("bg_asset_id") or "")
                bt = sc.get("battle_json")
                bt_txt = (f"⚔️ {bt['blade']} (Lv.{bt.get('level', 100)}, {bt.get('difficulty', 'elite')})"
                          if isinstance(bt, dict) and bt.get("blade") else "None")
                e.add_field(
                    name=f"Selected Scene #{sc['scene_order'] + 1}",
                    value=(
                        f"◀️ **Left:** {l_lbl}\n"
                        f"▶️ **Right:** {r_lbl}\n"
                        f"🗣️ **Speaking:** `{sc.get('active_side', 'left').title()}`"
                        + (f" (as *{sc['speaker_override']}*)" if sc.get("speaker_override") else "")
                        + f"\n🖼️ **Background:** {bg['name'] if bg else 'Default Arena'}\n"
                        f"⚔️ **Battle:** {bt_txt}\n\n"
                        f"💬 **Dialogue:**\n> {(sc.get('dialogue') or '...')[:400]}"
                    ),
                    inline=False,
                )
            else:
                e.add_field(name="Empty Chapter", value="Click **Add Scene** to write the first dialogue beat.", inline=False)
            return e

        # Chapters tab
        chapters = SS.list_chapters(published_only=False)
        ch = self._selected_chapter()
        e = discord.Embed(
            title="✍️ Story Studio — Chapters",
            description="Create, edit, preview, and publish visual Story Campaigns inside Discord.",
            colour=0x3498DB,
        )
        if ch:
            scenes = SS.list_scenes(ch["chapter_id"])
            status = "🟢 Published" if ch.get("published") else "📝 Draft (hidden from players)"
            rw_parts = []
            if ch.get("reward_coins"):
                rw_parts.append(f"🪙 {ch['reward_coins']:,}")
            if ch.get("reward_xp"):
                rw_parts.append(f"✨ {ch['reward_xp']:,} XP")
            if ch.get("reward_blade"):
                b_txt = ch["reward_blade"]
                if SS.is_restricted_reward_blade(b_txt) and not SS.is_restricted_reward_blade_approved(
                    ch["chapter_id"], b_txt, created_by=ch.get("created_by")
                ):
                    b_txt = f"{b_txt} *(blocked)*"
                rw_parts.append(f"🌀 {b_txt}")
            if ch.get("reward_avatar_id"):
                rw_parts.append(f"🃏 {SS.speaker_label('avatar', ch['reward_avatar_id'])}")
            e.add_field(
                name=f"Selected: {ch['title']}",
                value=(
                    f"Status: **{status}** · Scenes: **{len(scenes)}**\n"
                    f"Rewards: {' · '.join(rw_parts) if rw_parts else 'None'}\n"
                    f"{ch.get('description') or '*No description*'}"
                ),
                inline=False,
            )
        else:
            e.add_field(name="No Chapters Yet", value="Click **New Chapter** to start your first story!", inline=False)
        return e

    # ── Callbacks ─────────────────────────────────────────────────────────────
    async def _on_select_char(self, interaction: discord.Interaction) -> None:
        self.selected_char_id = interaction.data["values"][0]
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_add_char(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CharacterModal(self, None, require_photo=True))

    async def _on_edit_char(self, interaction: discord.Interaction) -> None:
        ch = SS.get_character(self.selected_char_id or "")
        if not ch:
            return await interaction.response.send_message("Character not found.", ephemeral=True)
        await interaction.response.send_modal(CharacterModal(self, ch, require_photo=True))

    async def _send_asset_preview(self, interaction: discord.Interaction, title: str,
                                    asset: Optional[dict], *, empty_msg: str,
                                    filename: str, colour: int) -> None:
        if not asset:
            return await interaction.response.send_message(empty_msg, ephemeral=True)
        if asset.get("data"):
            f = discord.File(io.BytesIO(asset["data"]), filename=filename)
            return await interaction.response.send_message(content=title, file=f, ephemeral=True)
        if asset.get("image_url"):
            e = discord.Embed(title=title, colour=colour)
            e.set_image(url=asset["image_url"])
            return await interaction.response.send_message(embed=e, ephemeral=True)
        return await interaction.response.send_message(empty_msg, ephemeral=True)

    async def _on_preview_char(self, interaction: discord.Interaction) -> None:
        ch = SS.get_character(self.selected_char_id or "")
        asset = SS.get_asset(ch.get("asset_id") or "") if ch else None
        await self._send_asset_preview(
            interaction,
            f"🎭 **{ch['name']}**" if ch else "Character",
            asset,
            empty_msg="No photo stored for this character.",
            filename="character.webp",
            colour=0x9B59B6,
        )

    async def _on_delete_char(self, interaction: discord.Interaction) -> None:
        if self.selected_char_id:
            ch = SS.get_character(self.selected_char_id)
            SS.delete_character(self.selected_char_id)
            if ch and ch.get("asset_id"):
                SS.delete_asset(ch["asset_id"])
            self.selected_char_id = None
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_select_bg(self, interaction: discord.Interaction) -> None:
        self.selected_bg_id = interaction.data["values"][0]
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_add_bg(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BackgroundModal(self))

    async def _on_preview_bg(self, interaction: discord.Interaction) -> None:
        asset = SS.get_asset(self.selected_bg_id or "")
        await self._send_asset_preview(
            interaction,
            f"🖼️ **{asset['name']}**" if asset else "Background",
            asset,
            empty_msg="Background not found.",
            filename="background.webp",
            colour=0x1ABC9C,
        )

    async def _on_delete_bg(self, interaction: discord.Interaction) -> None:
        if self.selected_bg_id:
            SS.delete_asset(self.selected_bg_id)
            self.selected_bg_id = None
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_select_chapter(self, interaction: discord.Interaction) -> None:
        self.selected_chapter_id = interaction.data["values"][0]
        self.selected_scene_id = None
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_new_chapter(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ChapterModal(self, interaction.user, None))

    async def _on_edit_chapter(self, interaction: discord.Interaction) -> None:
        ch = self._selected_chapter()
        if ch:
            await interaction.response.send_modal(ChapterModal(self, interaction.user, ch))

    async def _on_open_scenes(self, interaction: discord.Interaction) -> None:
        self.tab = "scenes"
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_toggle_publish(self, interaction: discord.Interaction) -> None:
        ch = self._selected_chapter()
        if not ch:
            return
        if not ch.get("published") and not SS.list_scenes(ch["chapter_id"]):
            return await interaction.response.send_message(
                "Add at least 1 scene before publishing this chapter!", ephemeral=True
            )
        SS.save_chapter(
            ch["title"], ch.get("description", ""),
            chapter_id=ch["chapter_id"],
            sort_order=ch.get("sort_order"),
            cover_asset_id=ch.get("cover_asset_id"),
            published=not ch.get("published"),
            unlock_chapter_id=ch.get("unlock_chapter_id"),
            reward_coins=ch.get("reward_coins", 0),
            reward_xp=ch.get("reward_xp", 0),
            reward_blade=ch.get("reward_blade"),
            reward_avatar_id=ch.get("reward_avatar_id"),
            edited_by=interaction.user,
        )
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_delete_chapter(self, interaction: discord.Interaction) -> None:
        if self.selected_chapter_id:
            SS.delete_chapter(self.selected_chapter_id)
            self.selected_chapter_id = None
            self.selected_scene_id = None
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_chapter_rewards(self, interaction: discord.Interaction) -> None:
        ch = self._selected_chapter()
        if not ch:
            return
        view = ChapterRewardPickerView(self, ch)
        await interaction.response.send_message(view.summary(), view=view, ephemeral=True)

    async def _on_set_prereq(self, interaction: discord.Interaction) -> None:
        ch = self._selected_chapter()
        if not ch:
            return
        val = interaction.data["values"][0]
        req_id = None if val == "__none__" else val
        SS.save_chapter(
            ch["title"], ch.get("description", ""),
            chapter_id=ch["chapter_id"],
            sort_order=ch.get("sort_order"),
            cover_asset_id=ch.get("cover_asset_id"),
            published=ch.get("published", False),
            unlock_chapter_id=req_id,
            reward_coins=ch.get("reward_coins", 0),
            reward_xp=ch.get("reward_xp", 0),
            reward_blade=ch.get("reward_blade"),
            reward_avatar_id=ch.get("reward_avatar_id"),
            edited_by=interaction.user,
        )
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_select_scene(self, interaction: discord.Interaction) -> None:
        self.selected_scene_id = interaction.data["values"][0]
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_add_scene(self, interaction: discord.Interaction) -> None:
        if not self.selected_chapter_id:
            return
        await interaction.response.send_modal(SceneTextModal(self, self.selected_chapter_id, None))

    async def _on_edit_scene_text(self, interaction: discord.Interaction) -> None:
        sc = self._selected_scene()
        if sc:
            await interaction.response.send_modal(SceneTextModal(self, sc["chapter_id"], sc))

    async def _on_preview_scene(self, interaction: discord.Interaction) -> None:
        ch = self._selected_chapter()
        sc = self._selected_scene()
        if not ch or not sc:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        scenes = SS.list_scenes(ch["chapter_id"])
        idx = next((i for i, s in enumerate(scenes) if s["scene_id"] == sc["scene_id"]), 0)
        file = await SR.render_scene_file(
            self.cog.bot, interaction.user, ch, sc, idx, max(1, len(scenes))
        )
        if file is None:
            return await interaction.followup.send("⚠️ Could not render preview.", ephemeral=True)
        await interaction.followup.send(
            content=f"👁️ Preview of **Scene {idx + 1}** (`{ch['title']}`):",
            file=file,
            ephemeral=True,
        )

    def _on_pick_slot(self, side: str):
        async def _cb(interaction: discord.Interaction) -> None:
            sc = self._selected_scene()
            if not sc:
                return
            view = SlotPickerView(self, sc, side)
            await interaction.response.send_message(
                f"Choose who appears on the **{side.title()}** side:",
                view=view,
                ephemeral=True,
            )
        return _cb

    async def _on_cycle_speaker(self, interaction: discord.Interaction) -> None:
        sc = self._selected_scene()
        if not sc:
            return
        order = ("left", "right", "narrator")
        cur = sc.get("active_side", "left")
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "left"
        SS.save_scene(
            sc["chapter_id"],
            scene_id=sc["scene_id"],
            scene_order=sc["scene_order"],
            left_type=sc.get("left_type", "none"),
            left_ref=sc.get("left_ref"),
            right_type=sc.get("right_type", "none"),
            right_ref=sc.get("right_ref"),
            active_side=nxt,
            speaker_override=sc.get("speaker_override"),
            dialogue=sc.get("dialogue", ""),
            bg_asset_id=sc.get("bg_asset_id"),
            battle_json=sc.get("battle_json"),
            choices_json=sc.get("choices_json"),
        )
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_pick_bg(self, interaction: discord.Interaction) -> None:
        sc = self._selected_scene()
        if not sc:
            return
        await interaction.response.send_message(
            "Pick a background for this scene:",
            view=BgPickerView(self, sc),
            ephemeral=True,
        )

    async def _on_setup_battle(self, interaction: discord.Interaction) -> None:
        sc = self._selected_scene()
        if not sc:
            return
        view = BattleSetupView(self, sc)
        await interaction.response.send_message(view.summary(), view=view, ephemeral=True)

    def _on_move_scene(self, delta: int):
        async def _cb(interaction: discord.Interaction) -> None:
            ch = self._selected_chapter()
            sc = self._selected_scene()
            if not ch or not sc:
                return
            scenes = SS.list_scenes(ch["chapter_id"])
            ids = [s["scene_id"] for s in scenes]
            if sc["scene_id"] not in ids:
                return
            i = ids.index(sc["scene_id"])
            j = i + delta
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
                SS.reorder_scenes(ch["chapter_id"], ids)
            self._build()
            await interaction.response.edit_message(embed=self.embed(), view=self)
        return _cb

    async def _on_duplicate_scene(self, interaction: discord.Interaction) -> None:
        sc = self._selected_scene()
        if not sc:
            return
        dup = SS.save_scene(
            sc["chapter_id"],
            left_type=sc.get("left_type", "none"),
            left_ref=sc.get("left_ref"),
            right_type=sc.get("right_type", "none"),
            right_ref=sc.get("right_ref"),
            active_side=sc.get("active_side", "left"),
            speaker_override=sc.get("speaker_override"),
            dialogue=sc.get("dialogue", ""),
            bg_asset_id=sc.get("bg_asset_id"),
            battle_json=sc.get("battle_json"),
            choices_json=sc.get("choices_json"),
        )
        self.selected_scene_id = dup["scene_id"]
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_delete_scene(self, interaction: discord.Interaction) -> None:
        if self.selected_scene_id:
            SS.delete_scene(self.selected_scene_id)
            self.selected_scene_id = None
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def _on_toggle_writer_rewards(self, interaction: discord.Interaction) -> None:
        if not SP.is_admin(interaction.user):
            return await interaction.response.send_message("Admins only.", ephemeral=True)
        SP.set_storywriter_rewards_allowed(not SP.storywriter_rewards_allowed())
        self._build()
        await interaction.response.edit_message(embed=self.embed(), view=self)
