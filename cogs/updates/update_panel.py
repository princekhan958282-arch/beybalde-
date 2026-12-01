"""
cogs/updates/update_panel.py — `/update` compose screen & Checks tracker.

Create · Edit Sections · Preview · Send · Checks & Verify · Status · Cancel · History

Six+ operations behind one picker command, keeping Discord's 5-row component
budget cleanly separated across ComposeView and ChecksTrackerView.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

import discord

from . import prefs as P
from . import service as SV
from . import store as S
from . import targeting as T
from . import worker as W

log = logging.getLogger("beyblade_bot.updates.panel")

COLOUR = 0x5865F2

# The draft each admin is working on. In memory as a fast cursor, with DB
# fallback via `active_draft_for()` so a restart never strands a draft.
_drafts: dict[int, str] = {}


def draft_for(user_id: int) -> str | None:
    return _drafts.get(int(user_id))


def set_draft(user_id: int, update_id: Optional[str]) -> None:
    uid = int(user_id)
    if update_id is None:
        _drafts.pop(uid, None)
    else:
        _drafts[uid] = update_id


def active_draft_for(user_id: int) -> str | None:
    """Return the admin's active draft id, recovering the latest DB draft after a restart."""
    uid = int(user_id)
    cur = _drafts.get(uid)
    if cur and S.get_update(cur):
        return cur
    rows = S.list_broadcast_updates(25)
    mine = next((r["update_id"] for r in rows
                 if r.get("state") == SV.DRAFT and str(r.get("created_by") or "") == str(uid)), None)
    if mine:
        _drafts[uid] = mine
        return mine
    any_draft = next((r["update_id"] for r in rows if r.get("state") == SV.DRAFT), None)
    if any_draft:
        _drafts[uid] = any_draft
        return any_draft
    return None


def _is_owner(user) -> bool:
    from cogs.admin import actions as A
    uid = getattr(user, "id", None)
    admin_ids = getattr(A, "ADMIN_IDS", {A.MASTER_ID})
    return uid in admin_ids or uid == A.MASTER_ID


def parse_reward_input(raw: str) -> dict:
    """Parse freeform reward text like '500 coins, 50 xp' into {'coins': ..., 'exp': ...}."""
    text = str(raw or "").strip().lower()
    reward: dict[str, int] = {}
    if not text:
        return reward
    m_coins = re.search(r"(\d+)\s*(?:coins?|c)\b", text) or re.search(r"coins?:\s*(\d+)", text)
    if m_coins:
        val = int(m_coins.group(1))
        if val > 0:
            reward["coins"] = val
    elif text.isdigit():
        val = int(text)
        if val > 0:
            reward["coins"] = val
    m_exp = re.search(r"(\d+)\s*(?:exp|xp)\b", text) or re.search(r"(?:exp|xp):\s*(\d+)", text)
    if m_exp:
        val = int(m_exp.group(1))
        if val > 0:
            reward["exp"] = val
    return reward


def format_reward_input(reward: Optional[dict]) -> str:
    if not reward:
        return ""
    parts = []
    if reward.get("coins"):
        parts.append(f"{int(reward['coins'])} coins")
    if reward.get("exp"):
        parts.append(f"{int(reward['exp'])} exp")
    return ", ".join(parts)


