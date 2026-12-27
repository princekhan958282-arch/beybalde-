"""
battle/ui.py
------------
Discord UI components for the battle system.

ChallengeView       — accept/decline challenge prompt sent to the opponent.
BlindDeckPickView   — public status embed + private ephemeral blind pick UI for 1v1.
PrivateSlotPickView — ephemeral equipped-slot selection buttons shown only to the active player.

The per-round control panel (_InChannelControlPanel) lives in session.py
because it holds a direct reference to BattleSession and would create a
circular import if placed here.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
from typing import Any, Optional

import discord
from discord import ui

from .constants import BLIND_PICK_TIMEOUT
from utils.embeds import RARITY_EMOJIS, TYPE_EMOJIS, rarity_colour

TYPE_EMOJI_LOWER = {k.lower(): v for k, v in TYPE_EMOJIS.items()}
log = logging.getLogger(__name__)


def resolve_slot_display(
    profile: Optional[dict],
    slot_entry: dict,
    *,
    bey_level: Optional[int] = None,
    avatar_bonuses: Any = None,
) -> dict:
    """Resolve display metadata and battle-accurate stats for one Deck slot."""
    from .type_gimmicks import passive_stat_multiplier
    from utils import bey_levels as BL
    from utils.bey_deck import scoped_profile_for_slot
    from utils.database import get_beyblade
    from utils.hp_system import max_hp_for_blade
    from utils.loadout import assemble_blade_stats, mastery_multiplier
    from utils.spin_mode import resolve as resolve_spin

    name = str(slot_entry.get("name") or "?")
    kind = str(slot_entry.get("kind") or "instance")
    scoped: Optional[dict] = None
    copy_obj: Optional[dict] = None

    if isinstance(profile, dict) and kind in ("instance", "custom", "copy"):
        scoped, blade, copy_obj = scoped_profile_for_slot(profile, slot_entry)
    else:
        blade = get_beyblade(name)

    is_copy = copy_obj is not None or kind == "copy"
    fixed_level_blocked = bool(bey_level is not None and is_copy)

    if blade is None:
        return {
            "name": name,
            "kind": kind,
            "rarity": "Common",
            "type": "Balance",
            "spin": "",
            "level": 1,
            "max_hp": 0,
            "atk": 0,
            "def_": 0,
            "sta": 0,
            "spc": 0,
            "parts": [],
            "copy_grade": None,
            "copy_id": None,
            "fixed_level_blocked": fixed_level_blocked,
            "missing": True,
        }

    calc_prof = copy.deepcopy(
        scoped if isinstance(scoped, dict)
        else (profile if isinstance(profile, dict) else {})
    )

    if not is_copy and bey_level is not None:
        resolved_spin = resolve_spin(calc_prof, blade)
        bkey = str(resolved_spin.get("name") or name)
        calc_prof.setdefault("bey_progress", {}).setdefault(bkey, {})["xp"] = BL.xp_for_level(bey_level)

    eff, _bd, lvl, base, pdeltas = assemble_blade_stats(
        calc_prof, blade, include_parts=not is_copy, av=None
    )

    # Mirror BattleSession starting HP and stats: HP pool -> avatar HP -> type passive HP;
    # ATK/DEF/STA -> mastery -> avatar -> type passive.
    hp_pool = max_hp_for_blade(eff)
    av = avatar_bonuses
    if av is not None and getattr(av, "has_any_bonus", False):
        hp_pool = int(av.apply_hp_bonus(hp_pool))
    btype = eff.get("type") or blade.get("type")
    max_hp = max(1, math.floor(hp_pool * passive_stat_multiplier(btype, "hp")))

    stat_mult = 1.0 if bey_level is not None else mastery_multiplier(profile, eff.get("name") or name)
    methods = {"attack": "apply_attack_bonus", "defense": "apply_defence_bonus",
               "stamina": "apply_stamina_bonus"}
    combat_stats: dict[str, int] = {}
    for stat in ("attack", "defense", "stamina"):
        raw = (float(base.get(stat, 0) or 0) + float(pdeltas.get(stat, 0) or 0)) * stat_mult
        if av is not None and getattr(av, "has_any_bonus", False):
            val = max(0, int(getattr(av, methods[stat])(raw)))
        else:
            val = max(0, int(raw))
        combat_stats[stat] = max(0, int(round(val * passive_stat_multiplier(btype, stat))))

    parts: list[str] = []
    if kind == "instance":
        parts = [str(p) for p in (calc_prof.get("equipped_parts") or []) if isinstance(p, str) and p]

    return {
        "name": str(eff.get("name") or blade.get("name") or name),
        "kind": kind,
        "rarity": str(eff.get("rarity") or blade.get("rarity") or "Common"),
        "type": str(btype or "Balance").title(),
        "spin": str(eff.get("spin_direction") or eff.get("spin") or blade.get("spin_direction") or blade.get("spin") or "").upper(),
        "level": int(lvl or 1),
        "max_hp": int(max_hp),
        "atk": combat_stats["attack"],
        "def_": combat_stats["defense"],
        "sta": combat_stats["stamina"],
        "spc": max(0, int((eff.get("stats") or {}).get("special", 0) or 0)),
        "parts": parts,
        "copy_grade": (copy_obj or {}).get("grade"),
        "copy_id": (copy_obj or {}).get("id") or (slot_entry.get("id") if is_copy else None),
        "fixed_level_blocked": fixed_level_blocked,
        "missing": False,
    }


def format_fighter_stats_line(info: dict) -> str:
    """Format a compact multi-line block showing type, tag, and key battle stats."""
    if info.get("missing"):
        return "⚠️ Could not load Beyblade data."

    r_em = RARITY_EMOJIS.get(info["rarity"], "⚪")
    t_em = TYPE_EMOJI_LOWER.get(info["type"].lower(), "⚖️")
    spin_txt = f" · `{info['spin']}-Spin`" if info.get("spin") else ""

    if info["kind"] == "copy":
        grade = info.get("copy_grade") or "?"
        cid = info.get("copy_id") or "?"
        tag = f"🧬 Boss Copy · **{grade}** (`#{cid}`)"
    elif info["kind"] == "custom":
        tag = f"✨ Custom · Lv.{info['level']}"
    else:
        tag = f"Lv.{info['level']}"

    lines = [
        f"{r_em} **{info['name']}** ({tag})",
        (
            f"{t_em} **{info['type']}**{spin_txt} · ❤️ **{info['max_hp']}** HP · "
            f"⚔️ `{info['atk']}` ATK · 🛡️ `{info['def_']}` DEF · 🌀 `{info['sta']}` STA · ✨ `{info['spc']}` SPC"
        ),
    ]
    if info.get("parts"):
        lines.append(f"⚙️ Parts: `{', '.join(info['parts'])}`")
    if info.get("fixed_level_blocked"):
        lines.append("⚠️ *Fixed Bey levels are unavailable for Boss Copies.*")
    return "\n".join(lines)


def build_vs_reveal_embed(
    p1: discord.Member,
    profile1: Optional[dict],
    entry1: dict,
    p2: discord.Member,
    profile2: Optional[dict],
    entry2: dict,
    *,
    ranked: bool = False,
    bey_level: Optional[int] = None,
    avatar_bonuses: Optional[dict[int, Any]] = None,
) -> discord.Embed:
    """Render the public simultaneous VS reveal embed before the 1v1 battle starts."""
    av_map = avatar_bonuses or {}
    info1 = resolve_slot_display(profile1, entry1, bey_level=bey_level, avatar_bonuses=av_map.get(p1.id))
    info2 = resolve_slot_display(profile2, entry2, bey_level=bey_level, avatar_bonuses=av_map.get(p2.id))

    r1 = RARITY_EMOJIS.get(info1["rarity"], "")
    r2 = RARITY_EMOJIS.get(info2["rarity"], "")
    title = f"{'🏅 RANKED — ' if ranked else '🔥 '}3… 2… 1… LET IT RIP!"
    description = (
        f"Both bladers are locked in! **1v1 Matchup Revealed:**\n\n"
        f"🔴 **{p1.display_name}**: {r1} **{info1['name']}**  ⚡**VS**⚡  "
        f"🔵 **{p2.display_name}**: {r2} **{info2['name']}**"
    )
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.gold() if ranked else rarity_colour(info1["rarity"]),
    )
    embed.add_field(name=f"🔴 {p1.display_name}", value=format_fighter_stats_line(info1), inline=True)
    embed.add_field(name=f"🔵 {p2.display_name}", value=format_fighter_stats_line(info2), inline=True)
    embed.set_footer(
        text=(
            "Ranked 1v1 · First to 3 points · Bench slots stay unused"
            if ranked
            else "Casual 1v1 · Any other equipped Deck slots remain on the bench"
        )
    )
    return embed


class ChallengeView(ui.View):
    """Accept / Decline view shown to the challenged player."""

    def __init__(self, challenger: discord.Member, opponent: discord.Member):
        super().__init__(timeout=30)
        self.challenger = challenger
        self.opponent   = opponent
        self.accepted   = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message(
                "⚠️ Only the challenged player can respond!", ephemeral=True
            )
            return False
        return True

    @ui.button(label="⚔ Honor Challenge", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.accepted = True
        self.stop()
        await interaction.response.defer()

    @ui.button(label="❌ Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: ui.Button) -> None:
        self.stop()
        await interaction.response.send_message(
            f"🚫 {self.opponent.display_name} declined the battle."
        )


class PrivateSlotPickView(ui.View):
    """Ephemeral equipped-slot Beyblade selector shown privately to one active player."""

    def __init__(
        self,
        parent_view: "BlindDeckPickView",
        owner: discord.Member,
        previews: list[tuple[int, dict, dict]],
    ) -> None:
        parent_timeout = getattr(parent_view, "timeout", None)
        view_timeout = (float(parent_timeout) + 30.0) if parent_timeout else None
        super().__init__(timeout=view_timeout)
        self.parent_view = parent_view
        self.owner = owner
        self.previews = previews
        self.buttons_by_slot: dict[int, ui.Button] = {}

        for slot_idx, entry, info in previews:
            blade_name = str(entry.get("name", "?"))
            label = f"Slot {slot_idx + 1}: {blade_name}"[:80]
            btn = ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                disabled=bool(info.get("fixed_level_blocked")),
                row=0,
            )
            btn.callback = self._make_slot_cb(slot_idx, blade_name, info)
            self.buttons_by_slot[slot_idx] = btn
            self.add_item(btn)

    def disable_all(self, *, selected_idx: Optional[int] = None) -> None:
        for idx, btn in self.buttons_by_slot.items():
            btn.disabled = True
            if selected_idx is not None and idx == selected_idx:
                btn.style = discord.ButtonStyle.success

    def _make_slot_cb(self, slot_idx: int, blade_name: str, info: dict):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.owner.id:
                await interaction.response.send_message(
                    "⚠️ This selection menu belongs to another player!",
                    ephemeral=True,
                )
                return

            if (
                self.parent_view.cancelled
                or self.parent_view.timed_out
                or (self.parent_view.is_finished() and self.owner.id not in self.parent_view.picks)
            ):
                self.disable_all()
                await self._respond_edit(
                    interaction,
                    content="⏱️ Selection timed out — this match was cancelled.",
                )
                self.stop()
                return

            if self.owner.id in self.parent_view.picks:
                existing_idx = self.parent_view.picks[self.owner.id]
                existing_name = str(
                    self.parent_view.entry_by_slot.get(self.owner.id, {})
                    .get(existing_idx, {})
                    .get("name", "?")
                )
                self.disable_all(selected_idx=existing_idx)
                await self._respond_edit(
                    interaction,
                    content=f"Locked in: **{existing_name}** ✅",
                )
                self.stop()
                return

            if info.get("fixed_level_blocked"):
                await interaction.response.send_message(
                    "❌ Fixed Bey levels aren't available with Boss Copies. Choose one of your other slots!",
                    ephemeral=True,
                )
                return

            done = self.parent_view.select_slot(self.owner.id, slot_idx)
            self.disable_all(selected_idx=slot_idx)
            self.stop()
            note = (
                f"Locked in: **{blade_name}** ✅"
                + (" — Both players ready, launching battle!" if done else " — Waiting for your opponent...")
            )
            await self._respond_edit(interaction, content=note)
            await self.parent_view.sync_public_message()

        return callback

    async def _respond_edit(self, interaction: discord.Interaction, *, content: str) -> None:
        try:
            await interaction.response.edit_message(content=content, view=self)
        except Exception:
            if not interaction.response.is_done():
                await interaction.response.send_message(content, ephemeral=True)


class BlindDeckPickView(ui.View):
    """Public readiness status view with an ephemeral equipped-slot blind picker for 1v1."""

    def __init__(
        self,
        players_and_slots: list[tuple[discord.Member, list[tuple[int, dict]]]],
        *,
        profiles: Optional[dict[int, dict]] = None,
        bey_level: Optional[int] = None,
        avatar_bonuses: Optional[dict[int, Any]] = None,
        timeout: float = BLIND_PICK_TIMEOUT,
    ) -> None:
        super().__init__(timeout=timeout)
        self._players_and_slots = [(m, list(slots)) for m, slots in players_and_slots]
        self.player_ids = {m.id for m, _ in self._players_and_slots}
        self.needed = set(self.player_ids)
        self.slots_by_user: dict[int, list[tuple[int, dict]]] = {
            m.id: list(slots) for m, slots in self._players_and_slots
        }
        self.entry_by_slot: dict[int, dict[int, dict]] = {
            m.id: dict(slots) for m, slots in self._players_and_slots
        }
        self.profiles: dict[int, dict] = dict(profiles or {})
        self.avatar_bonuses: dict[int, Any] = dict(avatar_bonuses or {})
        self.bey_level: Optional[int] = bey_level
        self.picks: dict[int, int] = {}
        self.timed_out: bool = False
        self.cancelled: bool = False
        self.completed: bool = False
        self.revealed: bool = False
        self.message: Optional[discord.Message] = None
        self._edit_lock = asyncio.Lock()
        self._final_ready_edited: bool = False
        self._timeout_edited: bool = False
        self._preview_cache: dict[int, list[tuple[int, dict, dict]]] = {}
        self._preview_locks = {uid: asyncio.Lock() for uid in self.player_ids}

    @property
    def is_ready(self) -> bool:
        """True only when every active player locked in and the match wasn't cancelled."""
        return not self.cancelled and self.needed.issubset(self.picks)

    def _slot_previews_for(self, user_id: int) -> list[tuple[int, dict, dict]]:
        profile = self.profiles.get(user_id)
        av = self.avatar_bonuses.get(user_id)
        out: list[tuple[int, dict, dict]] = []
        for slot_idx, entry in self.slots_by_user.get(user_id, []):
            info = resolve_slot_display(
                profile, entry, bey_level=self.bey_level, avatar_bonuses=av
            )
            out.append((slot_idx, entry, info))
        return out

    async def _previews_for(self, uid: int) -> list[tuple[int, dict, dict]]:
        """Resolve a fixed match snapshot once, without blocking the gateway."""
        async with self._preview_locks[uid]:
            if uid not in self._preview_cache:
                self._preview_cache[uid] = await asyncio.to_thread(self._slot_previews_for, uid)
            return self._preview_cache[uid]

    def build_embed(self) -> discord.Embed:
        """Render the public readiness status embed without leaking either player's pick."""
        if self.cancelled:
            return self.build_timeout_embed()

        all_ready = self.is_ready
        timeout_secs = int(self.timeout or BLIND_PICK_TIMEOUT)
        embed = discord.Embed(
            title=(
                "✅ Both Players Ready — Launching 1v1!"
                if all_ready
                else "🎯 1v1 Blind Pick — Choose Your Beyblade!"
            ),
            description=(
                "Both players have locked in! Revealing fighters..."
                if all_ready
                else (
                    "Click **Choose Beyblade** below to privately pick **1 Beyblade** from your equipped Deck.\n"
                    f"*Your choice stays hidden until both players are Ready ✅ ({timeout_secs}s timeout cancels the match).*"
                )
            ),
            color=discord.Color.green() if all_ready else discord.Color.blurple(),
        )
        for member, _slots in self._players_and_slots:
            status = "Ready ✅" if member.id in self.picks else "Choosing... ⏳"
            embed.add_field(name=member.display_name, value=status, inline=True)
        return embed

    def build_timeout_embed(self) -> discord.Embed:
        """Render the cancellation embed on selection timeout without revealing any locked pick."""
        missing = [m for m, _ in self._players_and_slots if m.id not in self.picks]
        missing_txt = " and ".join(m.mention for m in missing) if missing else "A player"
        timeout_secs = int(self.timeout or BLIND_PICK_TIMEOUT)
        embed = discord.Embed(
            title="⏱️ Match Cancelled — Selection Timed Out",
            description=(
                f"{missing_txt} failed to choose a Beyblade within **{timeout_secs}s**.\n"
                "The 1v1 match has been cancelled."
            ),
            color=discord.Color.red(),
        )
        for member, _slots in self._players_and_slots:
            status = "Ready ✅ *(choice kept private)*" if member.id in self.picks else "Timed out ❌"
            embed.add_field(name=member.display_name, value=status, inline=True)
        return embed

    def build_private_embed(self, member: discord.Member, *, previews=None) -> discord.Embed:
        """Render the private ephemeral embed listing equipped Deck slots and stats."""
        if previews is None:
            previews = self._slot_previews_for(member.id)
        bench_note = (
            "*Your other equipped Deck slots stay unused on the bench.*"
            if len(previews) > 1
            else "*Confirm your equipped Beyblade below to lock in.*"
        )
        embed = discord.Embed(
            title="🎯 Choose Your Fighter (Private)",
            description=(
                "Only you can see this message. Pick **1 Beyblade** from your equipped Deck.\n"
                f"{bench_note}"
            ),
            color=discord.Color.blurple(),
        )
        for slot_idx, _entry, info in previews:
            embed.add_field(
                name=f"Slot {slot_idx + 1}: {info['name']}",
                value=format_fighter_stats_line(info),
                inline=False,
            )
        timeout_secs = int(self.timeout or BLIND_PICK_TIMEOUT)
        embed.set_footer(text=f"Pick within {timeout_secs}s or the match cancels cleanly.")
        return embed

    def build_private_view(self, member: discord.Member, *, previews=None) -> PrivateSlotPickView:
        """Build private slot buttons from the same resolved stats as the embed."""
        if previews is None:
            previews = self._slot_previews_for(member.id)
        return PrivateSlotPickView(self, member, previews)

    @ui.button(label="Choose Beyblade", emoji="🎯", style=discord.ButtonStyle.primary)
    async def choose_beyblade(self, interaction: discord.Interaction, button: ui.Button) -> None:
        uid = interaction.user.id
        if uid not in self.player_ids:
            await interaction.response.send_message(
                "⚠️ Only the two active players in this match can choose a Beyblade!",
                ephemeral=True,
            )
            return

        if self.cancelled or self.timed_out:
            await interaction.response.send_message(
                "⏱️ Selection timed out — this match was cancelled.",
                ephemeral=True,
            )
            return

        if self.completed or self.is_ready:
            await interaction.response.send_message(
                "✅ Both players have already locked in! Launching the battle...",
                ephemeral=True,
            )
            return

        if uid in self.picks:
            picked_idx = self.picks[uid]
            picked_name = str(self.entry_by_slot.get(uid, {}).get(picked_idx, {}).get("name", "?"))
            await interaction.response.send_message(
                f"Locked in: **{picked_name}** ✅ (Waiting for your opponent...)",
                ephemeral=True,
            )
            return

        # Discord expires unacknowledged component interactions in ~3 seconds.
        # Resolving parts and stats for large inventories twice before the first
        # response caused 10062 (Unknown interaction) on the live Choose button.
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound as exc:
            if exc.code == 10062:
                log.warning("Blind pick interaction expired before acknowledgement; player=%s", uid)
                return
            raise

        try:
            previews = await self._previews_for(uid)
            # A second open/pick or the original match timer may have won the
            # race while the thread was resolving the stats.
            if self.cancelled or self.timed_out:
                await interaction.edit_original_response(content="⏱️ Selection timed out — this match was cancelled.")
                return
            if uid in self.picks:
                name = str(self.entry_by_slot[uid].get(self.picks[uid], {}).get("name", "?"))
                await interaction.edit_original_response(content=f"Locked in: **{name}** ✅")
                return
            private_embed = self.build_private_embed(interaction.user, previews=previews)
            private_view = self.build_private_view(interaction.user, previews=previews)
        except Exception:
            log.exception("Unable to prepare private blind pick for %s", uid)
            await interaction.edit_original_response(
                content="⚠️ Couldn't load your Beyblade choices. Try Choose Beyblade again before the timer ends.")
            return

        try:
            await interaction.edit_original_response(embed=private_embed, view=private_view)
        except discord.HTTPException:
            log.warning("Private blind pick original edit failed for %s; trying an ephemeral follow-up", uid)
            try:
                await interaction.followup.send(embed=private_embed, view=private_view, ephemeral=True)
            except discord.HTTPException:
                log.exception("Could not deliver private blind pick for %s", uid)

    def select_slot(self, user_id: int, slot_idx: int) -> bool:
        """Record a player's secret slot pick; returns True when all active players are Ready."""
        if self.cancelled or self.timed_out:
            return False
        valid = self.entry_by_slot.get(user_id, {})
        if slot_idx not in valid:
            return False
        if user_id in self.picks:
            return self.is_ready
        self.picks[user_id] = slot_idx
        if self.is_ready:
            self.completed = True
            self.stop()
        return self.is_ready

    async def sync_public_message(self) -> None:
        """Refresh the public status embed cleanly without leaking secret selections."""
        async with self._edit_lock:
            if self.message is None or self.cancelled or self.revealed:
                return
            done = self.is_ready
            try:
                await self.message.edit(
                    embed=self.build_embed(),
                    view=None if done else self,
                )
                if done:
                    self._final_ready_edited = True
            except Exception:
                pass

    async def mark_revealed(self) -> None:
        """Mark selection complete and ensure the public readiness embed has its button removed."""
        async with self._edit_lock:
            self.revealed = True
            if self.message is not None and not self.cancelled and not self._final_ready_edited:
                self._final_ready_edited = True
                try:
                    await self.message.edit(embed=self.build_embed(), view=None)
                except Exception:
                    pass

    async def mark_timed_out(self) -> None:
        """Cancel the match under _edit_lock and update the public embed once."""
        if not self.is_ready and not self.completed:
            self.timed_out = True
            self.cancelled = True
        async with self._edit_lock:
            if self.is_ready or self.completed or self.revealed:
                self.stop()
                return
            self.timed_out = True
            self.cancelled = True
            if self.message is not None and not self._timeout_edited:
                self._timeout_edited = True
                try:
                    await self.message.edit(embed=self.build_timeout_embed(), view=None)
                except Exception:
                    pass
            self.stop()

    async def on_timeout(self) -> None:
        """Cancel the match cleanly if either player fails to pick before timeout."""
        await self.mark_timed_out()
