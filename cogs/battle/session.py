"""
battle/session.py
-----------------
BattleSession: orchestrates one live battle between two Discord members.

Responsibilities:
  - Own the canonical HP dict
  - Coordinate StaminaManager, AbilityEngine, AttackManager, and TypeModifiers
  - Drive per-round resolution (move collection → damage → gauge → status)
  - Trigger battle-end rewards (XP, coins, rank)

NO ability primitives, stamina cost arithmetic, damage formulas, or
type modifier math belong here — those are fully delegated to the
appropriate sub-module.
"""

from __future__ import annotations

from utils.render_workers import render_battle_card as _render_worker

import asyncio
import copy
import logging
import math
import random
from typing import Optional, Any

import discord
from discord.ext import commands

from .constants import (
    BATTLE_TIMEOUT, SPECIAL_GAUGE_MAX,
    MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_SPECIAL, MOVE_CHARGE,
    MOVE_LABELS,
    COINS_WIN, COINS_LOSS,
    GAUGE_PER_CHARGE,
)
from cogs.abilities.type_system import TypeModifiers
from . import special_gate
from .attrition import AttritionSystem
from .stamina_manager import StaminaManager, STAMINA_MAX
from .stability_manager import StabilityManager
from cogs.abilities.ability_engine import AbilityEngine
from .attack_manager import AttackManager
from .defense_manager import DefenseManager
from .status_manager import StatusManager      # FIX #1/#3: Added import
from .chain_handler import ChainHandler        # FIX #1/#3: Added import

# `avatar_engine` is the SINGLETON, not the module — `cogs/avatar/__init__.py`
# rebinds the name. `NULL_BONUSES` is a module-level constant and has to be
# imported by name; reading it off the singleton is an AttributeError.
from cogs.avatar import avatar_engine, NULL_BONUSES
from utils import bey_levels as _BL

log = logging.getLogger(__name__)


def _bey_xp(profile: dict, blade: Optional[dict], won: bool) -> Optional[dict]:
    """Grant battle EXP to the blade that fought. Mutates `profile`.

    Skipped for an equipped boss copy: copies are fixed rolls and don't level.
    Never raises — a bad blade dict must not cost someone their match result.
    """
    try:
        if not blade or profile.get("active_copy"):
            return None
        name = blade.get("base_name") or blade.get("name")
        if not name:
            return None
        lo, hi = _BL.XP_BATTLE_WIN if won else _BL.XP_BATTLE_LOSS
        return _BL.award(profile, name, random.randint(lo, hi))
    except Exception:                                # noqa: BLE001
        return None


async def _level_hp_gain(user_id, blade: Optional[dict]) -> int:
    """Extra HP this bey has earned from its level.

    The implementation moved to `utils.loadout.level_hp_gain` so the CARD can
    print the same number this fight uses — `;info` was showing the clamped
    pool while the bey fought with the gain added, understating a level-100
    bey's HP by hundreds. This stays as the name the battle code already
    calls.
    """
    from utils.loadout import level_hp_gain
    return await level_hp_gain(user_id, blade)


async def _effective_special(user_id, blade: Optional[dict]) -> int:
    """This player's SPECIAL stat with level, parts and avatar folded in.

    Falls back to the blade's printed value, which makes resolve_special's
    scale exactly 1.0 — i.e. the Special behaves as it always has. A broken
    profile must never stop a battle starting.
    """
    printed = int(((blade or {}).get("stats") or {}).get("special", 0) or 0)
    try:
        from utils.loadout import effective_blade
        eff, _breakdown, _av = await effective_blade(int(user_id), blade=blade)
        return int((eff.get("stats") or {}).get("special", printed) or printed)
    except Exception:                                # noqa: BLE001
        return printed

from utils.database import (
    get_user, mutate_user, grant_xp,
    level_from_xp, xp_to_next_level, MAX_LEVEL,
    XP_WIN, XP_LOSS, get_stat_multiplier, level_up_payout,
)
from utils.embeds import rarity_colour, RARITY_EMOJIS, hp_bar, level_badge
from utils.hp_system import max_hp_for_blade, blade_hp_stat
# apply_win / apply_loss are no longer imported here: rank score is now moved
# only by utils.ranked, which owns the ranked-vs-casual decision. Two callers
# able to change the same score is how a casual battle would leak onto the
# ladder again.
from utils.ranks import tier_for_score, rank_score_for, WIN_SCORE, LOSS_SCORE



# ── Per-round move selection panel ───────────────────────────────────────────