def preview_embeds(bot, update_id: str) -> list[discord.Embed] | None:
    """The reach/preview embeds for one draft, or None if it no longer exists."""
    upd = S.get_update(update_id)
    if not upd:
        return None
    aud = upd.get("audience") or {}
    b_mode = aud.get("broadcast_mode", "dms")
    res = T.resolve(bot, aud)
    reach = T.reachable(bot, res["ids"])
    desc = (f"**{len(res['ids']):,}** DM targeted · "
            f"**{len(reach):,}** DM reachable right now")
    if b_mode == "guilds":
        desc = "📢 **Server Channels Only** — no player DMs will be queued."
    e = discord.Embed(title="👁️  Preview", colour=COLOUR, description=desc)
    b_label = {
        "both": "🚀 DMs & Server Channels",
        "dms": "📬 DMs Only",
        "guilds": "📢 Server Channels Only",
    }.get(b_mode, b_mode)
    e.add_field(name="Delivery", value=b_label, inline=True)
    e.add_field(name="Audience", value=T.describe(aud), inline=False)
    if res["dropped_no_beys"] and b_mode != "guilds":
        e.add_field(
            name="Filtered out",
            value=(f"**{res['dropped_no_beys']:,}** of "
                   f"{res['total_before']:,} own no blades and were dropped."),
            inline=False)
    gap = len(res["ids"]) - len(reach)
    if gap > 0 and b_mode != "guilds":
        e.add_field(
            name="Unreachable",
            value=(f"**{gap:,}** share no server with the bot. They stay "
                   f"queued and will record as BLOCKED."),
            inline=False)
    return [e, W.build_embed(upd)]


def send_stats(bot, update_id: str) -> dict | None:
    """Queue the draft for delivery. None if the draft no longer exists."""
    if not S.get_update(update_id):
        return None
    return SV.queue(bot, update_id)


def format_send_summary(stats: dict) -> str:
    b_mode = stats.get("broadcast_mode", "dms")
    if b_mode == "guilds":
        return ("📢 Broadcast started to configured server update channels!\n"
                "Use **/update → ✅ Checks & Verify** to monitor channel posts and claims.")
    prefix = "🚀 Broadcast started to server channels & queued " if b_mode == "both" else "🚀 Queued "
    return (f"{prefix}**{stats['queued']:,}** new DM deliveries "
            f"(of {stats['targeted']:,} targeted"
            + (f", {stats['dropped_no_beys']:,} dropped for owning no blades"
               if stats.get("dropped_no_beys") else "")
            + ").\nThe worker is running — open **/update → ✅ Checks & Verify** "
              "or **📊 Status** to watch progress.")


async def _reply_error(interaction: discord.Interaction, context: str,
                       exc: BaseException) -> None:
    """Log an interaction failure and always answer Discord ephemerally."""
    log.exception("[updates] %s failed", context)
    try:
        from utils import errorlog
        errorlog.record(f"updates.{context}", exc)
    except Exception:                                    # noqa: BLE001
        pass
    msg = f"⚠️ `{context}` failed (`{type(exc).__name__}`) — see the error log."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:                                    # noqa: BLE001
        pass


class _UpdateModal(discord.ui.Modal):
    async def on_error(self, interaction: discord.Interaction,
                       error: Exception) -> None:
        await _reply_error(interaction, type(self).__name__, error)

    async def _clean_image_or_reply(self, interaction: discord.Interaction,
                                    raw_img: str) -> tuple[bool, Optional[str]]:
        raw = str(raw_img or "").strip()
        clean = SV.clean_image_url(raw)
        if raw and clean is None:
            await interaction.response.send_message(
                "❌ **Image URL** must be a valid `http://` or `https://` URL.",
                ephemeral=True)
            return False, None
        return True, clean


class ComposeModal(_UpdateModal, title="📣 New update"):
    def __init__(self, panel) -> None:
        super().__init__(timeout=900)
        self.panel = panel
        self.cog = getattr(panel, "cog", None)
        from utils.buildinfo import VERSION
        try:
            from cogs.admin.actions import update_note
            drafted = update_note()
        except Exception:                                # noqa: BLE001
            drafted = f"Beycord is now on **{VERSION}**."
        self.title_in = discord.ui.TextInput(
            label="Title", max_length=140, required=True,
            placeholder=f"Beycord {VERSION}")
        self.body_in = discord.ui.TextInput(
            label="What changed?",
            placeholder="Supports ## Features, ## Balance, ## Fixes",
            style=discord.TextStyle.paragraph,
            max_length=1800, required=True, default=drafted[:1800])
        self.image_in = discord.ui.TextInput(
            label="Image URL (optional, https://...)", required=False, max_length=400)
        self.reward_in = discord.ui.TextInput(
            label="Reward (optional, e.g. 500 coins, 50 exp)",
            placeholder="500 coins, 50 exp", required=False, max_length=50)
        for item in (self.title_in, self.body_in, self.image_in, self.reward_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, clean_img = await self._clean_image_or_reply(
            interaction, self.image_in.value or "")
        if not ok:
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        reward = parse_reward_input(str(self.reward_in.value or ""))
        from utils.buildinfo import VERSION

        body = str(self.body_in.value).strip()
        parsed = W.parse_sections({"body": body})
        sections = parsed if any(parsed.get(k) for k in W.SECTION_META) else None

        row = await asyncio.to_thread(
            SV.create,
            event="UPDATE_RELEASED",
            title=str(self.title_in.value).strip(),
            body=body,
            image_url=clean_img,
            version=VERSION,
            priority=P.NORMAL,
            audience={"kind": T.ALL, "skip_no_beys": True},
            broadcast_mode="both",
            scope="public",
            sections=sections,
            created_by=interaction.user.id,
            reward=reward or None,
        )
        set_draft(interaction.user.id, row["update_id"])
        await interaction.followup.send(
            embed=_draft_card(row["update_id"], upd=row),
            view=ComposeView(row["update_id"], self.cog, upd=row),
            ephemeral=True)


class EditDraftModal(_UpdateModal, title="✏️ Edit update draft"):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        super().__init__(timeout=900)
        self.update_id = update_id
        self.cog = cog
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        aud = upd.get("audience") or {}
        self.title_in = discord.ui.TextInput(
            label="Title", max_length=140, required=True,
            default=(upd.get("title") or "")[:140])
        self.body_in = discord.ui.TextInput(
            label="Patch notes body",
            style=discord.TextStyle.paragraph,
            max_length=4000, required=True,
            default=(upd.get("body") or "")[:4000])
        self.image_in = discord.ui.TextInput(
            label="Image URL (optional, https://...)", required=False,
            max_length=400, default=(upd.get("image_url") or "")[:400])
        self.reward_in = discord.ui.TextInput(
            label="Reward (optional, e.g. 500 coins, 50 exp)",
            required=False, max_length=50,
            default=format_reward_input(aud.get("reward"))[:50])
        for item in (self.title_in, self.body_in, self.image_in, self.reward_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, clean_img = await self._clean_image_or_reply(
            interaction, self.image_in.value or "")
        if not ok:
            return

        await interaction.response.defer()
        upd = await asyncio.to_thread(S.get_update, self.update_id)
        if not upd:
            return await interaction.followup.send(
                "That draft no longer exists.", ephemeral=True)

        body = str(self.body_in.value).strip()
        reward = parse_reward_input(str(self.reward_in.value or ""))
        aud = dict(upd.get("audience") or {})
        if reward:
            aud["reward"] = reward
        else:
            aud.pop("reward", None)
        parsed = W.parse_sections({"body": body})
        if any(parsed.get(k) for k in W.SECTION_META):
            aud["sections"] = parsed
        else:
            aud.pop("sections", None)

        updated = {
            **upd,
            "title": str(self.title_in.value).strip()[:250] or "Untitled",
            "body": body,
            "image_url": clean_img,
            "audience": aud,
        }
        await asyncio.to_thread(S.put_update, updated)
        await interaction.edit_original_response(
            embed=_draft_card(self.update_id, upd=updated),
            view=ComposeView(self.update_id, self.cog, upd=updated))


class SectionsModal(_UpdateModal, title="📝 Edit Patch Note Sections"):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        super().__init__(timeout=900)
        self.update_id = update_id
        self.cog = cog
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        secs = W.parse_sections(upd)
        self._summary = secs.get("SUMMARY", "")
        self.features_in = discord.ui.TextInput(
            label="✨ Features (optional)",
            style=discord.TextStyle.paragraph, required=False, max_length=1200,
            default=secs.get("FEATURES", "")[:1200])
        self.balance_in = discord.ui.TextInput(
            label="⚖️ Balance Changes (optional)",
            style=discord.TextStyle.paragraph, required=False, max_length=1200,
            default=secs.get("BALANCE", "")[:1200])
        self.fixes_in = discord.ui.TextInput(
            label="🐛 Bug Fixes (optional)",
            style=discord.TextStyle.paragraph, required=False, max_length=1200,
            default=secs.get("FIXES", "")[:1200])
        for item in (self.features_in, self.balance_in, self.fixes_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        upd = await asyncio.to_thread(S.get_update, self.update_id)
        if not upd:
            return await interaction.followup.send(
                "That draft no longer exists.", ephemeral=True)
        sections = {
            "SUMMARY": self._summary,
            "FEATURES": str(self.features_in.value or "").strip(),
            "BALANCE": str(self.balance_in.value or "").strip(),
            "FIXES": str(self.fixes_in.value or "").strip(),
        }
        new_body = W.compose_body_from_sections(self._summary, sections)
        if not new_body:
            new_body = upd.get("body") or ""
        aud = dict(upd.get("audience") or {})
        if any(sections.get(k) for k in W.SECTION_META):
            aud["sections"] = sections
        else:
            aud.pop("sections", None)
        updated = {**upd, "body": new_body, "audience": aud}
        await asyncio.to_thread(S.put_update, updated)
        await interaction.edit_original_response(
            embed=_draft_card(self.update_id, upd=updated),
            view=ComposeView(self.update_id, self.cog, upd=updated))


class PrioritySelect(discord.ui.Select):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        cur = P.normalise(upd.get("priority"))
        opts = []
        for p in P.PRIORITIES:
            emoji, label, _c = P.PRIORITY_LABEL[p]
            note = ("always delivered, ignores opt-out"
                    if P.overrides_optout(p) else "respects the player's switch")
            opts.append(discord.SelectOption(
                label=label, value=p, emoji=emoji, description=note,
                default=(p == cur)))
        super().__init__(placeholder="Priority…", options=opts, row=0)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if upd:
            upd = {**upd, "priority": self.values[0]}
            S.put_update(upd)
        await interaction.response.edit_message(
            embed=_draft_card(self.update_id, upd=upd),
            view=ComposeView(self.update_id, self.cog, upd=upd))


class AudienceSelect(discord.ui.Select):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        cur = (upd.get("audience") or {}).get("kind", T.ALL)
        opts = []
        for kind in (T.ALL, T.ACTIVE, T.NEW):
            emoji, label = T.LABEL[kind]
            opts.append(discord.SelectOption(
                label=label, value=kind, emoji=emoji,
                default=(kind == cur)))
        super().__init__(placeholder="Who gets it…", options=opts, row=1)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if upd:
            aud = dict(upd.get("audience") or {})
            aud["kind"] = self.values[0]
            aud.setdefault("skip_no_beys", True)
            upd = {**upd, "audience": aud}
            S.put_update(upd)
        await interaction.response.edit_message(
            embed=_draft_card(self.update_id, upd=upd),
            view=ComposeView(self.update_id, self.cog, upd=upd))


class BroadcastModeSelect(discord.ui.Select):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        cur = (upd.get("audience") or {}).get("broadcast_mode", "both")
        opts = [
            discord.SelectOption(label="DMs & Server Channels", value="both", emoji="🚀",
                                 description="Deliver to DMs and announce channels", default=(cur == "both")),
            discord.SelectOption(label="DMs Only", value="dms", emoji="📬",
                                 description="Send direct messages to targeted players", default=(cur == "dms")),
            discord.SelectOption(label="Server Channels Only", value="guilds", emoji="📢",
                                 description="Post only to configured server update channels", default=(cur == "guilds")),
        ]
        super().__init__(placeholder="Delivery route…", options=opts, row=2)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if upd:
            aud = dict(upd.get("audience") or {})
            aud["broadcast_mode"] = self.values[0]
            upd = {**upd, "audience": aud}
            S.put_update(upd)
        await interaction.response.edit_message(
            embed=_draft_card(self.update_id, upd=upd),
            view=ComposeView(self.update_id, self.cog, upd=upd))


class SkipNoBeysButton(discord.ui.Button):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        upd = upd if upd is not None else (S.get_update(update_id) or {})
        on = (upd.get("audience") or {}).get("skip_no_beys", True)
        super().__init__(
            label=("Skipping 0-blade users" if on
                   else "Including 0-blade users"),
            emoji=("🚫" if on else "🌍"), row=3,
            style=(discord.ButtonStyle.secondary if on
                   else discord.ButtonStyle.primary))
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if upd:
            aud = dict(upd.get("audience") or {})
            aud["skip_no_beys"] = not aud.get("skip_no_beys", True)
            upd = {**upd, "audience": aud}
            S.put_update(upd)
        await interaction.response.edit_message(
            embed=_draft_card(self.update_id, upd=upd),
            view=ComposeView(self.update_id, self.cog, upd=upd))


class EditSectionsButton(discord.ui.Button):
    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Edit Sections", emoji="📝", row=3,
                         style=discord.ButtonStyle.secondary)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        try:
            await interaction.response.send_modal(SectionsModal(self.update_id, self.cog))
        except Exception as exc:                         # noqa: BLE001
            await _reply_error(interaction, "edit_sections", exc)


class EditDraftButton(discord.ui.Button):
    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Edit Info", emoji="✏️", row=3,
                         style=discord.ButtonStyle.secondary)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        try:
            await interaction.response.send_modal(EditDraftModal(self.update_id, self.cog))
        except Exception as exc:                         # noqa: BLE001
            await _reply_error(interaction, "edit_info", exc)


async def _deliver_preview(bot, interaction: discord.Interaction,
                           update_id: str, fetch_fn=None) -> None:
    upd = await asyncio.to_thread(S.get_update, update_id)
    if upd:
        await T.ensure_guild_members(bot, upd.get("audience") or {})
    fn = fetch_fn or (lambda: preview_embeds(bot, update_id))
    embeds = await asyncio.to_thread(fn)
    if embeds is None:
        return await interaction.followup.send(
            "That draft is gone.", ephemeral=True)
    await interaction.followup.send(embeds=embeds, ephemeral=True)


async def _deliver_send(bot, cog, interaction: discord.Interaction,
                        update_id: str, send_fn=None) -> None:
    upd = await asyncio.to_thread(S.get_update, update_id)
    if upd:
        await T.ensure_guild_members(bot, upd.get("audience") or {})
    fn = send_fn or (lambda: send_stats(bot, update_id))
    try:
        stats = await asyncio.to_thread(fn)
    except ValueError as exc:
        return await interaction.followup.send(f"🛑 {exc}", ephemeral=True)
    if stats is None:
        return await interaction.followup.send(
            "That draft is gone.", ephemeral=True)
    wake = getattr(cog, "wake", None)
    if callable(wake):
        wake()
    await interaction.followup.send(format_send_summary(stats), ephemeral=True)


class PreviewButton(discord.ui.Button):
    """See the reach before committing to it — without leaving this screen."""

    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Preview", emoji="👁️", row=4,
                         style=discord.ButtonStyle.secondary)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        bot = getattr(self.cog, "bot", None)
        if bot is None:
            return await interaction.response.send_message(
                "Can't preview from here — run **/update** and pick "
                "**👁️ Preview** instead.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _deliver_preview(bot, interaction, self.update_id)


class SendButton(discord.ui.Button):
    """Queue the draft for delivery."""

    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Send", emoji="🚀", row=4,
                         style=discord.ButtonStyle.success)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        bot = getattr(self.cog, "bot", None)
        if bot is None:
            return await interaction.response.send_message(
                "Can't send from here — run **/update** and pick "
                "**🚀 Send** instead.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _deliver_send(bot, self.cog, interaction, self.update_id)


class DiscardDraftButton(discord.ui.Button):
    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Discard", emoji="🗑️", row=4,
                         style=discord.ButtonStyle.danger)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        upd = S.get_update(self.update_id)
        if upd and upd.get("state") == SV.DRAFT:
            S.delete_update(self.update_id)
            if draft_for(interaction.user.id) == self.update_id:
                set_draft(interaction.user.id, None)
            await interaction.response.edit_message(
                content=f"🗑️ Draft `{self.update_id}` discarded.",
                embed=None, view=None)
        else:
            await interaction.response.send_message(
                "Only unsent `DRAFT` updates can be discarded — use **/update → 🛑 Cancel** for active sends.",
                ephemeral=True)