class _CorruptionAwakenView(discord.ui.View):
    """Interactive yield prompt for Prime Whisper's Corruption Dark Mode awakening."""
    def __init__(self, target_player) -> None:
        super().__init__(timeout=15.0)
        self.target_player = target_player
        self.chosen: Optional[bool] = None

    @discord.ui.button(label="Awaken Dark Mode", style=discord.ButtonStyle.danger, emoji="⚡")
    async def btn_awaken(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != getattr(self.target_player, "id", None):
            await interaction.response.send_message("❌ This choice is not yours to make!", ephemeral=True)
            return
        self.chosen = True
        self.stop()
        await interaction.response.send_message("⚡ **Prime Whisper unleashes its forbidden Dark Mode!**", ephemeral=True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.secondary)
    async def btn_decline(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != getattr(self.target_player, "id", None):
            await interaction.response.send_message("❌ This choice is not yours to make!", ephemeral=True)
            return
        self.chosen = False
        self.stop()
        await interaction.response.send_message("Prime Whisper suppresses the dark energy.", ephemeral=True)

    async def on_timeout(self) -> None:
        self.chosen = False
        self.stop()


class _InChannelControlPanel(discord.ui.View):
    """Control panel posted each round. Displays the five combat moves
    along with Blader Skill and Bit Beast Skill activation controls."""

    def __init__(self, session: "BattleSession") -> None:
        super().__init__(timeout=None if getattr(session, "_org_raid", None) is not None else BATTLE_TIMEOUT)
        self.session = session
        if not getattr(session, "story_match", None):
            self.remove_item(self.btn_forfeit)
        og = getattr(session, "skills_manager", None) or getattr(session, "original_generation", None)
        if not getattr(session, "avatars_enabled", True) or not og or not og.states:
            self.remove_item(self.btn_blader_skill)
            self.remove_item(self.btn_bit_beast_skill)
        from . import corruption
        btn_state = corruption.active_button_for(session)
        if btn_state is None:
            self.remove_item(self.btn_corruption)
        elif btn_state[1] == "mixed":
            self.btn_corruption.label = "⚡ Corruption"
        elif btn_state[1] == "stage2":
            self.btn_corruption.label = "🌑 Corruption Boost"
        else:
            self.btn_corruption.label = (
                "⚡ " + corruption._display(session, btn_state[0])
                if corruption.is_legacy(session, btn_state[0]) else "🌑 Corruption"
            )
        from . import wolborg
        if wolborg.awaken_button_owner(session) is None:
            self.remove_item(self.btn_wolborg_awaken)

    @discord.ui.button(label="Blader Skill", emoji="👤", style=discord.ButtonStyle.primary, row=1)
    async def btn_blader_skill(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from .skill_views import BladerSkillPicker
        key = str(interaction.user.id)
        if not self.session.is_player(interaction.user):
            await interaction.response.send_message("❌ You are not in this battle!", ephemeral=True)
            return
        raid = getattr(self.session, "_org_raid", None)
        if raid is not None and not raid.can_choose(self.session, key):
            await interaction.response.send_message("Choose skills before locking your raid move.", ephemeral=True)
            return
        sm = getattr(self.session, "skills_manager", None) or getattr(self.session, "original_generation", None)
        if not sm:
            await interaction.response.send_message("⚠️ Skill system not initialized.", ephemeral=True)
            return
        energy = sm.get_blader_energy(key)
        win = sm.effect(key, "blader_skill_window")
        active_note = ""
        if win and win.get("skill_name"):
            left = max(1, int(win.get("until", self.session.round)) - self.session.round + 1)
            active_note = (
                f"\n⏳ Active: **{win['skill_name']}** ({left}r left — wait for it to end to reuse it, or pick another skill)"
            )
        await interaction.response.send_message(
            content=f"👤 **Blader Energy**: **{energy}/100⚡**{active_note}\nChoose a Blader skill to activate for this round:",
            view=BladerSkillPicker(self.session, key),
            ephemeral=True,
        )

    @discord.ui.button(label="Bit Beast Skill", emoji="🐉", style=discord.ButtonStyle.primary, row=1)
    async def btn_bit_beast_skill(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from .skill_views import BitBeastSkillPicker
        key = str(interaction.user.id)
        if not self.session.is_player(interaction.user):
            await interaction.response.send_message("❌ You are not in this battle!", ephemeral=True)
            return
        raid = getattr(self.session, "_org_raid", None)
        if raid is not None and not raid.can_choose(self.session, key):
            await interaction.response.send_message("Choose skills before locking your raid move.", ephemeral=True)
            return
        sm = getattr(self.session, "skills_manager", None) or getattr(self.session, "original_generation", None)
        if not sm:
            await interaction.response.send_message("⚠️ Skill system not initialized.", ephemeral=True)
            return
        energy = sm.get_bit_beast_energy(key)
        blocks = min(5, round(5 * energy / 100))
        bar = "▰" * blocks + "▱" * (5 - blocks)
        await interaction.response.send_message(
            content=f"🐉 **Bit Beast Energy**: **{energy}/100⚡** `[{bar}]` (+15/turn)\nChoose a Bit Beast skill to activate for this round:",
            view=BitBeastSkillPicker(self.session, key),
            ephemeral=True,
        )

    def _special_block(self, user_id: str) -> Optional[str]:
        """Why this player's Special is unavailable, or None if it is ready.

        A sentence rather than a bool: a blade can now be locked out by a
        second resource of its own (Kirindael's Purifier Charge), and "the
        button did nothing" is not something a player can act on.
        """
        # gauge_max deliberately omitted: special_gate reads this blade's own
        # cost, so a blade with a cheaper Special is not greyed out at 149.
        return special_gate.blocked_reason(
            self.session, user_id, self.session.blades.get(user_id),
            self.session.stamina_manager.gauge.get(user_id, 0))

    def _special_disabled(self, user_id: str) -> bool:
        """Return True if the Special cannot be used by this player."""
        return self._special_block(user_id) is not None

    async def _handle(self, interaction: discord.Interaction, move: str) -> None:
        if not self.session.is_player(interaction.user):
            await interaction.response.send_message(
                "❌ You are not in this battle!", ephemeral=True
            )
            return
        if self.session.finished or self.session._current_view is not self:
            await interaction.response.send_message(
                "This battle panel is no longer active.", ephemeral=True)
            return
        await self.session.submit_move(interaction, interaction.user, move)

    @discord.ui.button(label="Forfeit", emoji="🏳️", style=discord.ButtonStyle.danger, row=1)
    async def btn_forfeit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        session = self.session
        match = getattr(session, "story_match", None)
        if not match or interaction.user.id != match.player.id:
            return await interaction.response.send_message(
                "Only the Story player can forfeit this match.", ephemeral=True)
        await interaction.response.defer()
        # Wait for an in-flight exchange before changing its result.
        async with session._resolve_lock:
            if session.finished or session._current_view is not self:
                return await interaction.followup.send(
                    "This battle panel is no longer active.", ephemeral=True)
            match.forfeited = True
            session.corruption_forfeit = True
            session.hp[str(interaction.user.id)] = 0
            await session._end_battle()

    @discord.ui.button(label="⚔️ Attack", style=discord.ButtonStyle.danger, row=0)
    async def btn_attack(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, MOVE_ATTACK)

    @discord.ui.button(label="🛡️ Defense", style=discord.ButtonStyle.primary, row=0)
    async def btn_defense(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        if self.session.defense_locked_turns.get(uid, 0) > 0:
            await interaction.response.send_message("🛡️ **Defense is broken!** You cannot use Defense this turn.", ephemeral=True)
            return
        await self._handle(interaction, MOVE_DEFENSE)

    @discord.ui.button(label="⚡ Stamina", style=discord.ButtonStyle.success, row=0)
    async def btn_stamina(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, MOVE_STAMINA)

    @discord.ui.button(label="🔋 Charge", style=discord.ButtonStyle.secondary, row=1)
    async def btn_charge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._handle(interaction, MOVE_CHARGE)

    @discord.ui.button(label="🌟 SPECIAL", style=discord.ButtonStyle.secondary, row=1)
    async def btn_special(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        uid = str(interaction.user.id)
        block = self._special_block(uid)
        if block is not None:
            await interaction.response.send_message(block, ephemeral=True)
            return
        await self._handle(interaction, MOVE_SPECIAL)

    @discord.ui.button(label="⚡ Storm Spriggan CS", style=discord.ButtonStyle.danger, row=2)
    async def btn_corruption(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from . import corruption
        uid = str(interaction.user.id)
        if (
            not self.session.is_player(interaction.user)
            or self.session.finished
            or self.session._current_view is not self
            or (not corruption.state_for(self.session, uid) or
                (corruption.is_legacy(self.session, uid) and not corruption.has_corruption_access(interaction.user.id)))
        ):
            # Zero-response stealth gating: silently acknowledge without leaking anything.
            await interaction.response.defer()
            return
        await interaction.response.defer(ephemeral=True)
        async with self.session._resolve_lock:
            raid = getattr(self.session, "_org_raid", None)
            if raid is not None and not raid.can_choose(self.session, uid):
                return
            if self.session.finished or self.session._current_view is not self:
                return
            if corruption.can_activate_stage1(self.session, uid):
                try:
                    ok, log_line, embed = await corruption.activate_stage1_live(self.session, uid)
                except Exception:
                    log.exception("Could not persist Corruption awakening")
                    await interaction.followup.send(
                        "Corruption could not stabilize. Please try again.", ephemeral=True)
                    return
            elif corruption.can_activate_stage2(self.session, uid):
                ok, log_line, embed = corruption.activate_stage2(self.session, uid)
            else:
                return
            if not ok:
                return
            try:
                await interaction.followup.send(log_line, ephemeral=True)
            except Exception:
                log.warning("Could not acknowledge Corruption activation", exc_info=True)
            if embed is not None and getattr(self.session, "channel", None):
                await self.session._send_battle_notice(embed=embed)

            # Do not stop the old, working controls before Discord accepts
            # their replacement. A failed attachment edit used to leave a
            # stopped view on screen and an unpublished view in the session.
            refreshed = _InChannelControlPanel(self.session)
            try:
                card = await self.session._battle_card_file()
                if card and self.session.panel_msg is not None:
                    p_embed = discord.Embed(
                        title=f"⚔️ ROUND {self.session.round} — Choose your move!",
                        color=discord.Color.dark_embed(),
                    )
                    p_embed.set_image(url="attachment://battle.jpg")
                    await self.session.panel_msg.edit(embed=p_embed, attachments=[card], view=refreshed)
                elif self.session.panel_msg is not None:
                    await self.session.panel_msg.edit(embed=self.session._status_embed(), view=refreshed)
                else:
                    self.session.panel_msg = await self.session.channel.send(
                        embed=self.session._status_embed(), view=refreshed)
            except Exception:
                log.warning("Corruption panel edit failed; posting text controls", exc_info=True)
                try:
                    self.session.panel_msg = await self.session.channel.send(
                        embed=self.session._status_embed(), view=refreshed)
                except Exception:
                    refreshed.stop()
                    log.exception("Corruption panel replacement failed; retaining original controls")
                    return
            self.session._current_view = refreshed
            self.stop()

    @discord.ui.button(
        label="Awaken: Absolute Zero (4/4)",
        emoji="❄️",
        style=discord.ButtonStyle.blurple,
        custom_id="wolborg_awaken_absolute_zero",
        row=2,
    )
    async def btn_wolborg_awaken(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from . import wolborg
        uid = str(interaction.user.id)
        if not self.session.is_player(interaction.user) or not wolborg.owned(self.session, uid):
            await interaction.response.send_message(
                "❌ Only the active **Wolborg** owner can use **Awaken: Absolute Zero**.",
                ephemeral=True,
            )
            return
        if self.session.finished or self.session._current_view is not self:
            await interaction.response.send_message(
                "This battle panel is no longer active.",
                ephemeral=True,
            )
            return
        async with self.session._resolve_lock:
            raid = getattr(self.session, "_org_raid", None)
            if raid is not None and not raid.can_choose(self.session, uid):
                await interaction.response.send_message("Choose awakening before locking your raid move.", ephemeral=True)
                return
            if self.session.finished or self.session._current_view is not self:
                await interaction.response.send_message(
                    "This battle panel is no longer active.",
                    ephemeral=True,
                )
                return
            if not wolborg.can_awaken(self.session, uid):
                await interaction.response.send_message(
                    "❌ Cannot awaken right now (already awakened, knocked out, 0 STA, or stacks < 4).",
                    ephemeral=True,
                )
                return
            ok, msg = wolborg.awaken(self.session, uid)
            if not ok:
                await interaction.response.send_message(msg, ephemeral=True)
                return
            button.disabled = True
            await interaction.response.send_message(msg, ephemeral=False)
            try:
                if self.session.panel_msg is not None:
                    await self.session.panel_msg.edit(view=self)
            except Exception:
                pass

    async def on_timeout(self) -> None:
        """Called by discord.py when the view timer expires (BATTLE_TIMEOUT seconds).

        Find which player(s) haven't submitted a move and force-forfeit them so
        the battle ends cleanly instead of hanging forever.
        """
        session = self.session
        if getattr(session, "_org_raid", None) is not None:
            return  # the shared round timer owns raid cancellation
        # A replaced Corruption/round view can time out while the new view is
        # being published. Only the CURRENT view may resolve or forfeit.
        async with session._resolve_lock:
            if session.finished or session._current_view is not self:
                return
            ctrl = getattr(session, "npc_controller", None)
            reactive = getattr(ctrl, "reacts_to_committed_move", False) is True
            if reactive:
                # A reactive NPC deliberately has no move until the human
                # commits. Never count it as a disconnected human.
                await session._prime_npc_move()
            missing = [p for p in session.players if session.moves.get(str(p.id)) is None
                       and not (reactive and str(p.id) == str(ctrl.key))]
            if not missing:
                if all(v is not None for v in session.moves.values()):
                    await session._resolve_round_inner()
                return
            session.corruption_forfeit = True
            for player in missing:
                session.hp[str(player.id)] = 0
            names = " & ".join(p.display_name for p in missing)
            await session._send_battle_notice(
                f"⏱️ **Time's up!** {names} didn't choose a move in time — they forfeit the round!")
            await session._end_battle()


# ── Win streak bonus table ─────────────────────────────────────────────────────
# 3 wins → +100, 5 → +250, 10 → +600, then every 5 wins after 10 → +600 again.
_STREAK_BONUSES = {3: 100, 5: 250, 10: 600}


def _streak_bonus(streak: int) -> int:
    if streak in _STREAK_BONUSES:
        return _STREAK_BONUSES[streak]
    if streak > 10 and streak % 5 == 0:
        return 600
    return 0


class BattleSession:
    @classmethod
    async def create(
        cls,
        bot:     commands.Bot,
        channel: discord.TextChannel,
        p1:      discord.Member,
        p2:      discord.Member,
        blade1:  dict,
        blade2:  dict,
        ranked:  bool = False,
        npc_controller=None,
        payout:  bool = True,
        spend_energy: Optional[bool] = None,
        victory_points: Optional[dict] = None,
        bey_level: Optional[int] = None,
        avatars_enabled: bool = True,
        profiles: Optional[dict[str, dict]] = None,
    ) -> "BattleSession":
        """Async factory — the only correct way to build a BattleSession now.

        `__init__` cannot `await` (Python has no `async def __init__`), and it
        needs several profile-backed values — the player's profile, levelled
        HP gain, avatar id/bonuses, blade mastery multiplier, and effective
        Special stat — all of which now go through `utils.database.get_user`
        and friends, which are `async def` (BUG-02: they hop to a worker
        thread so a MySQL round-trip never blocks the event loop). This
        method resolves all of that up front, once per real (non-NPC) player,
        then hands the result to the plain, fully-synchronous `__init__` as
        `_prefetch` — every `self._xxx_for(player_id)` helper below reads
        from that cache instead of calling the database directly.

        Every construction site in the codebase must call
        `await BattleSession.create(...)` instead of `BattleSession(...)`.
        """
        if bey_level is not None and (isinstance(bey_level, bool) or not isinstance(bey_level, int) or not 1 <= bey_level <= 100):
            raise ValueError("Bey level must be between 1 and 100.")
        def _is_npc(pid) -> bool:
            return npc_controller is not None and str(pid) == str(getattr(npc_controller, "key", ""))

        _spend_energy = bool(ranked if spend_energy is None else spend_energy)

        from utils.database import get_user
        from cogs.avatar import avatar_engine as _AE

        prefetch: dict[str, dict] = {}
        blade1, blade2 = copy.deepcopy(blade1), copy.deepcopy(blade2)
        for pid, blade in ((p1.id, blade1), (p2.id, blade2)):
            key = str(pid)
            if _is_npc(pid):
                continue

            db_profile   = await get_user(pid)
            slot_source  = (profiles or {}).get(key)
            # get_user returns a detached profile. Reuse it for read-only
            # loadout calculations instead of duplicating thousands of parts.
            profile = db_profile
            calc_profile = (await asyncio.to_thread(copy.deepcopy, slot_source)
                            if isinstance(slot_source, dict) else profile)
            if bey_level is not None:
                if calc_profile.get('active_copy'):
                    raise ValueError('Fixed Bey levels are unavailable for boss copies.')
                # Match-only snapshot; never overwrite owned XP or progression.
                xp_override = _BL.xp_for_level(bey_level)
                for _target_prof in (calc_profile, profile):
                    entry = _target_prof.setdefault('bey_progress', {}).setdefault(blade['name'], {})
                    entry['xp'] = xp_override
            # Resolve HP, Special and equipment from the slot-scoped snapshot.
            from utils.loadout import effective_blade, part_bonuses, mastery_multiplier
            effective, breakdown, _ = await effective_blade(pid, profile=calc_profile, blade=blade, include_avatar=False,
                                                           include_parts=not bool(calc_profile.get("active_copy")))
            hp_bd = breakdown.get("hp") or {}
            hp_gain = int(hp_bd.get('level', 0)) + int(hp_bd.get('parts', 0))
            if bey_level is not None:
                from utils.loadout import bey_level_and_stats
                _, normalized = bey_level_and_stats(calc_profile, blade)
                for stat in ('attack', 'defense', 'stamina'):
                    blade.setdefault('stats', {})[stat] = normalized.get(stat, 0)
                blade['level'] = bey_level
            if effective.get("component_snapshot"):
                blade["component_snapshot"] = effective["component_snapshot"]
            # Mastery is earned progression, not a fixed tournament Bey level.
            # Only authenticate against the actual player's profile.
            from utils.mastery_special import resolve as resolve_mastery_special
            mastered = resolve_mastery_special(profile, blade)
            if mastered is not blade:
                blade["special_move"] = mastered["special_move"]

            avatar_id = profile.get("equipped_avatar") if avatars_enabled else None
            avatar    = _AE.get_avatar(avatar_id or "") if avatar_id else None
            if avatar:
                from cogs.avatar.avatar_scaling import scaled_card
                avatar = scaled_card(profile, avatar)

            bb_id = profile.get("equipped_bit_beast") if avatars_enabled else None
            bb_card = _AE.get_avatar(bb_id or "") if bb_id else None
            if bb_card:
                from cogs.avatar.avatar_scaling import scaled_card
                bb_card = scaled_card(profile, bb_card)
            stat_mult = mastery_multiplier(profile, blade.get("name")) if bey_level is None else 1.0

            # PvP and Story activate Blader skills strictly in-battle via
            # BattleSkillManager rather than committing a pre-selected skill
            # before the fight begins.
            skill_commit: dict = {}

            # Snapshot battle-start bonuses with slot=0 (permanent card/level/star
            # stats only — no Blader skill bonuses until activated in battle).
            bonuses = await _AE.get_battle_bonuses(pid, slot=0, profile=profile) if avatars_enabled else NULL_BONUSES
            eff_spec = int(effective.get("stats", {}).get("special", 0))
            # Only level/parts scale the authored Special stat here. Avatar
            # damage bonuses are applied before hit mitigation by AttackManager.
            # Folding them into this stat too multiplies them a second time.

            prefetch[key] = {
                "profile":           profile,
                "hp_gain":           hp_gain,
                "hp_pool":           max_hp_for_blade(effective),
                "avatar_id":         avatar_id,
                "avatar_card":       avatar or {},
                "bit_beast_id":      bb_id,
                "bit_beast_card":    bb_card or {},
                "bonuses":           bonuses,
                "stat_mult":         stat_mult,
                "effective_special": eff_spec,
                "skill_commit":      skill_commit,
                "part_deltas":       await asyncio.to_thread(part_bonuses, calc_profile, blade) if not calc_profile.get("active_copy") else {},
            }

        return cls(
            bot, channel, p1, p2, blade1, blade2,
            ranked=ranked, npc_controller=npc_controller, payout=payout,
            spend_energy=spend_energy, victory_points=victory_points,
            avatars_enabled=avatars_enabled,
            _prefetch=prefetch,
        )

    def __init__(
        self,
        bot:     commands.Bot,
        channel: discord.TextChannel,
        p1:      discord.Member,
        p2:      discord.Member,
        blade1:  dict,
        blade2:  dict,
        ranked:  bool = False,
        npc_controller=None,
        payout:  bool = True,
        spend_energy: Optional[bool] = None,
        victory_points: Optional[dict] = None,
        _prefetch: Optional[dict] = None,
        avatars_enabled: bool = True,
    ):
        self.avatars_enabled = bool(avatars_enabled)
        # Populated by `create()` (the async factory) with every real
        # player's profile-backed data, keyed by str(player_id). Empty for a
        # direct `BattleSession(...)` call — which now only works when both
        # players are NPCs (nothing to prefetch), and is otherwise a bug.
        # Every `self._xxx_for(player_id)` helper below reads from this
        # instead of calling the (now async) database layer directly.
        self._prefetch: dict[str, dict] = _prefetch or {}
        # ── PvE hooks (Story Mode) ────────────────────────────────────────────
        # Three optional parameters, all defaulting to exactly what every
        # existing caller already gets. They exist so Story Mode can run a real
        # PvP battle against an NPC instead of maintaining a second combat
        # engine — see `cogs/story/`.
        #
        # `npc_controller`  an object with `.key` and `async choose(session)`.
        #                   Asked for a move whenever a round opens; the answer
        #                   goes straight into `self.moves`, which is all
        #                   `submit_move` does for a human too. Nothing else in
        #                   this class needs a Discord user — only `.id` and
        #                   `.display_name` are ever read.
        # `payout`          False skips the whole `_end_battle` payout: coins,
        #                   trainer XP, bey XP, the win/loss counters and the
        #                   `beycord_battle_*` dispatch. Without it an NPC id
        #                   would be handed a profile row and a win, and the
        #                   human would collect PvP battle pay on top of the
        #                   Story reward.
        # `spend_energy`    Defaults to `ranked`, so no existing caller changes.
        #                   Story passes True with ranked=False: avatar skill
        #                   energy is really spent without the ranked ladder
        #                   moving.
        self.npc_controller = npc_controller
        self.payout = bool(payout)
        self.defer_landed_hit_effects = False
        self.spend_energy = bool(ranked if spend_energy is None else spend_energy)

        self.bot     = bot
        self.channel = channel
        self.players = [p1, p2]
        self.blades  = {str(p1.id): copy.deepcopy(blade1), str(p2.id): copy.deepcopy(blade2)}
        # Defaults to False so every existing caller — tournament matches
        # included — keeps producing casual results until it opts in. A ladder
        # that counted friendly matches would let two players trade wins to
        # farm rank score, and a win rate including practice games measures
        # nothing.
        self.ranked  = bool(ranked)

        # ── Per-blade HP pools ────────────────────────────────────────────────
        # Convert the resolved HP stat (including level and parts) at 15:1,
        # then apply avatar HP boosts and existing type passives.
        # Every % threshold / heal / damage number downstream stays valid
        # because only the pool size changes.
        # Every profile read below is routed around the NPC. `get_user` on an
        # unknown id CREATES AND PERSISTS a row (`database.py:327-330`), so a
        # single unguarded read would put a junk player in the registry — and
        # then in the population count, the funnel and the audit reports.
        self.hp = {
            str(p1.id): self._hp_pool(p1.id, blade1),
            str(p2.id): self._hp_pool(p2.id, blade2),
        }
        # Insurance alias: any code that reads session.max_hp (e.g. win_system)
        # resolves to a real number instead of raising AttributeError. Prefer
        # max_hp_per_player — this is only the fallback.
        self.max_hp  = max(self.hp.values())

        # ── Avatar skill commitment (BEFORE bonuses are read) ─────────────────
        # Charging energy has to happen first: get_battle_bonuses resolves the
        # ACTIVE skill from the lock this writes, so reading bonuses first
        # would hand out last battle's pick. Casual play refills the pool here;
        # a ranked round spends from the match-long budget and does not.
        self.skill_commit: dict[str, dict] = {
            str(p1.id): self._commit_skill(p1.id),
            str(p2.id): self._commit_skill(p2.id),
        }

        # ── Avatar bonuses (loaded once at battle start) ──────────────────────
        # Stored on session so AbilityEngine and other managers can read them.
        self.avatar_bonuses: dict[str, Any] = {
            str(p1.id): self._bonuses_for(p1.id),
            str(p2.id): self._bonuses_for(p2.id),
        }
        # The card each side is wearing, and which of its skills is live.
        # `AbilityEngine._avatar_rules_for` reads both: avatar skills are
        # written in the same rules DSL blades use, so they fire through the
        # same triggers instead of through a second engine.
        #
        # The slot is what separates a player from a League opponent. A player
        # paid energy for exactly one skill and gets that one; an opponent has
        # no energy pool, so `None` means all three of its skills are live.
        self.avatar_cards: dict[str, dict] = {
            str(p1.id): self._avatar_card_for(p1.id),
            str(p2.id): self._avatar_card_for(p2.id),
        }
        self.bit_beast_cards: dict[str, dict] = {
            str(p1.id): self._bit_beast_card_for(p1.id),
            str(p2.id): self._bit_beast_card_for(p2.id),
        }
        self.avatar_skill_slots: dict[str, Optional[int]] = {
            str(p1.id): (None if self._is_npc(p1.id) else 0),
            str(p2.id): (None if self._is_npc(p2.id) else 0),
        }
        # Apply avatar HP bonuses on top of the blade's own pool
        for _pid, _bonuses in self.avatar_bonuses.items():
            if _bonuses.has_any_bonus:
                self.hp[_pid] = int(_bonuses.apply_hp_bonus(self.hp[_pid]))
        # max_hp per-player so HP bars scale correctly
        self.max_hp_per_player: dict[str, int] = dict(self.hp)

        # ── Parts stat deltas (loaded once at battle start) ───────────────────
        # Each player's equipped parts contribute flat stat bonuses/penalties that
        # apply to every round alongside ability buffs and the level multiplier.
        self.part_deltas: dict[str, dict[str, int]] = {
            str(p1.id): copy.deepcopy(self._prefetch.get(str(p1.id), {}).get("part_deltas", {})),
            str(p2.id): copy.deepcopy(self._prefetch.get(str(p2.id), {}).get("part_deltas", {})),
        }

        # ── Battle-start effective stats (base + parts + avatar + level mult) ─
        # StaminaManager needs MODIFIED stats (not raw base) so starting
        # stamina, stamina heal, and spin-finish scale with the player's real
        # boosted stats. Mirrors _effective_stats but without round buffs
        # (buffs are always 0 at battle start).
        def _start_stats(pid: str, blade: dict) -> dict:
            base = dict(blade.get("stats", {}))
            try:
                mult = self._stat_mult_for(pid)
            except Exception:
                mult = 1.0
            pd  = self.part_deltas.get(pid, {})
            raw = {
                s: (base.get(s, 0) + pd.get(s, 0)) * mult
                for s in ("attack", "defense", "stamina")
            }
            av = self.avatar_bonuses.get(pid)
            # Floor at 0 — part penalties can push a stat negative, which
            # breaks stamina/counter/crit math downstream.
            if av and av.has_any_bonus:
                return {
                    "attack":  max(0, int(av.apply_attack_bonus(raw["attack"]))),
                    "defense": max(0, int(av.apply_defence_bonus(raw["defense"]))),
                    "stamina": max(0, int(av.apply_stamina_bonus(raw["stamina"]))),
                }
            return {k: max(0, int(v)) for k, v in raw.items()}

        self.battle_stats: dict[str, dict[str, int]] = {
            str(p1.id): _start_stats(str(p1.id), blade1),
            str(p2.id): _start_stats(str(p2.id), blade2),
        }

        from .type_gimmicks import TypeGimmickEngine, passive_stat_multiplier
        self.type_gimmicks = TypeGimmickEngine({k: b.get("type") for k, b in self.blades.items()}, blades=self.blades)
        self.base_stats = copy.deepcopy(self.battle_stats)
        for key, stats in self.battle_stats.items():
            for stat in stats:
                stats[stat] *= passive_stat_multiplier(self.blades[key].get("type"), stat)
            self.hp[key] = math.floor(self.hp[key] * passive_stat_multiplier(self.blades[key].get("type"), "hp"))
            self.max_hp_per_player[key] = self.hp[key]
        self.base_max_hp = dict(self.max_hp_per_player)
        self.max_hp = max(self.max_hp_per_player.values())
        self._morph_hp_factor = {key: 1.0 for key in self.hp}

        # ── Effective SPECIAL stat (levelled + parts + avatar) ────────────────
        # Resolved once at battle start and handed to damage_rules.resolve_special
        # so a Special scales with the bey's level instead of being the flat
        # number printed in beyblades.json. Read through loadout.effective_blade
        # because that is the only place bey levels are folded in — the stats on
        # `self.blades` are the printed ones.
        #
        # Not part of battle_stats/_effective_stats: those are recomputed every
        # round for the attack/defence/stamina exchange, and a Special's scale
        # has no per-round buff to track.
        # An NPC takes the printed value straight off the blade it was handed.
        # That blade is ALREADY levelled by the League before the session is
        # built, so the number is right — and `_effective_special` would go to
        # `effective_blade`, which reads a profile and would create one.
        def _special_for(p, b) -> int:
            printed = int((b.get("stats") or {}).get("special", 0) or 0)
            if self._is_npc(p):
                return printed
            # Resolved in `create()` — see `_prefetch`'s docstring on
            # `__init__`. `_effective_special` is `async def` now.
            return int(self._prefetch.get(str(p), {})
                       .get("effective_special", printed) or printed)

        self.special_stats: dict[str, int] = {
            str(p): _special_for(p, b)
            for p, b in ((p1.id, blade1), (p2.id, blade2))
        }

        # Each player's BEY level, for abilities that awaken at a level
        # (`bey_level_at_least`). Resolved once here from the same
        # utils.bey_levels lookup effective_blade uses, rather than re-read
        # per condition check — a rule can fire many times a round.
        self.bey_levels: dict[str, int] = {}
        for _p, _b in ((p1, blade1), (p2, blade2)):
            try:
                from utils import bey_levels as _BL
                if self._is_npc(_p.id):
                    # The League fields its opponents at a fixed level.
                    self.bey_levels[str(_p.id)] = int(
                        getattr(self.npc_controller, "level", 1) or 1)
                    continue
                _entry = (((self._prefetch.get(str(_p.id), {}).get("profile") or {}).get("bey_progress") or {})
                          .get(str(_b.get("name"))) or {})
                self.bey_levels[str(_p.id)] = _BL.level_from_xp(_entry.get("xp", 0))
            except Exception:                            # noqa: BLE001
                self.bey_levels[str(_p.id)] = 1

        # ── Sub-module initialisation ─────────────────────────────────────────
        self.stamina_manager = StaminaManager(self.blades, effective_stats=self.battle_stats)
        self.stamina_manager.avatar_bonuses = self.avatar_bonuses
        self.type_mods: dict[str, TypeModifiers] = {
            str(p1.id): TypeModifiers(blade1, stats=self.battle_stats[str(p1.id)]),
            str(p2.id): TypeModifiers(blade2, stats=self.battle_stats[str(p2.id)]),
        }
        self.stability_manager = StabilityManager(self.blades, self.type_mods,
                                                    self.avatar_bonuses)

        self.status = StatusManager(self)          # FIX #1/#3: Initialize StatusManager
        self.chain_handler = ChainHandler(self)    # FIX #1/#3: Initialize ChainHandler
        self.ability = AbilityEngine(self)
        self.stability_manager.ability_engine = self.ability
        self.attack_manager  = AttackManager(self)
        self.defense_manager = DefenseManager(self)

        from .battle_skills import BattleSkillManager
        self.skills_manager = BattleSkillManager(self)
        self.original_generation = self.skills_manager
        self.stamina_manager.original_generation = self.skills_manager
        self.stability_manager.original_generation = self.skills_manager

        # ── Battle-start setup (initial_shield, initial_defense_buff, etc.) ──
        # Must run AFTER AbilityEngine is constructed so grant_shield / _add_buf
        # have a valid engine to write into.
        _setup_log: list[str] = []
        for _key, _blade in self.blades.items():
            _setup_log.extend(self.ability.setup(_key, _blade))
        self._setup_log = _setup_log   # stored so run() can announce them

        # ── Convenience aliases (keep existing attribute names working) ───────
        # stamina is read/written by AbilityEngine via session.stamina_manager.stamina
        # but many log paths use self.stamina[key] — expose it as a property alias.

        self.stat_mult: dict[str, float] = {
            str(p1.id): self._stat_mult_for(p1.id),
            str(p2.id): self._stat_mult_for(p2.id),
        }

        self.moves:      dict[str, Optional[str]] = {str(p1.id): None, str(p2.id): None}
        self.round:    int  = 1
        self.atk_vs_def_streak: dict[tuple[str, str], int] = {}
        self.defense_locked_turns: dict[str, int] = {}
        self.defense_locked_round: dict[str, int] = {}
        self._guard_broken_this_round: set[str] = set()
        # move -> times played, per player key. Written in __resolve_round_body.
        self.move_counts: dict[str, dict[str, int]] = {}
        # (mine, theirs) Victory Points for a Story League round, keyed by
        # player key. None in PvP — see `behind_on_points` in the ability
        # engine, which is inert without it.
        self.victory_points: Optional[dict[str, int]] = victory_points
        # Forces long matches to resolve — see cogs/battle/attrition.py
        self.attrition = AttritionSystem(self)
        self.log:      list[str] = []
        self.finished: bool = False

        # How this fight ended, and for whom. Set at whichever of the three
        # sites fires first; a fight can only end once, so the first mark wins
        # and later ones are ignored rather than overwriting it.
        #
        # All three sites already collapsed to `hp[key] = 0`, which made every
        # ending look identical downstream — the result embed said "knocked
        # out" whether the blade burst, ran out of spin, or was flung from the
        # ring. Ranked scoring needs to tell them apart, and so does anyone
        # reading a normal battle.
        self.finish_type: dict[str, str] = {}   # loser key -> finish kind
        # Set once the fight resolves, so a caller running a multi-round match
        # can score the round without re-deriving which player lost.
        self.last_finish: str = ""

        self.panel_msg: Optional[discord.Message] = None
        self._current_view: Optional[_InChannelControlPanel] = None
        self._done_event   = asyncio.Event()
        # Declared up front, not created in `_end_battle`. Callers read these
        # with `getattr(session, "winner_id", None)`, which cannot tell "this
        # battle was a draw" apart from "the attribute does not exist yet" —
        # so an unfinished battle used to read as a draw. Existing and being
        # None means undecided; `_end_battle` is the only thing that sets them.
        from uuid import uuid4
        self.corruption_receipt = uuid4().hex
        self.corruption_forfeit = False
        self.technical_abort = False
        self.corruption_settled = asyncio.Event()
        self.winner_id: int | None = None
        self.loser_id:  int | None = None
        self._resolve_lock = asyncio.Lock()
        from . import corruption
        corruption.init_session(self)
        from . import unknown_org
        unknown_org.initialize(self)
        from . import turbo_wings
        turbo_wings.initialize(self)

    # ── Convenience property so legacy code can read self.stamina[key] ────────
    def _commit_skill(self, player_id) -> dict:
        """Charge this player's avatar skill for the battle about to start.

        Returns the commit summary used by the UI. Never raises: a player with
        no avatar, no skills, or an unreadable profile gets an empty commit and
        fights exactly as they did before this system existed.
        """
        # An NPC has no profile, no avatar and no energy pool. Committing for
        # it would create a profile row for a player who does not exist.
        if self._is_npc(player_id):
            return {}
        # Resolved in `create()` (the async factory) — see `_prefetch`'s
        # docstring on `__init__`. `AS.begin_battle_for` is `async def` now
        # (it does a profile read-modify-write), so it cannot be called from
        # here, a plain synchronous method.
        return self._prefetch.get(str(player_id), {}).get("skill_commit") or {}

    async def _prime_npc_move(self) -> None:
        """Lock the NPC's move in for the round that is about to open.

        This is the whole of the PvE integration. `submit_move` does exactly
        two things for a human — write `self.moves[key]`, then resolve once
        both entries are filled — so an NPC needs no interaction, no view and
        no Discord user at all; it needs a dict entry.

        Normal NPCs commit BEFORE the human picks. Only an explicitly
        authored reactive boss waits for the player's committed move.

        Never raises: an AI that fails must not strand a player in a battle
        whose buttons no longer resolve. A missing move falls back to Stamina,
        which is always affordable.
        """
        ctrl = getattr(self, "npc_controller", None)
        if ctrl is None or self.finished:
            return
        key = str(ctrl.key)
        if self.moves.get(key) is not None:
            return
        reactive = getattr(ctrl, "reacts_to_committed_move", False) is True
        if reactive and not all(v is not None for k, v in self.moves.items() if k != key):
            return
        choosing_round = self.round
        try:
            move = await ctrl.choose(self)
        except Exception:                                # noqa: BLE001
            move = None
        if self.finished or self.round != choosing_round or self.moves.get(key) is not None:
            return
        if move == MOVE_DEFENSE and self.defense_locked_turns.get(key, 0) > 0:
            move = MOVE_STAMINA
        self.moves[key] = move or MOVE_STAMINA

    def _is_npc(self, player_id) -> bool:
        ctrl = getattr(self, "npc_controller", None)
        return ctrl is not None and str(player_id) == str(getattr(ctrl, "key", ""))

    # ── Profile reads, routed around the NPC ──────────────────────────────────
    #
    # `utils.database.get_user` on an id it has never seen builds a default
    # profile and PERSISTS it. So every one of these, called once per battle,
    # would otherwise register the NPC as a real player: it would appear in the
    # population count, the new-player funnel, `;audit` and — once it had a
    # level or a coin — on a leaderboard. Four small guards, in one place.

    # The shape `_end_battle` and the managers expect of a profile. An NPC gets
    # a throwaway built from this rather than an empty dict: `_end_battle`
    # increments `losses`, reads `coins` and hands the thing to
    # `rank_score_for`, so an empty dict is a KeyError on the very round the
    # player WINS — swallowed by `_resolve_round_inner` and shown as "Battle
    # Error", which is how it hid.
    _NPC_PROFILE = {
        "wins": 0, "losses": 0, "coins": 0, "xp": 0, "level": 0,
        "rank_score": 0, "win_streak": 0, "best_streak": 0,
        "equipped_parts": [], "parts": [], "inventory": [],
        "bey_progress": {}, "quests": {}, "equipped_avatar": None,
    }

    def _profile_for(self, player_id) -> dict:
        if self._is_npc(player_id):
            stub = copy.deepcopy(self._NPC_PROFILE)
            stub.update(getattr(self.npc_controller, "profile", None) or {})
            return stub
        # Resolved in `create()` — see `_prefetch`'s docstring on `__init__`.
        # `get_user` is `async def` now and cannot be called from a plain
        # synchronous method.
        cached = self._prefetch.get(str(player_id), {}).get("profile")
        return copy.deepcopy(cached) if cached is not None else {}

    def _hp_gain(self, player_id, blade: Optional[dict]) -> int:
        """Legacy HP stat adjustment; NPC blades already carry levelled HP."""
        if self._is_npc(player_id):
            # Supplied rather than derived: the opponent's level is the
            # League's to decide, not a profile's to remember.
            return int(getattr(self.npc_controller, "hp_gain", 0) or 0)
        return int(self._prefetch.get(str(player_id), {}).get("hp_gain", 0) or 0)

    def _hp_pool(self, player_id, blade: Optional[dict]) -> int:
        if self._is_npc(player_id):
            return max_hp_for_blade(blade)
        cached = self._prefetch.get(str(player_id), {})
        if 'hp_pool' in cached:
            return int(cached['hp_pool'])
        adjusted = copy.deepcopy(blade or {})
        adjusted.setdefault('stats', {})['hp'] = blade_hp_stat(blade) + self._hp_gain(player_id, blade)
        return max_hp_for_blade(adjusted)

    def _avatar_card_for(self, player_id) -> dict:
        """The avatar card this side is wearing, or {}.

        An NPC's card is named by its controller — a League opponent fields a
        blader — and is looked up straight from the roster, never through a
        profile the NPC does not have.
        """
        if not self.avatars_enabled:
            return {}
        try:
            if self._is_npc(player_id):
                aid = getattr(self.npc_controller, "avatar_id", None)
                return (avatar_engine.get_avatar(aid or "") or {}) if aid else {}
            return self._prefetch.get(str(player_id), {}).get("avatar_card") or {}
        except Exception:                                # noqa: BLE001
            return {}

    def _bit_beast_card_for(self, player_id) -> dict:
        """The Bit Beast card this side is wearing, or {}."""
        if not self.avatars_enabled:
            return {}
        try:
            if self._is_npc(player_id):
                bbid = getattr(self.npc_controller, "bit_beast_id", None)
                return (avatar_engine.get_avatar(bbid or "") or {}) if bbid else {}
            return self._prefetch.get(str(player_id), {}).get("bit_beast_card") or {}
        except Exception:                                # noqa: BLE001
            return {}

    def _bonuses_for(self, player_id):
        # A League opponent wears a blader card. It has no profile and no
        # energy, so its statline is read straight off the card rather than
        # through `get_battle_bonuses` (which starts from a profile) and
        # without slot narrowing — all three of its skills are live.
        if self._is_npc(player_id):
            try:
                from cogs.avatar.avatar_config import avatar_bonus_cap
                from cogs.avatar.avatar_engine import combine_avatar_bonuses
                cards = (self._avatar_card_for(player_id), self._bit_beast_card_for(player_id))
                bonuses = [avatar_engine.bonuses_from_block(card.get("bonuses"),
                            stat_bonus_cap=avatar_bonus_cap(card)) if card else NULL_BONUSES
                           for card in cards]
                return combine_avatar_bonuses(*bonuses)
            except Exception:                            # noqa: BLE001
                return NULL_BONUSES
        return self._prefetch.get(str(player_id), {}).get("bonuses") or NULL_BONUSES

    def _stat_mult_for(self, player_id) -> float:
        # Blade mastery is player progression — the trainer-level half of this
        # was removed in v1.23. An opponent fielded at a fixed level has no
        # mastery either.
        if self._is_npc(player_id):
            return 1.0
        return float(self._prefetch.get(str(player_id), {}).get("stat_mult", 1.0) or 1.0)

    async def _release_skills(self) -> None:
        """Drop the per-battle lock for both players once the fight is over.

        Casual refills the pool here. A ranked ROUND deliberately does not —
        the 100 has to last the whole match, and only `end_match_for` (called
        by the ranked driver when the match is decided) puts it back.
        """
        if not self.avatars_enabled:
            return
        try:
            from cogs.avatar import avatar_skills as AS
            for player in self.players:
                if self._is_npc(player.id):
                    continue
                await AS.end_battle_for(int(player.id), ranked=self.spend_energy)
        except Exception:                                # noqa: BLE001
            pass

    def _bit_beast_skills_hidden(self, key: str) -> bool:
        from cogs.avatar.avatar_utils import skills_hidden, is_bit_beast
        bb = (getattr(self, "bit_beast_cards", None) or {}).get(key) or {}
        av = (getattr(self, "avatar_cards", None) or {}).get(key) or {}
        return skills_hidden(bb or (av if is_bit_beast(av) else {}))

    def _blader_skills_hidden(self, key: str) -> bool:
        from cogs.avatar.avatar_utils import skills_hidden, is_bit_beast
        av = (getattr(self, "avatar_cards", None) or {}).get(key) or {}
        return skills_hidden(av) and not is_bit_beast(av)

    def _active_skill_names(self, key: str) -> list[str]:
        sm = getattr(self, "skills_manager", None) or getattr(self, "original_generation", None)
        if not sm:
            return []
        st = sm._state_for(key)
        active = []
        if st.blader_active_skill or st.blader_pending:
            sk = st.blader_active_skill or (sm.get_blader_skills(key)[st.blader_pending - 1] if st.blader_pending else None)
            if sk:
                active.append("Sealed Skill" if self._blader_skills_hidden(key) else sk["name"])
        elif hasattr(sm, "effect"):
            win = sm.effect(key, "blader_skill_window")
            if win and win.get("skill_name"):
                left = max(1, int(win["until"]) - int(getattr(self, "round", 1)) + 1)
                active.append("Sealed Skill" if self._blader_skills_hidden(key) else f"{win['skill_name']} ({left}r)")
        if st.bit_beast_active_skill or st.bit_beast_pending:
            sk = st.bit_beast_active_skill or (sm.get_bit_beast_skills(key)[st.bit_beast_pending - 1] if st.bit_beast_pending else None)
            if sk:
                active.append("Sealed Skill" if self._bit_beast_skills_hidden(key) else sk["name"])
        return active

    def skill_label(self, key: str) -> str:
        """Formatted Blader and Bit Beast energy/status for the battle UI."""
        sm = getattr(self, "skills_manager", None) or getattr(self, "original_generation", None)
        if sm:
            be = sm.get_blader_energy(key)
            bbe = sm.get_bit_beast_energy(key)
            active = self._active_skill_names(key)
            act_str = f" · Active: {', '.join(active)}" if active else ""
            bb_label = "Sealed" if self._bit_beast_skills_hidden(key) else f"{bbe}/100⚡"
            blader_label = "Sealed" if self._blader_skills_hidden(key) else f"{be}/100⚡"
            return f"Blader {blader_label} · Bit Beast {bb_label}{act_str}"
        return ""

    @property
    def stamina(self) -> dict[str, float]:
        return self.stamina_manager.stamina

    # ── Helpers ───────────────────────────────────────────────────────────────

    def is_player(self, user: discord.Member) -> bool:
        return any(p.id == user.id for p in self.players)

    def other_player(self, player: discord.Member) -> discord.Member:
        return self.players[1] if player.id == self.players[0].id else self.players[0]

    def _status_embed(self, title: str = "") -> discord.Embed:
        p1, p2 = self.players
        k1, k2 = str(p1.id), str(p2.id)
        b1, b2 = self.blades[k1], self.blades[k2]
        sm     = self.stamina_manager
        st     = self.status                      # FIX #1/#3: Use self.status (not self.session.status)
        ab     = self.ability

        # ── Visual bar helpers ────────────────────────────────────────────────
        def hp_visual(current: int, maximum: int, length: int = 8) -> str:
            """Segmented HP bar using block chars: full=█  half=▓  empty=░"""
            pct    = max(0.0, current / maximum)
            filled = round(pct * length)
            if pct > 0.55:
                bar_char = "█"
            elif pct > 0.25:
                bar_char = "▓"
            else:
                bar_char = "▒"
            return bar_char * filled + "░" * (length - filled)

        def sta_bar(val: float, max_val: float = STAMINA_MAX, length: int = 6) -> str:
            filled = min(length, round((val / max_val) * length))
            return "⚡" * filled + "▫️" * (length - filled)

        def gauge_bar(val: float, max_val: int = SPECIAL_GAUGE_MAX, length: int = 6) -> str:
            filled = min(length, round((val / max_val) * length))
            return "🔵" * filled + "⬛" * (length - filled)

        def stability_bar(val: int, max_val: int, length: int = 6) -> str:
            pct    = min(1.0, max(0.0, val / max_val)) if max_val else 0.0
            filled = min(length, max(0, round(pct * length)))
            if pct > 0.55:   char = "🟩"
            elif pct > 0.25: char = "🟨"
            else:             char = "🟥"
            return char * filled + "⬜" * (length - filled)

        # ── Effects — compact single-line tags per effect ─────────────────────
        def active_effects(key: str) -> list[str]:
            """Return a list of compact effect tag strings (one per effect)."""
            dm   = self.defense_manager
            tags = []
            from . import unknown_org
            if unknown_org.active(self, key):
                tags.append(f"🌑 Stage {unknown_org.stage(self)+1}/4 • {unknown_org.POWERS[unknown_org.stage(self)]:.0%} power")
            tags.extend(self.ability.dranzer.tags(key))
            from . import turbo_wings
            tags.extend(turbo_wings.tags(self, key))
            from . import requiem
            form_tag = requiem.tag(self, key)
            if form_tag:
                tags.append(form_tag)
            from . import corruption, unknown_rules
            tags.extend(corruption.tags(self, key))
            if unknown_rules.healing_locked(self, key):
                tags.append("🚫 HP HEAL")
            if unknown_rules.defense_break_factor(self, key) < 1:
                tags.append("🛡️ DEF −50%")

            atk_buff  = sum(b["amount"] for b in st.active_buffs.get(key, []) if b["stat"] == "attack")
            def_buff  = sum(b["amount"] for b in st.active_buffs.get(key, []) if b["stat"] == "defense")
            sta_regen = sum(b["amount"] for b in st.active_buffs.get(key, []) if b["stat"] == "stamina_regen")
            if atk_buff:  tags.append(f"⚔️+{atk_buff}")
            if def_buff:  tags.append(f"🛡️+{def_buff}")
            if sta_regen: tags.append(f"♻️+{sta_regen}")
            if self.defense_locked_turns.get(key, 0) > 0: tags.append("🚫Def")

            if st.get_shield(key) > 0:                    tags.append(f"🔵{st.get_shield(key)}")
            if st.burn_stacks.get(key, 0) > 0:            tags.append(f"🔥×{st.burn_stacks[key]}({st.burn_duration.get(key,0)}t)")
            if st.silenced_turns.get(key, 0) > 0: tags.append(f"🔇{st.silenced_turns[key]}t")
            if st.get_duration("ignore_defense_turns", key) > 0: tags.append(f"🩸{st.get_duration('ignore_defense_turns', key)}t")
            if dm.grind_turns.get(key, 0) > 0:            tags.append(f"⚙️{dm.grind_turns[key]}t")
            if st.dmg_amp_stacks.get(key, 0) > 0:          tags.append(f"💢×{st.dmg_amp_stacks[key]:.1f}")
            if ab.shatter_stacks.get(key, 0) > 0:         tags.append(f"💥×{ab.shatter_stacks[key]}")
            if st.get_duration("true_damage_turns", key) > 0: tags.append(f"☠️{st.get_duration('true_damage_turns', key)}t")
            if st.invulnerable_turns.get(key, 0) > 0: tags.append(f"✨{st.invulnerable_turns[key]}t")
            if ab.deflect_active.get(key):                 tags.append("🔁Dfl")
            if ab.post_rebirth_reflect.get(key, 0) > 0:   tags.append(f"🪬{ab.post_rebirth_reflect[key]}")
            if ab.demon_mode_active.get(key):              tags.append(f"😈{ab.demon_mode_atk_stacks.get(key,0)}stk")
            if ab.rage_stacks.get(key, 0) > 0:            tags.append(f"😡×{ab.rage_stacks[key]}")
            if ab.guaranteed_crit_turns.get(key, 0) > 0:           tags.append(f"⚖️{ab.guaranteed_crit_turns[key]}crit")
            if ab.solar_flare_ready.get(key):              tags.append("☀️Flare")
            if ab.soul_hunt_streak.get(key, 0) > 0:       tags.append(f"💀×{ab.soul_hunt_streak[key]}")
            if ab.attack_streak.get(key, 0) > 0:          tags.append(f"🔺×{ab.attack_streak[key]}")
            if ab.limit_break_bonus.get(key, 0) > 0:      tags.append(f"⭐+{ab.limit_break_bonus[key]}")
            if ab.special_boost_flat.get(key, 0) > 0:     tags.append(f"🌟+{ab.special_boost_flat[key]}")
            if ab.stamina_steal_bonus.get(key, 0) > 0:    tags.append(f"🌀+{ab.stamina_steal_bonus[key]}")
            if ab.revival_used.get(key):                   tags.append("🪦Rebirth")
            if ab.dead_armor_triggered.get(key):           tags.append("🦅Armor")
            return tags

        # ── Compose each player panel ─────────────────────────────────────────
        # IMPORTANT: Discord only keeps 3 add_field(inline=True) blocks side-by-side
        # when every field value is narrow (~45 chars/line max). Keep lines SHORT.
        def player_panel(key: str, player: discord.Member, blade: dict,
                         dot: str, gauge_val: float) -> str:
            hp_now   = self.hp[key]
            sta_now  = sm.stamina[key]
            g_now    = gauge_val
            stab_now = self.stability_manager.stability.get(key, 100)
            stab_max = self.stability_manager.max.get(
                key, self.type_mods[key].stability_start if key in self.type_mods else 100
            )

            _max_hp   = self.max_hp_per_player.get(key, self.max_hp)
            hp_pct    = int(round((hp_now / _max_hp) * 100))
            # Short bars (length=5) + compact numbers — no /MAX denominator
            hp_line   = f"`{hp_visual(hp_now, _max_hp, length=5)}` **{hp_now}** `{hp_pct}%`"
            # Per-player ceiling: stamina bars differ by bey now, so a flat
            # denominator would misreport every blade that isn't average.
            _sta_max  = sm.cap_for(key)
            sta_line  = f"`{sta_bar(sta_now, _sta_max, length=5)}` {sta_now:g}/{_sta_max:g}"
            gauge_line= f"`{gauge_bar(g_now, length=5)}` {int(g_now)}/{SPECIAL_GAUGE_MAX}"
            # A blade with a SECOND Special resource has to show it, or the
            # player sees a full gauge and a button that refuses to fire with
            # no way to find out why. Appended to the gauge line rather than
            # given a row of its own — only one blade in the roster has one,
            # and an always-present empty row costs every other card space.
            _extra = special_gate.progress(self, key, self.blades.get(key))
            if _extra and _extra['need'] == 0:
                gauge_line += (f"\n{_extra['emoji']} {_extra['label']}: "
                               + (f"{_extra['have']} round(s) remaining" if _extra['have'] else 'Ready'))
            elif _extra:
                gauge_line += (f"\n`{'▰' * min(5, round(5 * _extra['have'] / _extra['need']))}"
                               f"{'▱' * (5 - min(5, round(5 * _extra['have'] / _extra['need'])))}` "
                               f"{_extra['emoji']} {_extra['have']}/{_extra['need']}")
            from . import unknown_org
            stab_line = ("**∞** — Divine Immunity" if unknown_org.active(self, key) else
                         f"`{stability_bar(stab_now, stab_max, length=5)}` {stab_now}/{stab_max}")

            # Effects: max 2 tags per row to stay narrow
            fx_list = active_effects(key)
            if fx_list:
                rows = []
                for i in range(0, len(fx_list), 2):
                    rows.append(" ".join(fx_list[i:i+2]))
                fx_block = "\n".join(rows)
            else:
                fx_block = "*no effects*"

            sm_skill = getattr(self, "skills_manager", None) or getattr(self, "original_generation", None)
            if sm_skill:
                be = sm_skill.get_blader_energy(key)
                bbe = sm_skill.get_bit_beast_energy(key)
                bb_blocks = min(5, round(5 * bbe / 100))
                bb_bar = "▰" * bb_blocks + "▱" * (5 - bb_blocks)
                skill_block = (
                    ("👤 Blader: **Sealed**\n" if self._blader_skills_hidden(key) else f"👤 Blader: **{be}**/100⚡\n")
                    + ("🐉 Bit Beast: **Sealed**\n" if self._bit_beast_skills_hidden(key)
                       else f"🐉 Bit Beast: `[{bb_bar}]` **{bbe}**/100⚡\n")
                )
                active = self._active_skill_names(key)
                if active:
                    skill_block += f"✨ *{', '.join(active)}*\n"
            else:
                skill = self.skill_label(key)
                skill_block = f"✨ {skill}\n" if skill else ""
            from .purification import label
            domain_label = label(self, key)
            if domain_label:
                skill_block += domain_label + "\n"

            return (
                f"**{player.display_name}**\n"
                f"*{blade['name']}*\n"
                f"❤️ {hp_line}\n"
                f"⚡ {sta_line}\n"
                f"🌀 {gauge_line}\n"
                f"🔩 {stab_line}\n"
                f"{skill_block}"
                f"{fx_block}"
            )

        g1 = sm.gauge[k1]
        g2 = sm.gauge[k2]

        embed = discord.Embed(
            title=f"╔══  ⚔️  ROUND  {self.round}  ⚔️  ══╗",
            color=discord.Color.from_str("#FF4444"),
        )

        # ── Left column: Player 1 ─────────────────────────────────────────────
        embed.add_field(
            name="🔴  Challenger",
            value=player_panel(k1, p1, b1, "🔴", g1),
            inline=True,
        )

        # ── Centre column: VS divider — keeps Discord in 3-col grid ──────────
        embed.add_field(
            name="\u200b",
            value=(
                "\u200b\n"
                "**VS**\n"
                "⚔️\n"
                "\u200b"
            ),
            inline=True,
        )

        # ── Right column: Player 2 ────────────────────────────────────────────
        embed.add_field(
            name="🔵  Challenger",
            value=player_panel(k2, p2, b2, "🔵", g2),
            inline=True,
        )

        for _ab in (b1, b2):
            if _ab.get("is_awakened") and _ab.get("image_url"):
                embed.set_thumbnail(url=_ab["image_url"])
                break

        embed.set_footer(text="▸ Choose your move below  •  Stamina regens each round")
        return embed

    def _sync_morph_hp(self, key):
        """Refresh temporary HP capacity while preserving ability-owned changes."""
        from .unknown_org import active as divine_immune
        if divine_immune(self, key):
            return
        previous = self._morph_hp_factor[key]
        expected = math.floor(self.base_max_hp[key] * previous)
        if self.max_hp_per_player[key] != expected:
            self.base_max_hp[key] = self.max_hp_per_player[key] / previous
        # Corruption scales offense/defense/stamina/Special, never HP.
        current = self.type_gimmicks.stat_multiplier(key)
        self.max_hp_per_player[key] = math.floor(self.base_max_hp[key] * current)
        self._morph_hp_factor[key] = current
        self.hp[key] = min(self.hp[key], self.max_hp_per_player[key])

    # ── Move submission ───────────────────────────────────────────────────────

    async def submit_move(
        self,
        interaction: discord.Interaction,
        user:        discord.Member,
        move:        str,
    ) -> None:
        key = str(user.id)
        raid = getattr(self, "_org_raid", None)
        if raid is not None and not raid.can_choose(self, key):
            await interaction.response.send_message("This raid round is no longer accepting your moves.", ephemeral=True)
            return
        if self.moves.get(key) is not None:
            await interaction.response.send_message(
                "⏳ You already chose a move this round!", ephemeral=True
            )
            return

        if move not in (MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_CHARGE, MOVE_SPECIAL):
            await interaction.response.send_message("❌ Invalid battle action.", ephemeral=True)
            return
        if move == MOVE_DEFENSE and self.defense_locked_turns.get(key, 0) > 0:
            await interaction.response.send_message("🛡️ **Defense is broken!** You cannot use Defense this turn.", ephemeral=True)
            return
        if move == MOVE_SPECIAL:
            reason = special_gate.blocked_reason(self, key, self.blades.get(key),
                                                self.stamina_manager.gauge.get(key, 0))
            if reason:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        og = getattr(self, "original_generation", None)
        if og:
            reason = og.blocked_move(key, move)
            if reason:
                await interaction.response.send_message(reason, ephemeral=True)
                return
        submitted_round = self.round
        self.moves[key] = move
        # The REAL price for THIS blade, from the same call that charges it.
        # The label used to carry a hardcoded number and every one of them was
        # wrong (they were boss_ai's table); Attack and Defense now scale with
        # the blade's stats on top of that, so the only honest source is the
        # manager. Never raises — a confirmation that fails is worse than one
        # without a number in it.
        label = MOVE_LABELS.get(move, move)
        try:
            cost = self.stamina_manager.cost_for(key, move)
            if cost > 0:
                label = f"{label} (-{cost:g} Stamina)"
        except Exception:                                # noqa: BLE001
            pass
        try:
            await interaction.response.send_message(
                f"✅ Move locked: **{label}**", ephemeral=True)
        except Exception:
            log.warning("Could not acknowledge locked battle move", exc_info=True)
        finally:
            if self.round == submitted_round and not self.finished:
                ctrl = getattr(self, "npc_controller", None)
                if getattr(ctrl, "reacts_to_committed_move", False) is True:
                    # Acknowledge the human first, then let the authored
                    # boss react before enqueuing the ordinary resolver.
                    await self._prime_npc_move()
            if raid is not None:
                raid.move_locked(self, submitted_round)
            elif self.round == submitted_round and all(v is not None for v in self.moves.values()):
                asyncio.get_running_loop().create_task(
                    self._resolve_round(expected_round=submitted_round))

    async def _check_corruption_intercept(self, round_log: list[str]) -> None:
        """Health threshold intercept for Prime Whisper's Corruption awakening."""
        from .fallen_empire_rules import corruption_blocked
        if corruption_blocked(self):
            return
        AWAKENED_URL = "https://cdn.discordapp.com/attachments/1510856884943454208/1573560966925520957/40999_transparent.png?ex=6b027459&is=6b0122d9&hm=b8202b8c7232222d71b252303fd9b8d331d760fc92453f862bcf3db039a902bb&"
        p1, p2 = self.players
        keys = (str(p1.id), str(p2.id))
        for key in keys:
            blade = self.blades.get(key) or {}
            is_pw = blade.get("id") == "BB170" or "prime_whisper" in blade.get("aliases", []) or "Prime Whisper" in blade.get("name", "")
            if not is_pw:
                continue
            if blade.get("has_awakened", False) or getattr(self, f"_corruption_prompted_{key}", False):
                continue

            max_hp = self.max_hp_per_player.get(key, 1500) or 1500
            cur_hp = self.hp.get(key, 0)
            if cur_hp <= 0 or (cur_hp / max_hp) > 0.40:
                continue

            # Flag prompted immediately so it never prompts repeatedly
            setattr(self, f"_corruption_prompted_{key}", True)
            blade["has_awakened"] = True
            for _rid, _rule in self.ability._rules_for(blade, key):
                if _rule.get("when") == "on_low_hp" and _rule.get("once") == "battle":
                    self.ability.once_fired.add((key, _rid))

            player_obj = p1 if str(p1.id) == key else p2
            awakened = False

            if getattr(self, "channel", None) and not self._is_npc(player_obj):
                view = _CorruptionAwakenView(player_obj)
                embed = discord.Embed(
                    title="⚡ Prime Whisper — Resonance Detected!",
                    description=(
                        f"{player_obj.mention}, your HP has dropped below **40%**!\n"
                        "The dark core pulses with chaotic red lightning.\n"
                        "**Do you awaken Prime Whisper's true Dark Mode?**"
                    ),
                    color=discord.Color.dark_red(),
                )
                try:
                    msg = await self.channel.send(content=player_obj.mention, embed=embed, view=view)
                    await view.wait()
                    awakened = bool(view.chosen)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                except Exception:
                    awakened = True
            else:
                # In headless / test / NPC runs, auto-awaken
                awakened = True

            if awakened:
                blade["is_awakened"] = True
                blade["image_url"] = AWAKENED_URL
                from .purification import hp_healing_locked
                heal_amt = 0 if hp_healing_locked(self, key) else min(max_hp - self.hp[key], 100)
                self.hp[key] += heal_amt
                self.status.add_buff(key, "attack", 100, 99)
                self.status.add_buff(key, "special", 80, 99)
                self.ability.lifesteal_pct[key] = max(self.ability.lifesteal_pct.get(key, 0), 20)
                sm = getattr(self, "stamina_manager", None)
                if sm:
                    sm.cost_increase[key] = max(sm.cost_increase.get(key, 0.0), 1.0)
                round_log.append(
                    f"⚡ **Corruption** — **{player_obj.display_name if hasattr(player_obj, 'display_name') else key}**'s "
                    f"Prime Whisper awakens into **Dark Mode**! (+{heal_amt:g} HP, +100 ATK, +80 SP, 20% Lifesteal, 2x Stamina Cost)"
                )

    # ── Round resolution ──────────────────────────────────────────────────────

    async def _resolve_round(self, expected_round: Optional[int] = None) -> None:
        # Corruption activation holds this lock while Discord updates the
        # controls. Dropping a resolution request during that await leaves
        # both players locked in forever. Wait, then reject stale duplicates.
        expected_round = self.round if expected_round is None else expected_round
        async with self._resolve_lock:
            if (self.finished or self.round != expected_round
                    or not all(v is not None for v in self.moves.values())):
                return
            await self._resolve_round_inner()

    async def _send_battle_notice(self, *args, **kwargs) -> bool:
        """A Discord notification failure must not prevent battle settlement."""
        try:
            await self.channel.send(*args, **kwargs)
            return True
        except Exception:
            log.exception("Battle notification failed (round %s)", self.round)
            return False

    async def _resolve_round_inner(self) -> None:
        if self.finished:
            return
        try:
            await self.__resolve_round_body()
        except Exception:
            log.exception("Battle round %s failed; closing without replaying partial damage", self.round)
            if not self.finished:
                # Combat managers mutate in place. Replaying after an unknown
                # exception can double damage and wrongly destroy a story Bey.
                self.finished = True
                self.winner_id = self.loser_id = None
                self.corruption_forfeit = True
                self.technical_abort = True
                try:
                    await self._release_skills()
                    if self._current_view:
                        self._current_view.stop()
                        self._current_view = None
                    await self._send_battle_notice(
                        "⚠️ **Battle Error** — this battle was cancelled due to a technical issue. "
                        "No win or loss was awarded. Please start a new battle.")
                finally:
                    self._done_event.set()
                    self.corruption_settled.set()
        finally:
            self.defer_landed_hit_effects = False

    async def __resolve_round_body(self) -> None:
        if self.finished:
            return

        p1, p2 = self.players
        k1, k2 = str(p1.id), str(p2.id)
        m1, m2 = self.moves[k1], self.moves[k2]
        b1, b2 = self.blades[k1], self.blades[k2]

        # What each side chose THIS round, for abilities that key off the
        # opponent's move (`enemy_move_is`).
        #
        # This attribute never existed. AbilityEngine._check read it behind a
        # hasattr() guard that returned True when it was missing — so on a real
        # BattleSession the condition was always satisfied and any ability
        # gated on "the enemy is defending" fired against every move instead.
        # `self.moves` is cleared to None as soon as the round resolves, so it
        # cannot be used for this; the snapshot has to be taken here.
        self.last_moves = {k1: m1, k2: m2}
        # Running tally of what each side has played, for abilities that read a
        # HABIT rather than the last move — "adapts to the opponent's most
        # frequently used action", "winning different action types". One round
        # of history cannot answer either.
        for _k, _m in ((k1, m1), (k2, m2)):
            if _m:
                self.move_counts.setdefault(_k, {})
                self.move_counts[_k][_m] = self.move_counts[_k].get(_m, 0) + 1
        # Compute effective stats (base stats + active ATK/DEF buff bonuses + stat_mult).
        # Previously raw blade stats were passed here, which meant ability buffs
        # (e.g. ATK+20 for 2 rounds) had zero effect on actual damage math — the
        # stat_mult was then applied a second time inside AttackManager to the
        # *damage output*, effectively double-scaling the level bonus while
        # completely ignoring ability-granted buffs.
        # Now we build the effective dict here (matching DecisionEngine._effective_stats)
        # so calc_damage receives correct stat values, and AttackManager no longer
        # needs to re-apply stat_mult to the damage output.
        from .purification import effective_stats

        sm     = self.stamina_manager

        round_log: list[str] = []
        from . import unknown_org
        org_key = unknown_org.boss_key(self)
        org_stamina_before = sm.stamina[org_key] if org_key is not None else None
        from . import unknown_rules
        if self.round == unknown_rules.HEAL_LOCK_AFTER_TURN + 1 and any(
                unknown_rules.healing_locked(self, key) for key in (k1, k2)):
            round_log.append("🌑 **Abyssal Dominion** — all player HP recovery is sealed for the rest of this fight!")
        self._round_corruption_embeds: list[discord.Embed] = []
        self._guard_broken_this_round.clear()
        self.ability.stamina_regen_applied_this_round = {k1: 0.0, k2: 0.0}
        self.ability.stamina_gained_by_op_this_round = {k1: [], k2: []}
        from . import requiem
        requiem.expire(self, round_log)
        tactical = self.ability.tactical

        # ── Round-start stamina regen from active buffs (e.g. Cosmic Mode) ───
        for _key in (k1, k2):
            round_log.extend(self.ability.apply_stamina_regen(_key))

        # ── Round-start DoT tick (Burn, Curse, Corruption) ─────────────────────
        for _key, _blade in ((k1, b1), (k2, b2)):
            _hp_before_dot = self.hp[_key]
            round_log.extend(self.ability.apply_dot_tick_extras(_key, _blade))
            round_log.extend(self.status.tick_burn(_key, _blade))  # pass blade for name lookup
            # Surviving DoT damage can cross Raphael's reversal threshold.
            # Resolve it before building this round's effective stat snapshot.
            if self.hp[_key] < _hp_before_dot:
                self.ability.burst.committed(_key, round_log)

        # ── Death check after DoT ─────────────────────────────────────────────
        if org_key is not None and unknown_org.restore_life(self, round_log):
            org_stamina_before = sm.stamina[org_key]
        if self.hp[k1] <= 0 or self.hp[k2] <= 0:
            for c_embed in self._round_corruption_embeds:
                await self._send_battle_notice(embed=c_embed)
            await self._end_battle()
            return

        # ── Ring-out check after DoT (stability can't drop from DoT but guard anyway) ─
        for key in (k1, k2):
            if self._ring_out_guard(key, round_log):
                self._mark_finish(key, "ringout")
                self.hp[key] = 0
        if self.hp[k1] <= 0 or self.hp[k2] <= 0:
            for c_embed in self._round_corruption_embeds:
                await self._send_battle_notice(embed=c_embed)
            await self._end_battle()
            return

        # ── Round-start Grind debuff tick ─────────────────────────────────────
        for _key in (k1, k2):
            round_log.extend(self.defense_manager.tick_grind(_key))

        # Both sides expire old durations before either side attacks. New
        # effects granted during this exchange wait until the next boundary.
        self.damage_status_round = self.round
        for key in (k1, k2):
            self.ability.damage_filter._step1_tick(key, round_log)

        self.original_generation.begin_round(round_log)
        self.type_gimmicks.start_round()
        # New authored controls can change this round's roll using the normal
        # condition/cooldown/once machinery, before gimmicks and stats resolve.
        for key, other, blade, move in ((k1, k2, b1, m1), (k2, k1, b2, m2)):
            self.ability._fire('on_round_start', key, other, blade, move,
                               'mirror', 0, 0, round_log)
        crit_reds = {
            k1: self.ability.incoming_crit_chance_reduction(k2),
            k2: self.ability.incoming_crit_chance_reduction(k1),
        }
        from . import azeroth
        crit_bonuses = {key: azeroth.conquest_crit_bonus(self, key) for key in (k1, k2)}
        gimmick_logs = self.type_gimmicks.begin_round(
            {k1: m1, k2: m2}, started=True, crit_chance_reductions=crit_reds,
            crit_chance_bonuses=crit_bonuses
        )
        for key in (k1, k2):
            gimmick_logs = [line.replace(f"— {key} activates", f"— {self.blades[key]['name']} activates") for line in gimmick_logs]
        round_log.extend(gimmick_logs)
        for key in (k1, k2):
            self._sync_morph_hp(key)
        self.ability.draciel.begin({k1: m1, k2: m2}, round_log)
        self.ability.dranzer.begin({k1: m1, k2: m2}, round_log)
        s1, s2 = effective_stats(self, k1), effective_stats(self, k2)
        tactical.round_start(k1, k2, m1, m2, s1, s2, round_log)
        tactical.round_start(k2, k1, m2, m1, s2, s1, round_log)
        sm._eff = {k1: s1, k2: s2}

        # ── MOVE_CHARGE: fills Special Gauge by +50 ──────────────────────────
        for key, move in ((k1, m1), (k2, m2)):
            if move == MOVE_CHARGE:
                name = self.blades[key]["name"]
                gauge_before = sm.gauge.get(key, 0)
                sm.add_gauge(key, "charge")
                round_log.append(
                    f"🔋 **{name}** charges up! "
                    f"Special Gauge: `{sm.gauge[key]}/{SPECIAL_GAUGE_MAX}` (+{sm.gauge[key] - gauge_before:g})"
                )

        # ── Deduct stamina costs ──────────────────────────────────────────────
        if org_key is not None:
            # No opponent effect may drain the divine stamina pool before
            # the action cost. Ordinary costs still deduct normally.
            sm.stamina[org_key] = org_stamina_before
        for key, move in ((k1, m1), (k2, m2)):
            round_log.extend(sm.deduct_cost(key, move))
        org_stamina_paid = sm.stamina[org_key] if org_key is not None else None

        # Snapshot ability-driven Stability costs BEFORE damage/abilities.
        # A stack earned by this move affects the next move, matching stamina
        # costs which were deducted immediately above.
        stability_surcharge = {
            key: self.stability_manager.move_cost_increase(key, move)
            for key, move in ((k1, m1), (k2, m2))
        }

        # ── Passive stamina regen (after cost deduction) ────────────────────────
        for key in (k1, k2):
            move_this_round = self.moves[key]
            if move_this_round in (MOVE_STAMINA, MOVE_CHARGE, unknown_org.FROZEN):
                continue
            round_log.extend(sm.apply_passive_regen(key, self.hp))

        # Unknown's Special and Stamina actions resolve simultaneously. Arm
        # the heal block before either player's move so player-1 Stamina
        # ability healing cannot sneak in before Unknown's Special.
        from . import unknown_rules
        for key, target, move in ((k1, k2, m1), (k2, k1, m2)):
            if move == MOVE_SPECIAL:
                unknown_rules.arm_stamina_lock(self, key, target)
        # ── Damage resolution (delegated to AttackManager) ──────────────────
        am = self.attack_manager
        self.defer_landed_hit_effects = True

        # ── Defense Breaker check (Attack vs Defense streak) ─────────────────
        self._guard_broken_this_round.clear()
        for atk_k, def_k, atk_m, def_m in ((k1, k2, m1, m2), (k2, k1, m2, m1)):
            if atk_m == MOVE_ATTACK and def_m == MOVE_DEFENSE:
                streak = self.atk_vs_def_streak.get((atk_k, def_k), 0) + 1
                self.atk_vs_def_streak[(atk_k, def_k)] = streak
                proc = False
                if streak >= 3:
                    chance = min(1.0, 0.50 + 0.05 * (streak - 3))
                    rng_roll = self.rng() if hasattr(self, "rng") and callable(self.rng) else random.random()
                    if rng_roll < chance:
                        proc = True
                if proc:
                    self.atk_vs_def_streak[(atk_k, def_k)] = 0
                    self.defense_locked_turns[def_k] = 1
                    self.defense_locked_round[def_k] = self.round
                    self._guard_broken_this_round.add(def_k)
            else:
                self.atk_vs_def_streak[(atk_k, def_k)] = 0

        dmg_p1, counter_p1, matchup_p1, atk_logs_p1 = am.resolve_pair(
            k1, k2, m1, m2, b1, b2, s1, s2
        )
        dmg_p2, counter_p2, matchup_p2, atk_logs_p2 = am.resolve_pair(
            k2, k1, m2, m1, b2, b1, s2, s1
        )
        round_log.extend(atk_logs_p1)
        round_log.extend(atk_logs_p2)

        # ── Grind debuff: Defense lost to Stamina ─────────────────────────────
        if matchup_p1 == "lose_grind" and m1 == MOVE_DEFENSE:
            round_log.extend(
                self.defense_manager.apply_grind(k1, s1.get("defense", 50), k2)
            )
        if matchup_p2 == "lose_grind" and m2 == MOVE_DEFENSE:
            round_log.extend(
                self.defense_manager.apply_grind(k2, s2.get("defense", 50), k1)
            )

        # ── Apply damage + counter-hit reflections (via AttackManager) ────────
        hp_logs = am.apply_pair_results(
            k1, k2, b1, b2, m1, m2,
            dmg_p1, counter_p1, matchup_p1,
            dmg_p2, counter_p2, matchup_p2,
        )
        round_log.extend(hp_logs)

        from . import corruption
        round_names = {k1: b1.get("name", "?"), k2: b2.get("name", "?")}
        round_moves = {k: corruption.move_display_name(self, k, m) for k, m in ((k1, m1), (k2, m2))}
        corruption.record_round_hits(
            self, k1, k2, m1, m2,
            am.committed_damage, counter_p1, counter_p2, round_log,
            landed_hits=getattr(am, "committed_hits", None),
            landed_counters=getattr(am, "committed_counters", None),
        )
        for key, move in ((k1, m1), (k2, m2)):
            if move == MOVE_SPECIAL:
                c_logs, c_embeds = corruption.on_special_executed(self, key)
                round_log.extend(c_logs)
                self._round_corruption_embeds.extend(c_embeds)

        # ── Passive stamina cancel on hit for Garuda & Trypio ─────────────────
        for key, other_key, blade in ((k1, k2, b1), (k2, k1, b2)):
            other_move = m2 if key == k1 else m1
            dmg_taken = am.committed_damage.get(other_key, 0)
            if other_move == MOVE_DEFENSE:
                if key == k1 and counter_p1 > 0:
                    dmg_taken += counter_p1
                elif key == k2 and counter_p2 > 0:
                    dmg_taken += counter_p2
            was_hit = (dmg_taken > 0) or (other_move in (MOVE_ATTACK, MOVE_SPECIAL) and not getattr(self, "_dodged_this_round", {}).get(key, False))
            if was_hit:
                b_id = blade.get("id", "")
                b_name = blade.get("name", "")
                if b_id == "BB021" or b_name == "Eternal Blaze Garuda":
                    flame_reg = self.ability.stamina_regen_applied_this_round.get(key, 0.0)
                    if flame_reg > 0:
                        sm.stamina[key] = max(0.0, round(sm.stamina[key] - flame_reg, 2))
                        round_log.append(f"💨 **Eternal Flame** — stamina recovery canceled because {b_name} was hit!")
                        self.ability.stamina_regen_applied_this_round[key] = 0.0
                    for op_label, amt in self.ability.stamina_gained_by_op_this_round.get(key, []):
                        if "Iron Wing" in op_label and amt > 0:
                            sm.stamina[key] = max(0.0, round(sm.stamina[key] - amt, 2))
                            round_log.append(f"💨 **Iron Wing Veil** — stamina recovery canceled because {b_name} was hit!")
                elif b_id == "BB016" or b_name == "Trypio":
                    for op_label, amt in self.ability.stamina_gained_by_op_this_round.get(key, []):
                        if "Updraft" in op_label and amt > 0:
                            sm.stamina[key] = max(0.0, round(sm.stamina[key] - amt, 2))
                            round_log.append(f"💨 **Updraft Glide** — stamina recovery canceled because {b_name} was hit!")

        await self._check_corruption_intercept(round_log)
        self.defer_landed_hit_effects = False
        dmg_p1 = am.committed_damage[k1]
        dmg_p2 = am.committed_damage[k2]
        from . import wolborg, unknown_rules
        for key, move in ((k1, m1), (k2, m2)):
            if move == MOVE_STAMINA and self.hp[key] > 0 and not self.stability_manager.check_ring_out(key):
                other_key = k2 if key == k1 else k1
                other_move = m2 if key == k1 else m1
                was_attacked = (other_move in (MOVE_ATTACK, MOVE_SPECIAL)) or (am.committed_damage.get(key, 0) > 0)
                round_log.extend(sm.apply_stamina_action(
                    key, self.hp, self.type_mods.get(key),
                    attacked=was_attacked,
                    max_hp=self.max_hp_per_player[key], gimmicks=self.type_gimmicks,
                    no_hp_heal=(requiem.active(self, key, 'whip') or wolborg.is_frozen_locked(self, key)
                                or unknown_rules.stamina_heal_blocked(self, key)
                                or (getattr(self, "_org_raid", None) is not None and key == org_key)),
                    heal_block_reason=unknown_rules.stamina_heal_block_reason(self, key)))
                _, recovery, _ = self.type_gimmicks.recovery(key, sm._sta_stat(key))
                round_log.extend(
                    self.stability_manager.apply_stamina_recovery(
                        key, amount=recovery, reduced=was_attacked
                    )
                )
                sm.add_gauge(key, "stamina")
                try:
                    self.bot.dispatch("beycord_stamina_move", int(key))
                except Exception:
                    pass
        # Resource rewards authored for round end become spendable only
        # after both sides' moves and hits have resolved.
        for key, other, blade, move, matchup in (
            (k1, k2, b1, m1, matchup_p1), (k2, k1, b2, m2, matchup_p2)
        ):
            self.ability._fire('on_round_end', key, other, blade, move,
                               matchup, 0, 0, round_log)
        tactical.round_end(k1, k2, m1, m2, matchup_p1, round_log)
        tactical.round_end(k2, k1, m2, m1, matchup_p2, round_log)

        self.original_generation.end_round(round_log)
        self.ability.draciel.end({k1: m1, k2: m2}, round_log)
        self.ability.dranzer.end({k1: m1, k2: m2}, round_log)
        wolborg.apply_left_spin_steal(self, k1, k2, round_log)
        wolborg.apply_clash_stamina_modifiers(self, k1, k2, round_log)
        wolborg.end_round(self, round_log)

        # ── Intermediate ring-out check (ability-driven stability drops) ──────
        # apply_pair_results may trigger on_win / on_special abilities that drain
        # stability directly (e.g. Aether Stance, World Rotation).  The existing
        # ring-out check below only runs after apply_stability_costs, so those
        # drops would be missed for a full round.  This catches them immediately.
        for key in (k1, k2):
            if self.hp[key] > 0 and self._ring_out_guard(key, round_log):
                blade_name = self.blades[key]["name"]
                round_log.append(
                    f"🌀 **RING OUT!** **{blade_name}** was blasted out of the ring by an ability!"
                )
                self._mark_finish(key, "ringout")
                self.hp[key] = 0

        # ── Attrition ─────────────────────────────────────────────────────────
        # Applied before the Stamina-KO check so a blade drained to 0 this
        # round is resolved immediately rather than a round late.
        if org_key is not None:
            sm.stamina[org_key] = max(org_stamina_paid, sm.stamina[org_key])
        round_log.extend(self.attrition.apply_round(self.round))
        # Unknown's end-of-turn siphon must resolve before the shared
        # stamina-KO check, including a drain of the opponent's last point.
        for key, other in ((k1, k2), (k2, k1)):
            unknown_rules.end_round_siphon(self, key, other, round_log)

        # ── Stamina KO ────────────────────────────────────────────────────────
        for key in (k1, k2):
            ko_logs = sm.check_stamina_ko(key, self.hp, self.blades)
            if ko_logs:
                # check_stamina_ko drops HP to 0 itself and only returns logs
                # when it actually fired, so a non-empty result IS the signal.
                self._mark_finish(key, "survival")
            round_log.extend(ko_logs)

        # ── Defense stability costs (after damage resolved so context is known) ─
        # Pass dmg_p2 for k1 and dmg_p1 for k2 — we need the damage the
        # OPPONENT dealt TO this defender, not the counter reflected outward.
        # Pass the OPPONENT'S matchup (their attacker perspective) so the
        # defender context (vs_attack, vs_defense, blocked, etc.) is resolved
        # correctly. matchup_p1 is "k1 attacking k2" — useless when k1 is the
        # defender; matchup_p2 is "k2 attacking k1" — the right context for k1.
        round_log.extend(
            self.defense_manager.apply_stability_costs(k1, m1, m2, matchup_p2, dmg_p2)
        )
        round_log.extend(
            self.defense_manager.apply_stability_costs(k2, m2, m1, matchup_p1, dmg_p1)
        )

        # ── Ability-driven stability surcharges ───────────────────────────────
        # Charged once per selected action after the ordinary stability rules
        # have resolved. This also covers Charge and Special, which normally
        # have no stability cost at all.
        for key, move in ((k1, m1), (k2, m2)):
            round_log.extend(
                self.stability_manager.apply_move_cost_increase(
                    key, move, stability_surcharge.get(key, 0))
            )

        # ── Ring-out check (stability reached zero) ───────────────────────────
        for key in (k1, k2):
            if self.hp[key] > 0 and self._ring_out_guard(key, round_log):
                blade_name = self.blades[key]["name"]
                round_log.append(
                    f"🌀 **RING OUT!** **{blade_name}** lost all stability and flew out of the ring!"
                )
                self._mark_finish(key, "ringout")
                self.hp[key] = 0

        # ── Tick remaining end-of-round status effects ────────────────────────
        # Must run AFTER damage resolution so effects granted THIS round don't
        # immediately expire, but BEFORE the next panel is posted so the status
        # embed reflects the updated durations.
        #
        self.type_gimmicks.end_round()
        for key in (k1, k2):
            self._sync_morph_hp(key)
            sm.stamina[key] = max(0, min(sm.cap_for(key), sm.stamina[key]))

        # Both sides' buffs, silence and universal durations were aged at the
        # round boundary. Newly granted effects keep their full duration.
        # Invulnerability uses its separate existing end-of-round lifetime.
        st = self.status
        # Timed dmg_amp grants (Overdrive and friends). Once for the whole
        # session, not per player — the list carries its own owner key.
        try:
            round_log.extend(self.ability.tick_dmg_amps())
        except Exception:                                # noqa: BLE001
            pass
        for key in (k1, k2):
            st.decrement_invulnerable(key)      # Invulnerability turns

            # ignore_defense_turns is normally decremented inside
            # preprocess_defender_stats (MOVE_ATTACK) or _resolve_special
            # (MOVE_SPECIAL). The only case where neither fires is
            # MOVE_STAMINA / MOVE_CHARGE — tick it here so the duration
            # doesn't freeze when the player doesn't attack.
            # MOVE_SPECIAL is intentionally excluded: _resolve_special already
            # decrements once; adding it here causes double-decrement (Bug fix).
            move_this = m1 if key == k1 else m2
            if move_this in (MOVE_STAMINA, MOVE_CHARGE, unknown_org.FROZEN):
                d = st.ignore_defense_turns
                if d.get(key, 0) > 0:
                    d[key] = max(0, d[key] - 1)

        # ── Consume Special Gauge for players who used SPECIAL this round ──────
        # Done here (post-resolution) so the gauge isn't lost if an error
        # occurs mid-round (moved from the button handler).
        for key, move in ((k1, m1), (k2, m2)):
            if move == MOVE_SPECIAL:
                # special_gate.spend() rather than sm.consume_gauge(): it
                # deducts this blade's OWN gauge cost (so a cheaper Special
                # leaves change on the bar instead of having it confiscated)
                # and resets the extra counter in the same call, which is
                # what stops the two halves of "pay for the Special" drifting.
                special_gate.spend(self, key, self.blades.get(key))
                round_log.extend(
                    special_gate.apply_stability_cost(
                        self, key, self.blades.get(key)))

        try:
            round_log.extend(self.ability.tick_extras())
        except Exception:                                # noqa: BLE001
            pass
        try:
            self.ability.check_awakening_thresholds(round_log)
        except Exception:                                # noqa: BLE001
            pass
        for key in (k1, k2):
            if self.hp[key] > 0 and self._ring_out_guard(key, round_log):
                self._mark_finish(key, "ringout")
                self.hp[key] = 0
        for key in (k1, k2):
            e_logs, e_embeds = corruption.end_of_turn(self, key)
            round_log.extend(e_logs)
            self._round_corruption_embeds.extend(e_embeds)

        if org_key is not None:
            unknown_org.restore_life(self, round_log)

        # Resolve the secret Turbo Wings challenge once per exchange.
        from . import turbo_wings
        await turbo_wings.resolve_pending(self, round_log)
        if self.finished:
            return

        # ── Build round summary (via AttackManager) ───────────────────────────
        lines = am.build_round_summary(
            p1, p2, k1, k2, m1, m2,
            dmg_p1, dmg_p2, matchup_p1, matchup_p2,
            round_log,
            round_names=round_names,
            round_moves=round_moves,
        )

        description = "\n".join(lines)
        if len(description) > 4000:
            description = description[:3950] + "\n… More battle effects omitted."
        result_embed = discord.Embed(description=description, color=discord.Color.dark_embed())
        result_embed.set_author(
            name=f"{round_names[k1]}  Vs.  {round_names[k2]}"
        )
        result_embed.set_footer(
            text=(f"Round {self.round}  •  "
                  f"{b1.get('name','?')} {max(0, self.hp[k1])} HP  •  "
                  f"{b2.get('name','?')} {max(0, self.hp[k2])} HP")
        )
        # ── Update continuous defense & defense lockout ───────────────────────
        for key in (k1, k2):
            if self.moves.get(key) == MOVE_DEFENSE:
                sm.consecutive_defense[key] = sm.consecutive_defense.get(key, 0) + 1
            else:
                sm.consecutive_defense[key] = 0
            if self.defense_locked_turns.get(key, 0) > 0 and self.defense_locked_round.get(key) != self.round:
                self.defense_locked_turns[key] = max(0, self.defense_locked_turns[key] - 1)
        # ── Reset moves ───────────────────────────────────────────────────────
        self.moves = {k1: None, k2: None}
        self.round += 1

        # The raid coordinator collects the exchange and settles the shared
        # boss life, round number, pauses, and outcomes exactly once.
        if getattr(self, "_org_raid", None) is not None:
            self._raid_result_embed = result_embed
            return

        # ── Win condition check ───────────────────────────────────────────────
        if self.hp[k1] <= 0 or self.hp[k2] <= 0:
            await self._send_battle_notice(embed=result_embed)
            for c_embed in self._round_corruption_embeds:
                await self._send_battle_notice(embed=c_embed)
            await self._end_battle()
            return

        if getattr(self, "_org_compressed", False):
            self._org_pause_log.append(f"**Round {self.round-1}** — " + description)
            return

        # ── Stop old panel so stale button clicks can't re-trigger resolution ─
        if self._current_view:
            self._current_view.stop()

        if org_key is not None:
            await self._send_battle_notice(embed=result_embed)
            for c_embed in self._round_corruption_embeds:
                await self._send_battle_notice(embed=c_embed)
            await unknown_org.before_panel(self, self.__resolve_round_body)
            if self.finished:
                return

        # The card reads the next round's state before its first await.
        # Render it while Discord sends the result, then post the next panel.
        card_task = asyncio.create_task(self._battle_card_file())
        try:
            if org_key is None:
                await self._send_battle_notice(embed=result_embed)
                for c_embed in self._round_corruption_embeds:
                    await self._send_battle_notice(embed=c_embed)
            sm = getattr(self, "skills_manager", None) or getattr(self, "original_generation", None)
            if sm and hasattr(sm, "on_turn_start"):
                sm.on_turn_start(self.round)
            await self._prime_npc_move()
            new_view = _InChannelControlPanel(self)
            self._current_view = new_view
            card = await card_task
            if card:
                # Card shows all stats — keep the panel text minimal
                panel_embed = discord.Embed(
                    title=f"⚔️ ROUND {self.round} — Choose your move!",
                    color=discord.Color.dark_embed(),
                )
                panel_embed.set_image(url="attachment://battle.jpg")
                for _ab in (b1, b2):
                    if _ab.get("is_awakened") and _ab.get("image_url"):
                        panel_embed.set_thumbnail(url=_ab["image_url"])
                        break
            else:
                panel_embed = self._status_embed()
            try:
                self.panel_msg = await self.channel.send(embed=panel_embed, file=card, view=new_view)
            except Exception:
                log.warning("Battle card upload failed; posting text controls", exc_info=True)
                self.panel_msg = await self.channel.send(embed=self._status_embed(), view=new_view)
        finally:
            if not card_task.done():
                card_task.cancel()
            await asyncio.gather(card_task, return_exceptions=True)

    # ── Battle card (Pillow image) ────────────────────────────────────────────
    def _stability_max(self, k: str) -> int:
        """Player's starting stability (Defense types start higher)."""
        try:
            from cogs.abilities.type_system import TypeModifiers
            return int(TypeModifiers(self.blades[k]).stability_start)
        except Exception:
            return 100

    async def _battle_card_file(self) -> Optional[discord.File]:
        """Render the round status card as a Discord file.

        Returns None on ANY failure (missing Pillow, render error) so battles
        always fall back to the classic text embed and never break.
        """
        from . import unknown_org
        try:
            from utils.image_generator import render_battle_card, CARD_ENABLED
            from cogs.admin.actions import battle_ui_mode
            if battle_ui_mode() == "classic" or not CARD_ENABLED:
                return None
            p1, p2 = self.players
            k1, k2 = str(p1.id), str(p2.id)
            sm, st = self.stamina_manager, self.status

            def chips(k: str) -> list[str]:
                out: list[str] = []
                if unknown_org.active(self, k):
                    stage = unknown_org.stage(self)
                    out.append(f"STAGE {stage + 1}/4 | {unknown_org.POWERS[stage]:.0%} POWER")
                def safe(fn):
                    try: fn()
                    except Exception: pass
                # First chip, so the active skill reads as the headline rather
                # than being pushed off the end by a long status list.
                safe(lambda: out.append(self.skill_label(k).upper())
                     if self.skill_label(k) else None)
                safe(lambda: out.append(f"SHIELD {st.get_shield(k)}") if st.get_shield(k) else None)
                safe(lambda: out.append(f"BURN x{st.burn_stacks.get(k, 0)}")
                     if st.burn_stacks.get(k, 0) > 0 else None)
                safe(lambda: out.append("SILENCE") if st.is_silenced(k) else None)
                safe(lambda: out.append("INVULN") if st.is_invulnerable(k) else None)
                for stat, lbl in (("attack", "ATK"), ("defense", "DEF")):
                    safe(lambda s=stat, L=lbl: out.append(f"{L} {st.get_buff_bonus(k, s):+d}")
                         if st.get_buff_bonus(k, s) else None)
                safe(lambda: out.append(f"AMP {int(st.dmg_amp_stacks.get(k, 0) * 100)}%")
                     if st.dmg_amp_stacks.get(k, 0) else None)
                safe(lambda: out.append("PIERCE") if st.ignore_defense_turns.get(k, 0) > 0 else None)
                safe(lambda: out.append("TRUE DMG") if st.true_damage_turns.get(k, 0) > 0 else None)
                safe(lambda: out.append("CRIT") if st.guaranteed_crit_turns.get(k, 0) > 0 else None)
                safe(lambda: out.append("DEFLECT") if st.deflect_active.get(k) else None)
                safe(lambda: out.append(f"REFLECT {st.post_rebirth_reflect.get(k, 0)}")
                     if st.post_rebirth_reflect.get(k, 0) else None)
                safe(lambda: out.append(f"SPC +{st.special_boost_flat.get(k, 0)}")
                     if st.special_boost_flat.get(k, 0) else None)
                # engine state: mode + biggest stack counter
                eng = self.ability
                out.extend(eng.dranzer.tags(k))
                from . import turbo_wings
                safe(lambda: out.extend(turbo_wings.tags(self, k)))
                from . import corruption, unknown_rules
                safe(lambda: out.extend(corruption.tags(self, k)))
                safe(lambda: out.append("HP HEAL LOCK") if unknown_rules.healing_locked(self, k) else None)
                safe(lambda: out.append(f"MODE {eng.modes[k]}") if eng.modes.get(k) else None)
                def _stacks():
                    best = max(((n, v) for (kk, n), v in eng.counters.items()
                                if kk == k and v > 0), key=lambda x: x[1], default=None)
                    if best:
                        out.append(f"STACK x{best[1]}")
                safe(_stacks)
                return out

            def side(k: str, member) -> dict:
                from . import corruption
                blade = self.blades.get(k, {})
                cstate = corruption.state_for(self, k)
                aura = (cstate["form"] if corruption.is_corrupted(self, k)
                        and not corruption.is_legacy(self, k) else None)
                if blade.get("story_corrupted"):
                    aura = "CS"
                return {
                    "corruption_aura": aura,
                    "name": getattr(member, "display_name", str(member))[:20],
                    "blade": blade.get("name", "?"),
                    "hp": self.hp.get(k, 0),
                    "max_hp": self.max_hp_per_player.get(k, self.max_hp),
                    "stamina": round(sm.stamina.get(k, 0), 1),
                    "max_stamina": getattr(sm, "max_stamina", {}).get(k, 10) or 10,
                    "gauge": getattr(sm, "gauge", {}).get(k, 0),
                    "gauge_max": SPECIAL_GAUGE_MAX,
                    "stability": getattr(self.stability_manager, "stability", {}).get(k, 0),
                    "stability_max": self._stability_max(k),
                    "infinite_stability": unknown_org.active(self, k),
                    "statuses": chips(k),
                }

            left, right = side(k1, p1), side(k2, p2)
            buf = await _render_worker(render_battle_card, self.round, left, right)
            return discord.File(fp=buf, filename="battle.jpg")
        except Exception:
            return None

    # ── Battle end ────────────────────────────────────────────────────────────

    def _ring_out_guard(self, key: str, logs: list[str]) -> bool:
        """Is this blade really rung out — after it has had its last chance?

        `StabilityManager.check_ring_out` is a pure predicate and the manager
        holds no session or engine reference, so it cannot dispatch anything
        itself. The three ring-out sites in this file are where the session IS
        available, so the hook lives here and all three share it.

        The re-check after firing is the entire point: `on_stability_break`
        rules can respond with `gain_stability`, and a last-chance hook that
        does not re-read the value it was given a chance to change would be
        decoration. This mirrors `on_would_burst` inside `_check_revive`.

        Sharing one helper across all three sites also closes the gap the
        middle site exists to patch — an ability draining stability that only
        some of the checks knew about.
        """
        from . import unknown_org
        if unknown_org.active(self, key):
            return False
        stab = self.stability_manager
        if not stab.check_ring_out(key):
            return False
        try:
            blade = self.blades.get(key, {})
            _, _ = self.ability._fire(
                "on_stability_break", key, self.ability._other_key(key),
                blade, "", "", 0, 0, logs)
        except Exception:                                # noqa: BLE001
            # Swallowed deliberately: a malformed on_stability_break rule must
            # not stop the ring-out being applied. This module has no logger
            # of its own and one debug line does not justify adding one.
            pass
        # Re-read: a rule may have just restored the bar.
        is_out = stab.check_ring_out(key)
        if is_out:
            from . import corruption
            c_logs, c_embeds = corruption.cleanup_on_ringout(self, key)
            logs.extend(c_logs)
            if c_embeds and hasattr(self, "_round_corruption_embeds"):
                self._round_corruption_embeds.extend(c_embeds)
        return is_out

    def _mark_finish(self, key: str, kind: str) -> None:
        """Record HOW this blade went out. First mark wins.

        Stability and stamina both drive HP to 0 to end the fight, so without a
        first-wins rule a blade that rings out on the same round its stamina
        expires could be relabelled by whichever check ran second.
        """
        self.finish_type.setdefault(str(key), kind)

    def finish_for(self, loser_key: str) -> str:
        """The finish that ended it for this player.

        Defaults to a burst: the two special endings mark themselves, so an
        unmarked loss is by definition HP reduced to zero by damage — which is
        exactly what a burst is.
        """
        from utils import ranked as RK
        return self.finish_type.get(str(loser_key), RK.FINISH_BURST)

    async def _end_battle(self) -> None:
        if getattr(self, "_org_raid", None) is not None:
            return  # a lane KO is not an independent battle result
        if self.finished:
            return
        try:
            await self._end_battle_impl()
        except Exception:
            log.exception("Battle result settlement failed (round %s)", self.round)
            await self._send_battle_notice(
                "⚠️ **Battle Error** — combat ended, but the result or rewards could not be "
                "fully recorded. Please report this battle to an administrator.")
        finally:
            # Do not wake the battle driver until the result/payout is finished.
            self._done_event.set()
            if hasattr(self, "corruption_settled"):
                self.corruption_settled.set()

    async def _end_battle_impl(self) -> None:
        if self.finished:
            return
        self.finished = True

        # Publish winner/loser before any awaits; keep battle drivers waiting
        # until settlement completes so the next battle cannot race its payout.
        p1, p2 = self.players
        k1, k2 = str(p1.id), str(p2.id)

        if self.hp[k1] > self.hp[k2]:
            winner, loser = p1, p2
        elif self.hp[k2] > self.hp[k1]:
            winner, loser = p2, p1
        else:
            winner, loser = None, None

        # Expose the result so external systems (tournament mode, the School
        # League's Victory Points) can read it.
        self.winner_id = int(winner.id) if winner else None
        self.loser_id  = int(loser.id)  if loser  else None

        await self._release_skills()

        if self.panel_msg:
            try:
                await self.panel_msg.edit(view=None)
            except Exception:
                log.warning("Could not remove completed battle panel", exc_info=True)
        if self._current_view:
            self._current_view.stop()
            self._current_view = None

        if winner:
            # Guard: member objects can be None/stale if a user left the server
            # mid-battle.  Fallback to blade name so the embed never crashes.
            w_name = getattr(winner, "display_name", None) or self.blades[str(winner.id)]["name"]
            l_name = getattr(loser,  "display_name", None) or self.blades[str(loser.id)]["name"]

            from utils import ranked as RK

            # Combat snapshots are deliberately frozen, but outcome rewards
            # must mutate LIVE profiles. Saving a battle-start snapshot after
            # a Corruption/Avatar upgrade raises a stale-revision error and
            # used to end the session before a result message was sent.
            def award(profile, player, won):
                key = str(player.id)
                stat = "wins" if won else "losses"
                profile[stat] = int(profile.get(stat, 0)) + 1
                profile["coins"] = int(profile.get("coins", 0)) + (COINS_WIN if won else COINS_LOSS)
                streak = 0
                if self.ranked:
                    if won:
                        streak = RK.apply_ranked_win(profile)
                        profile["coins"] += _streak_bonus(streak)
                    else:
                        RK.apply_ranked_loss(profile)
                _bey_xp(profile, self.blades.get(key), won=won)
                if (won and self.payout and winner.id != loser.id
                        and not self._is_npc(winner.id) and not self._is_npc(loser.id)
                        and not getattr(winner, "bot", False) and not getattr(loser, "bot", False)):
                    from utils.boss_unlocks import record_pvp_unlock
                    record_pvp_unlock(profile, self.blades.get(str(loser.id)))
                return copy.deepcopy(profile), streak

            async def settle(player, won):
                if not self.payout or self._is_npc(player.id):
                    profile, streak = award(self._profile_for(player.id), player, won)
                    return profile, streak, 0, False, 0
                profile, streak = await mutate_user(player.id, lambda p: award(p, player, won))
                before = level_from_xp(profile.get("xp", 0))
                level, _, leveled = await asyncio.to_thread(grant_xp, player.id, XP_WIN if won else XP_LOSS)
                return profile, streak, level, leveled, level_up_payout(before, level)

            w_profile, streak, wlvl, w_up, w_coins = await settle(winner, True)
            l_profile, _, llvl, l_up, l_coins = await settle(loser, False)
            streak_bonus = _streak_bonus(streak)

            w_blade  = self.blades[str(winner.id)]
            w_rarity = w_blade.get("rarity", "Common")
            w_tier   = tier_for_score(rank_score_for(w_profile))
            l_tier   = tier_for_score(rank_score_for(l_profile))

            # The rank line only appears on a ranked match. Printing "+25 pts"
            # after a casual battle would advertise a score change that did not
            # happen, which is worse than saying nothing.
            w_rank = (f" | {w_tier[2]} {w_tier[1]} (+{WIN_SCORE} pts)"
                      if self.ranked else "")
            l_rank = (f" | {l_tier[2]} {l_tier[1]} (-{LOSS_SCORE} pts)"
                      if self.ranked else "")
            # The finish type is announced on EVERY battle, not just ranked
            # ones. All three endings used to render as "knocked out", so a
            # ring-out and a burst were indistinguishable to the player who
            # just lost one.
            kind = self.finish_for(str(loser.id))
            self.last_finish = kind
            verb = {"burst": "burst the opponent",
                    "survival": "outlasted the opponent",
                    "ringout": "sent the opponent flying"}.get(kind, "won")
            embed = discord.Embed(
                title=(f"{'🏅 RANKED — ' if self.ranked else ''}"
                       f"{RK.finish_label(kind)} — {w_name} WINS!"),
                description=(
                    f"**{w_blade['name']}** {verb}!"
                    + (f"  *(+{RK.finish_points(kind)} match "
                       f"point{'s' if RK.finish_points(kind) != 1 else ''})*"
                       if self.ranked else "") + "\n\n"
                    f"🌀 **{w_name}** +{XP_WIN} XP → Level **{wlvl}** "
                    f"{f'⬆️ LEVEL UP! +{w_coins:,} 💰 ' if w_up else ''}"
                    f"{w_rank} | +{COINS_WIN} 💰\n"
                    f"💀 **{l_name}** +{XP_LOSS} XP → Level **{llvl}** "
                    f"{f'⬆️ LEVEL UP! +{l_coins:,} 💰 ' if l_up else ''}"
                    f"{l_rank} | +{COINS_LOSS} 💰"
                    + (f"\n\n🔥 **{streak} WIN STREAK!** Bonus: **+{streak_bonus}** 💰"
                       if streak_bonus else
                       (f"\n\n🔥 Win streak: **{streak}**" if streak >= 2 else ""))
                    + ("" if self.ranked else
                       "\n\n*Casual match — no rank score, win rate or streak.*")
                ),
                color=rarity_colour(w_rarity),
            )
        else:
            for pid in (p1.id, p2.id):
                if not self.payout or self._is_npc(pid):
                    continue
                await asyncio.to_thread(grant_xp, pid, XP_LOSS)
                await mutate_user(pid, lambda p: p.update(coins=p.get("coins", 0) + COINS_LOSS))
            embed = discord.Embed(
                title="🤝 DRAW!",
                description="Both blades stopped spinning simultaneously!",
                color=discord.Color.greyple(),
            )

        if self.payout and not self.ranked and winner is not None:
            from utils.corruption_progress import settle_session_win
            try:
                essence = await settle_session_win(self, mode="pvp")
                if essence:
                    embed.add_field(name="Dark Essence", value=f"+{essence}", inline=False)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Corruption win settlement failed")
        if not await self._send_battle_notice(embed=embed):
            await self._send_battle_notice(f"**{embed.title}**\n{embed.description or ''}")

        # Deliver Unknown's warning after the result, before handing off to
        # the next match. Later CS+ activations do not repeat the dialogue.
        from . import corruption
        warning = corruption.awakening_final_dialogue(self)
        if warning is not None:
            await self._send_battle_notice(embed=warning)

        # ── Quest / external system events ────────────────────────────────────
        # Silent when `payout=False`. These drive quests, mastery, achievements
        # and clan wars; firing them for a PvE round would let all four be
        # farmed against an NPC that cannot fight back on its own terms.
        if not self.payout:
            return
        try:
            self.bot.dispatch(
                "beycord_battle_end",
                self.winner_id,
                [int(p1.id), int(p2.id)],
                self.channel.guild.id if self.channel.guild else None,
            )
        except Exception:
            pass

        # Richer, additive event for mastery / achievements / clan wars.
        # Kept separate from beycord_battle_end so existing listeners
        # (quests.py) keep their exact signature.
        try:
            self.bot.dispatch("beycord_battle_blades", {
                "winner_id":   self.winner_id,
                "participants": [int(p1.id), int(p2.id)],
                "blades": {
                    str(p1.id): self.blades.get(str(p1.id), {}).get("name"),
                    str(p2.id): self.blades.get(str(p2.id), {}).get("name"),
                },
                "draw":     self.winner_id is None,
                "guild_id": self.channel.guild.id if self.channel.guild else None,
                "channel":  self.channel,
            })
        except Exception:
            pass

    # ── Public entry-point called by BattleCog ────────────────────────────────

    async def run(self) -> None:
        """Start the battle: announce setup effects, post the first control panel,
        then wait until the battle finishes (driven by button interactions)."""

        # Announce any battle-start setup effects (initial shields, buffs, etc.)
        if self._setup_log:
            setup_embed = discord.Embed(
                title="⚙️ Battle Setup",
                description="\n".join(self._setup_log),
                color=discord.Color.blurple(),
            )
            await self.channel.send(embed=setup_embed)

        # Post the initial status panel with move buttons
        sm = getattr(self, "skills_manager", None) or getattr(self, "original_generation", None)
        if sm and hasattr(sm, "on_turn_start"):
            sm.on_turn_start(self.round)
        await self._prime_npc_move()
        first_view = _InChannelControlPanel(self)
        self._current_view = first_view
        card = await self._battle_card_file()
        if card:
            start_embed = discord.Embed(
                title="⚔️ ROUND 1 — Choose your move!",
                color=discord.Color.dark_embed(),
            )
            start_embed.set_image(url="attachment://battle.jpg")
        else:
            start_embed = self._status_embed("⚔️ Round 1 — Choose your move!")
        try:
            self.panel_msg = await self.channel.send(
                embed=start_embed,
                file=card,
                view=first_view,
            )
        except Exception:
            from . import unknown_org
            if not card or unknown_org.boss_key(self) is None:
                raise
            log.warning("Unknown Org initial battle card upload failed; posting text controls", exc_info=True)
            self.panel_msg = await self.channel.send(
                embed=self._status_embed("⚔️ Round 1 — Choose your move!"),
                view=first_view,
            )

        # Block until _end_battle() sets the event
        await self._done_event.wait()