class ComposeView(discord.ui.View):
    def __init__(self, update_id: str, cog=None, *,
                 upd: Optional[dict] = None) -> None:
        super().__init__(timeout=900)
        self.update_id = update_id
        self.cog = cog
        row_data = upd if upd is not None else (S.get_update(update_id) or {})
        self.add_item(PrioritySelect(update_id, cog, upd=row_data))
        self.add_item(AudienceSelect(update_id, cog, upd=row_data))
        self.add_item(BroadcastModeSelect(update_id, cog, upd=row_data))
        self.add_item(SkipNoBeysButton(update_id, cog, upd=row_data))
        self.add_item(EditSectionsButton(update_id, cog))
        self.add_item(EditDraftButton(update_id, cog))
        self.add_item(PreviewButton(update_id, cog))
        self.add_item(SendButton(update_id, cog))
        self.add_item(DiscardDraftButton(update_id, cog))

    async def on_error(self, interaction: discord.Interaction,
                       error: Exception, item: discord.ui.Item) -> None:
        await _reply_error(interaction, type(item).__name__, error)


def _draft_card(update_id: str, *, upd: Optional[dict] = None) -> discord.Embed:
    upd = upd if upd is not None else (S.get_update(update_id) or {})
    emoji, label, colour = P.PRIORITY_LABEL.get(
        P.normalise(upd.get("priority")), P.PRIORITY_LABEL[P.NORMAL])
    aud = upd.get("audience") or {}
    e = discord.Embed(title=f"📝 Draft · {upd.get('title', '?')}"[:250],
                      description=(upd.get("body") or "")[:1000],
                      colour=colour)
    e.add_field(name="Priority", value=f"{emoji} {label}", inline=True)
    b_mode = aud.get("broadcast_mode", "both")
    b_label = {"both": "🚀 DMs & Server Channels", "dms": "📬 DMs Only",
               "guilds": "📢 Server Channels Only"}.get(b_mode, b_mode)
    e.add_field(name="Delivery", value=b_label, inline=True)
    e.add_field(name="Audience", value=T.describe(aud), inline=False)
    secs = W.parse_sections(upd)
    sec_tags = [f"{W.SECTION_META[k][0]} {W.SECTION_META[k][1]}"
                for k in ("FEATURES", "BALANCE", "FIXES") if secs.get(k)]
    if sec_tags:
        e.add_field(name="Patch Sections", value=" · ".join(sec_tags), inline=True)
    if aud.get("reward"):
        rew = aud["reward"]
        rew_desc = []
        if rew.get("coins"):
            rew_desc.append(f"🪙 {int(rew['coins']):,} Coins")
        if rew.get("exp"):
            rew_desc.append(f"⚡ {int(rew['exp']):,} EXP")
        e.add_field(name="🎁 Reward Attached", value=" · ".join(rew_desc) or "None", inline=False)
    e.set_footer(text=f"{update_id} · Use 📝 Edit Sections or 👁️ Preview, then 🚀 Send.")
    return e


# ── New Panel: Checks & Verify Tracker ────────────────────────────────────────

def build_checks_embed(update_id: str) -> discord.Embed:
    """Detailed delivery + Verify check-in + engagement dashboard for one update."""
    upd = S.get_update(update_id)
    if not upd:
        return discord.Embed(
            title="✅ Update Checks & Verification",
            description="*Update not found.*",
            colour=COLOUR)

    aud = upd.get("audience") or {}
    counts = S.counts(update_id)
    vstats = S.verification_stats(update_id, recent_limit=5)
    v_count = int(vstats.get("count", 0))
    sent = int(counts.get(W.SENT, 0))
    pending = int(counts.get(W.PENDING, 0)) + int(counts.get(W.SENDING, 0)) + int(counts.get(W.RETRY, 0))
    blocked = int(counts.get(W.BLOCKED, 0))
    failed = int(counts.get(W.FAILED, 0))

    pct = (v_count / sent * 100.0) if sent > 0 else 0.0
    ver = upd.get("version") or "—"
    state = upd.get("state", "?")
    b_mode = aud.get("broadcast_mode", "dms")
    b_label = {"both": "🚀 DMs & Server Channels", "dms": "📬 DMs Only",
               "guilds": "📢 Server Channels Only"}.get(b_mode, b_mode)

    e = discord.Embed(
        title=f"✅ Checks & Verify · {upd.get('title', update_id)}"[:250],
        description=(f"**Version:** `{ver}` · **State:** `{state}` · **Route:** {b_label}\n"
                     f"**Created:** <t:{int(upd.get('created_at') or 0)}:R> · `{update_id}`"),
        colour=COLOUR)

    check_line = f"**{v_count:,}** player(s) clicked **Verify**"
    if sent > 0:
        check_line += f"\nCheck rate: **{pct:.1f}%** ({v_count:,} / {sent:,} sent DMs)"
    if vstats.get("recent"):
        latest = vstats["recent"][0]
        check_line += f"\nLatest check: <@{latest['user_id']}> (<t:{int(latest['verified_at'])}:R>)"
    e.add_field(name="✅ Player Checks (Verify)", value=check_line, inline=False)

    if b_mode in ("dms", "both") or counts:
        e.add_field(
            name="📬 DM Delivery",
            value=(f"📨 Sent: **{sent:,}**\n"
                   f"⏳ Queued/Retry: **{pending:,}**\n"
                   f"🚫 Blocked: **{blocked:,}**\n"
                   f"❌ Failed: **{failed:,}**"),
            inline=True)

    if b_mode in ("guilds", "both"):
        gb = aud.get("guild_broadcast") or {}
        if gb.get("pending"):
            g_text = "⏳ Broadcasting to server channels…"
        elif gb:
            g_text = f"📢 Posted: **{int(gb.get('sent', 0)):,}**\n⚠️ Failed: **{int(gb.get('failed', 0)):,}**"
        else:
            g_text = "Not started yet"
        e.add_field(name="📢 Server Channels", value=g_text, inline=True)

    fb = S.feedback_summary(update_id)
    eng_lines = [
        f"🔥 Loved: **{fb.get('loved', 0):,}** · ⚖️ Good: **{fb.get('good', 0):,}** · ⚠️ Issues: **{fb.get('issues', 0):,}**"
    ]
    if aud.get("reward"):
        claims = S.reward_claim_count(update_id)
        eng_lines.insert(0, f"🎁 Rewards Claimed: **{claims:,}**")
    e.add_field(name="📊 Community Engagement", value="\n".join(eng_lines), inline=False)
    e.set_footer(text="Players check in using the ✅ Verify button on their update DM.")
    return e


class ChecksUpdateSelect(discord.ui.Select):
    def __init__(self, updates: list[dict], selected_id: Optional[str]) -> None:
        opts = []
        for upd in updates[:25]:
            uid = upd["update_id"]
            ver = upd.get("version") or "—"
            title = upd.get("title") or "Update"
            v_cnt = S.verification_stats(uid, recent_limit=1).get("count", 0)
            state = upd.get("state", "?")
            opts.append(discord.SelectOption(
                label=f"{ver} · {title}"[:100],
                value=uid,
                default=(uid == selected_id),
                description=f"{state} · ✅ {v_cnt:,} checked"[:100]))
        super().__init__(placeholder="Select an update to inspect…", options=opts, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        self.view.selected_id = self.values[0]
        self.view.rebuild()
        await interaction.response.edit_message(
            embed=self.view.build_embed(), view=self.view)


class ChecksRefreshButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        self.view.updates = S.list_broadcast_updates(25)
        self.view.rebuild()
        await interaction.response.edit_message(
            embed=self.view.build_embed(), view=self.view)


class ChecksVerifiersButton(discord.ui.Button):
    def __init__(self, update_id: str) -> None:
        super().__init__(label="Who Verified", emoji="👥", style=discord.ButtonStyle.secondary, row=1)
        self.update_id = update_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        stats = S.verification_stats(self.update_id, recent_limit=20)
        count = stats.get("count", 0)
        recent = stats.get("recent") or []
        if not recent:
            return await interaction.response.send_message(
                "No players have clicked **✅ Verify** for this update yet.",
                ephemeral=True)
        lines = [f"• <@{r['user_id']}> — <t:{int(r['verified_at'])}:R>" for r in recent]
        e = discord.Embed(
            title=f"👥 Checked / Verified Players ({count:,} total)",
            description="\n".join(lines)[:4000],
            colour=COLOUR)
        if count > len(recent):
            e.set_footer(text=f"Showing the {len(recent)} most recent checks.")
        await interaction.response.send_message(embed=e, ephemeral=True)


class ChecksOpenDraftButton(discord.ui.Button):
    def __init__(self, update_id: str, cog=None) -> None:
        super().__init__(label="Open in Composer", emoji="📝", style=discord.ButtonStyle.success, row=1)
        self.update_id = update_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        if not _is_owner(interaction.user):
            return await interaction.response.send_message(
                "That one isn't yours.", ephemeral=True)
        set_draft(interaction.user.id, self.update_id)
        await interaction.response.send_message(
            embed=_draft_card(self.update_id),
            view=ComposeView(self.update_id, self.cog),
            ephemeral=True)


class ChecksTrackerView(discord.ui.View):
    """Owner panel showing live DM check-ins (Verify count), delivery & engagement."""

    def __init__(self, bot=None, cog=None, selected_id: Optional[str] = None) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.cog = cog
        self.updates = S.list_broadcast_updates(25)
        if selected_id and any(u["update_id"] == selected_id for u in self.updates):
            self.selected_id = selected_id
        else:
            published = next((u["update_id"] for u in self.updates
                              if u.get("state") in (SV.QUEUED, SV.SENDING, SV.DONE)), None)
            self.selected_id = published or (self.updates[0]["update_id"] if self.updates else None)
        self.rebuild()

    def rebuild(self) -> None:
        self.clear_items()
        if self.updates:
            self.add_item(ChecksUpdateSelect(self.updates, self.selected_id))
            self.add_item(ChecksRefreshButton())
            if self.selected_id:
                self.add_item(ChecksVerifiersButton(self.selected_id))
                upd = next((u for u in self.updates if u["update_id"] == self.selected_id), None)
                if upd and upd.get("state") == SV.DRAFT:
                    self.add_item(ChecksOpenDraftButton(self.selected_id, self.cog))

    def build_embed(self) -> discord.Embed:
        if not self.updates or not self.selected_id:
            return discord.Embed(
                title="✅ Update Checks & Verification",
                description="*No update announcements created yet. Pick **📝 Create** in `/update` first.*",
                colour=COLOUR)
        return build_checks_embed(self.selected_id)
