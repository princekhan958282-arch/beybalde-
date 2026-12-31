"""
cogs/battle.py
--------------
Discord Cog for the Beyblade battle system.

This file is intentionally thin. All game logic lives in the battle/ package:

  battle/constants.py       — balance knobs, move names, stamina costs
  battle/type_system.py     — TypeModifiers (attack/defense/stamina/balance)
  battle/damage_rules.py    — calc_damage(), resolve_special()
  battle/stamina_manager.py — StaminaManager (costs, regen, Special Gauge)
  battle/ability_engine.py  — AbilityEngine (all ability primitives)
                               New in v2: abilities[] array support,
                               on_attack_or_special trigger, on_hit per-hit
                               procs, shatter stacks, rebirth_ key aliases,
                               execute crits, setup(), deflect_chance,
                               _get_abilities() multi-ability iteration.
  battle/session.py         — BattleSession + InChannelControlPanel
  battle/ui.py              — ChallengeView, BlindDeckPickView, PrivateSlotPickView

The cog is responsible only for:
  1. Command validation (equipped beys, no self-battle, one active battle)
  2. Sending the challenge prompt and waiting for acceptance
  3. Dual-special-move selection for Beyblades that have dual_special=True
     (e.g. Spriggan Requiem — player picks Requiem Whip or Requiem Zone
      before the battle starts; chosen move is written into blade["special_move"])
  4. Starting and cleaning up the BattleSession
  5. Exposing ;forfeit and ;battlestats
"""

import asyncio
import inspect
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

from .session import BattleSession, _bey_xp
from .ui import BlindDeckPickView, ChallengeView, build_vs_reveal_embed

from utils.bey_deck import filled_deck_slots, scoped_profile_for_slot
from utils.database import get_user, get_beyblade, mutate_user, update_user, grant_xp, xp_to_next_level, XP_WIN, XP_LOSS
from utils.embeds import RARITY_EMOJIS, level_badge
from cogs.core.constants import COINS_WIN, COINS_LOSS
from cogs.economy.shop import PARTS_CATALOG


# ── Parts helper ──────────────────────────────────────────────────────────────

def _apply_parts(blade: dict, profile: dict) -> dict:
    """Return a copy of `blade` with its ATTACK / DEFENSE / STAMINA raised to
    the level this player's copy has reached. The original is never mutated.

    Despite the name — kept because several call sites and the tournament cog
    import it — this no longer adds parts. It could not keep doing so:
    `BattleSession` independently loads `part_deltas` from
    `shop.get_part_stat_deltas` and adds them in `_effective_stats`, so every
    equipped part was being counted TWICE in PvP — once here without its
    penalty, and once there with it. Parts now apply exactly once, in the
    session, which is also the only copy that honours `penalty_stat`.

    What it does instead is the thing PvP was missing entirely. Boss, Story and
    every card go through `loadout.effective_blade`, which grows stats along the
    bey's TYPE archetype — attack blades gain attack fastest, defence blades
    defence. PvP did not: it fed the printed stats straight in and relied on
    `get_stat_multiplier`, which at the time was a flat trainer-level scalar
    applied equally to all three stats. So a level-100 Dead Phoenix fought a
    boss at 217/493/289 and a player at 93/187/121, and levelling raised every
    bey's attack at exactly the same rate as its defence whatever its type.
    (That trainer scalar is gone as of v1.23 — `get_stat_multiplier` now
    carries blade mastery only, and trainer level pays coins instead.)

    HP and SPECIAL are deliberately left alone. `session.py` already levels
    those on their own paths (`_level_hp_gain`, `_effective_special`) — HP has
    to, because `hp_system.blade_hp_stat` clamps the HP stat into the blade's
    type band and would throw the growth away.
    """
    from utils.loadout import bey_level_and_stats
    from utils.spin_mode import resolve as resolve_spin

    # A dual-spin blade is mounted one way or the other before anything else:
    # Master Diabolos has different stats, a different type and a different
    # Special per mode, so the mode has to be picked before levels are applied
    # to it. Non-dual blades come back untouched.
    blade = resolve_spin(profile, blade)

    level, levelled = bey_level_and_stats(profile, blade)
    if level <= 1:
        return blade

    new_stats = dict(blade.get("stats", {}))
    for stat in ("attack", "defense", "stamina"):
        if stat in levelled:
            new_stats[stat] = levelled[stat]

    out = dict(blade)
    out["stats"] = new_stats
    out["level"] = level
    return out


# ── Dual-special selection UI ─────────────────────────────────────────────────

class SpecialMoveSelectView(discord.ui.View):
    """
    Shown to a player when their equipped Beyblade has dual_special=True
    (currently only Spriggan Requiem).  The player clicks one of two buttons
    to lock in their special move before the battle begins.
    """

    def __init__(self, player: discord.Member, blade: dict) -> None:
        super().__init__(timeout=60)
        self.player   = player
        self.blade    = blade
        self.chosen   = None            # will be set to the chosen move name

        special_moves: dict = blade.get("special_moves", {})
        for move_name, move_data in special_moves.items():
            button = discord.ui.Button(
                label=move_name,
                style=discord.ButtonStyle.primary,
                custom_id=move_name,
            )
            button.callback = self._make_callback(move_name, move_data)
            self.add_item(button)

    def _make_callback(self, move_name: str, move_data: dict):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.player.id:
                await interaction.response.send_message(
                    "❌ Only the battler can select their special move!", ephemeral=True
                )
                return
            self.chosen = move_name
            # Write the chosen special move into the blade dict so
            # BattleSession / AbilityEngine can read it as blade["special_move"]
            self.blade["special_move"] = move_data
            self.blade["chosen_special"] = move_name
            await interaction.response.edit_message(
                content=(
                    f"✅ **{self.player.display_name}** chose "
                    f"**{move_name}** as their special move!"
                ),
                view=None,
            )
            self.stop()
        return callback

    async def on_timeout(self) -> None:
        """If the player doesn't choose in time, default to the first move."""
        if self.chosen is None:
            special_moves: dict = self.blade.get("special_moves", {})
            if special_moves:
                first_name, first_data = next(iter(special_moves.items()))
                self.chosen                   = first_name
                self.blade["special_move"]    = first_data
                self.blade["chosen_special"]  = first_name
        self.stop()


async def _resolve_dual_special(
    ctx: commands.Context,
    player: discord.Member,
    blade: dict,
) -> None:
    """
    If the blade has dual_special=True, send the player a message with
    special-move selection buttons and wait for them to choose.
    Mutates `blade` in place (sets blade["special_move"] and
    blade["chosen_special"]).

    Called once per player whose blade is flagged as dual_special before
    BattleSession.run() begins.
    """
    if not blade.get("dual_special"):
        return

    special_moves: dict = blade.get("special_moves", {})
    if not special_moves:
        return

    move_descriptions = "\n".join(
        f"• **{name}** — {data.get('description', '')}"
        for name, data in special_moves.items()
    )

    embed = discord.Embed(
        title=f"👑 {blade['name']} — Choose Your Special Move",
        description=(
            f"{player.mention}, your Beyblade has **2 Special Moves**.\n"
            f"Select the one you want to use **before the battle starts**!\n\n"
            f"{move_descriptions}"
        ),
        color=discord.Color.gold(),
    )
    embed.set_thumbnail(url=blade.get("image_url", ""))
    embed.set_footer(text="You have 60 seconds to choose. Defaulting to the first move if time runs out.")

    view = SpecialMoveSelectView(player, blade)
    await ctx.send(embed=embed, view=view)
    await view.wait()


# ── BattleCog ─────────────────────────────────────────────────────────────────

class BattleCog(commands.Cog, name="Battle"):
    """Button-based turn-by-turn Beyblade battles."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot             = bot
        self.active_battles: dict[int, BattleSession] = {}  # user_id → session
        self.pending_picks: set[int] = set()                # user_ids in 1v1 blind pick

    # ── ;battle ──────────────────────────────────────────────────────────────

    @app_commands.command(name="battle", description="Challenge a player with optional Bey level, avatars, and 1v1/3v3 format")
    @app_commands.guild_only()
    @app_commands.describe(player="Player to challenge", bey_level="Set BOTH Beys to this level (blank uses actual levels)",
                           avatars="Allow avatars and their bonuses for both players",
                           format="1v1 (blind-pick 1 of your equipped Deck Beys) or 3v3 Rival (use all 3 Deck slots)")
    async def battle_challenge(self, interaction: discord.Interaction, player: discord.Member,
                     bey_level: Optional[app_commands.Range[int, 1, 100]] = None,
                     avatars: bool = True,
                     format: Literal["1v1", "3v3"] = "1v1") -> None:
        from cogs.ui import invoke
        if format == "3v3":
            await invoke.run_prefix_command(
                interaction, self.rivalbattle, bot=self.bot, visibility=invoke.PUBLIC,
                opponent=player, mode="casual", bey_level=bey_level, avatars=avatars)
            return
        await invoke.run_prefix_command(
            interaction, self.battle, bot=self.bot, visibility=invoke.PUBLIC,
            opponent=player, mode="casual", bey_level=bey_level, avatars=avatars)

    def _any_player_busy(self, *members: discord.Member) -> bool:
        return any(
            m.id in self.active_battles or m.id in self.pending_picks
            for m in members
        )

    async def _validate_pvp_gates(
        self, ctx: commands.Context, opponent: discord.Member,
        mode: str, bey_level: Optional[int], avatars: bool,
    ) -> Optional[bool]:
        """Validate common PvP / Ranked gates; returns `ranked` bool or None if refused."""
        if opponent.bot:
            await ctx.send("❌ You can't battle a bot!")
            return None
        if opponent.id == ctx.author.id:
            await ctx.send("❌ You can't battle yourself!")
            return None

        ranked = str(mode).lower().startswith("rank")
        if bey_level is not None and not 1 <= bey_level <= 100:
            await ctx.send("❌ Bey level must be between 1 and 100.")
            return None
        if ranked and (bey_level is not None or not avatars):
            await ctx.send("❌ Custom Bey levels and avatar rules are available in casual battles only.")
            return None
        if ranked:
            from utils import ranked as RK
            for a, b in ((ctx.author, opponent), (opponent, ctx.author)):
                why = RK.pair_limit_error(await get_user(a.id), b.id, b.display_name)
                if why:
                    prefix = "" if a.id == ctx.author.id else f"{a.display_name}: "
                    await ctx.send(f"❌ {prefix}{why}")
                    return None

        if self._any_player_busy(ctx.author, opponent):
            await ctx.send(
                "⚠️ One of you is already in an active battle! "
                "Finish it before starting a new one."
            )
            return None
        return ranked

    async def _load_validated_1v1_decks(
        self, ctx: commands.Context, opponent: discord.Member, bey_level: Optional[int]
    ) -> Optional[tuple[dict, list[tuple[int, dict]], dict, list[tuple[int, dict]]]]:
        """Load both players' equipped Deck slots and verify each has at least 1 Beyblade for 1v1."""
        c_profile = await get_user(ctx.author.id)
        o_profile = await get_user(opponent.id)
        c_slots = filled_deck_slots(c_profile)
        o_slots = filled_deck_slots(o_profile)

        if not c_slots:
            await ctx.send(
                f"❌ {ctx.author.mention} 1v1 battles require at least **1 Beyblade equipped** in your Deck "
                f"(you currently have **0/3**).\n"
                f"Use `;deck`, `;equip`, or `/inventory` to equip a Beyblade!"
            )
            return None
        if not o_slots:
            await ctx.send(
                f"❌ {opponent.mention} needs at least **1 Beyblade equipped** in their Deck for a 1v1 battle "
                f"(currently **0/3**). Use `;deck` or `;equip` first!"
            )
            return None

        for member, prof, slots in ((ctx.author, c_profile, c_slots), (opponent, o_profile, o_slots)):
            has_levelable = False
            for s_idx, entry in slots:
                _sc, b_raw, cp = scoped_profile_for_slot(prof, entry)
                if not b_raw:
                    await ctx.send(
                        f"❌ {member.display_name}'s Deck Slot {s_idx + 1} (**{entry['name']}**) could not be resolved."
                    )
                    return None
                if cp is None:
                    has_levelable = True
            if bey_level is not None and not has_levelable:
                await ctx.send(
                    f"❌ {member.display_name} only has Boss Copies in their Deck. "
                    "Fixed Bey levels aren't available with boss copies — use actual levels or equip a normal Bey."
                )
                return None

        return c_profile, c_slots, o_profile, o_slots

    @staticmethod
    def _resolve_slot_fighter(profile: dict, slot_entry: dict, bey_level: Optional[int]):
        """Resolve `(blade, scoped_profile, copy_obj)` for one deck slot."""
        scoped, blade_raw, copy_obj = scoped_profile_for_slot(profile, slot_entry)
        if not blade_raw:
            return None, scoped, copy_obj
        if bey_level is not None and copy_obj:
            raise ValueError("Fixed Bey levels aren't available with boss copies. Use actual levels or equip a normal Bey.")
        if copy_obj:
            import copy
            return copy.deepcopy(blade_raw), scoped, copy_obj
        if bey_level is not None:
            from utils.spin_mode import resolve
            blade = resolve(scoped, blade_raw)
        else:
            blade = _apply_parts(blade_raw, scoped)
        return blade, scoped, None

    @commands.command(
        name="battle",
        help=(
            "Challenge another player to a 1v1 Beyblade battle!\n\n"
            "Both players must have at least 1 Beyblade equipped in their Deck (`;deck` or `;equip`).\n"
            "After accepting, both players privately pick 1 of their equipped Deck Beyblades "
            "before the simultaneous reveal and launch.\n"
            "Moves are chosen via buttons visible to everyone in the channel.\n\n"
            "**Moves:**\n"
            "  ⚔️ Attack   — deal damage (costs 1.5 Stamina)\n"
            "  🛡️ Defense  — reduces incoming Attack damage, costs 1.5 Stamina\n"
            "  ⚡ Stamina  — recover +3 Stamina and heal HP equal to 70% of your "
            "Stamina stat (free)\n"
            "  🔋 Charge   — fill Special Gauge by +50 (costs 1 Stamina)\n"
            "  🌟 Special  — powerful move, usable when Special Gauge reaches 150, "
            "costs 3 Stamina\n\n"
            "**Special Gauge:** fills automatically as you attack, defend, use "
            "Stamina, or take damage. Use 🔋 Charge for a fast +50 boost. "
            "When it hits 150 the Special button activates.\n\n"
            "**Dual Special Moves:** Some Beyblades (e.g. Spriggan Requiem) have "
            "TWO special moves. You will be asked to pick one BEFORE the battle "
            "starts. Choose wisely — you cannot change it mid-battle!\n\n"
            "**Counter system:** Attack beats Stamina (1.2× damage!), Stamina beats "
            "Defense.\n"
            "Defense only mitigates Attack damage — it does NOT fully counter it.\n"
            "**Stamina KO:** If your Stamina hits 0, your Beyblade stops spinning — "
            "instant loss!"
        ),
        brief="Challenge a player to a 1v1 battle! ⚔️",
    )
    async def battle(self, ctx: commands.Context, opponent: discord.Member,
                     mode: str = "casual", bey_level: int = None, avatars: bool = True) -> None:
        ranked = await self._validate_pvp_gates(ctx, opponent, mode, bey_level, avatars)
        if ranked is None:
            return

        loaded = await self._load_validated_1v1_decks(ctx, opponent, bey_level)
        if loaded is None:
            return
        _c_profile, c_slots, _o_profile, o_slots = loaded

        matchup_line = (
            f"🔴 **{ctx.author.display_name}** (`{len(c_slots)}/3 Deck Ready`) vs "
            f"🔵 **{opponent.display_name}** (`{len(o_slots)}/3 Deck Ready`)\n"
            "*After acceptance, both players will privately pick 1 Beyblade from their equipped Deck slots.*"
        )

        challenge_embed = discord.Embed(
            title="⚔️ Beyblade Battle Challenge!",
            description=f"{ctx.author.mention} challenges {opponent.mention} to a battle!\n\n{matchup_line}\n\n{opponent.mention}, do you accept?",
            color=discord.Color.red(),
        )

        view = ChallengeView(ctx.author, opponent)
        challenge_embed.add_field(name="Battle rules", value=(
            f"Format: **1v1 (Blind Pick)** · Mode: **{'Ranked' if ranked else 'Casual'}**\n"
            f"Bey level: **{bey_level if bey_level is not None else 'Actual levels'}** (both players)\n"
            f"Avatars: **{'On' if avatars else 'Off'}**"), inline=False)
        msg = await ctx.send(embed=challenge_embed, view=view)
        await view.wait()

        if not view.accepted:
            try:
                await msg.edit(view=None)
            except Exception:
                pass
            return

        try:
            await msg.edit(view=None)
        except Exception:
            pass

        if self._any_player_busy(ctx.author, opponent):
            return await ctx.send(
                "⚠️ One of you entered another active battle before this challenge was accepted."
            )

        self.pending_picks.add(ctx.author.id)
        self.pending_picks.add(opponent.id)
        try:
            reloaded = await self._load_validated_1v1_decks(ctx, opponent, bey_level)
            if reloaded is None:
                return
            c_profile, c_slots, o_profile, o_slots = reloaded

            av_map: dict[int, object] = {}
            if avatars:
                try:
                    from cogs.avatar import avatar_engine as _AE, NULL_BONUSES
                    av_map[ctx.author.id] = await _AE.get_battle_bonuses(ctx.author.id, slot=0, profile=c_profile) or NULL_BONUSES
                    av_map[opponent.id] = await _AE.get_battle_bonuses(opponent.id, slot=0, profile=o_profile) or NULL_BONUSES
                except Exception:
                    pass

            pick_view = BlindDeckPickView(
                [(ctx.author, c_slots), (opponent, o_slots)],
                profiles={ctx.author.id: c_profile, opponent.id: o_profile},
                bey_level=bey_level,
                avatar_bonuses=av_map or None,
            )
            pick_msg = await ctx.send(embed=pick_view.build_embed(), view=pick_view)
            pick_view.message = pick_msg
            await pick_view.wait()

            if not pick_view.is_ready:
                if inspect.iscoroutinefunction(getattr(pick_view, "mark_timed_out", None)):
                    await pick_view.mark_timed_out()
                else:
                    try:
                        await pick_msg.edit(view=None)
                    except Exception:
                        pass
                return

            if inspect.iscoroutinefunction(getattr(pick_view, "mark_revealed", None)):
                await pick_view.mark_revealed()
            else:
                try:
                    await pick_msg.edit(view=None)
                except Exception:
                    pass

            c_slot_idx = pick_view.picks[ctx.author.id]
            o_slot_idx = pick_view.picks[opponent.id]
            c_entry = dict(c_slots)[c_slot_idx]
            o_entry = dict(o_slots)[o_slot_idx]

            try:
                blade1, sp1, _copy1 = self._resolve_slot_fighter(c_profile, c_entry, bey_level)
                blade2, sp2, _copy2 = self._resolve_slot_fighter(o_profile, o_entry, bey_level)
            except ValueError as exc:
                return await ctx.send(f"❌ {exc}")
            if not blade1 or not blade2:
                return await ctx.send("❌ One of the selected Beyblades could not be resolved.")

            vs_embed = await asyncio.to_thread(
                build_vs_reveal_embed, ctx.author, c_profile, c_entry,
                opponent, o_profile, o_entry,
                ranked=ranked,
                bey_level=bey_level,
                avatar_bonuses=av_map or None,
            )
            await ctx.send(embed=vs_embed)

            if blade1.get("dual_special"):
                await _resolve_dual_special(ctx, ctx.author, blade1)
            if blade2.get("dual_special"):
                await _resolve_dual_special(ctx, opponent, blade2)

            slot_profiles = {str(ctx.author.id): sp1, str(opponent.id): sp2}

            if ranked:
                await self._run_ranked_match(ctx, opponent, blade1, blade2, profiles=slot_profiles)
            else:
                session = await BattleSession.create(
                    bot=self.bot, channel=ctx.channel,
                    p1=ctx.author, p2=opponent,
                    blade1=blade1, blade2=blade2, ranked=False,
                    bey_level=bey_level, avatars_enabled=avatars,
                    profiles=slot_profiles,
                )
                self.active_battles[ctx.author.id] = session
                self.active_battles[opponent.id] = session
                await session.run()
                if isinstance(getattr(session, "corruption_settled", None), asyncio.Event):
                    await session.corruption_settled.wait()
        except Exception as e:
            import traceback
            print(f"Battle session error: {e}")
            traceback.print_exc()
            await ctx.send("⚠️ An error occurred during the battle. The battle has been ended.")
        finally:
            self.pending_picks.discard(ctx.author.id)
            self.pending_picks.discard(opponent.id)
            self.active_battles.pop(ctx.author.id, None)
            self.active_battles.pop(opponent.id,   None)

    @commands.command(
        name="rivalbattle",
        aliases=["rival", "3v3", "deckbattle"],
        help=(
            "Challenge a player to a Beyblade Burst 3-on-3 Rival Battle!\n\n"
            "Both bladers must have all 3 unique Deck slots equipped (`;deck`).\n"
            "Fights run Slot 1 → Slot 2 → Slot 3 (looping if tied) using Burst scoring "
            "(Burst = 2 pts, Ring-Out / Survival = 1 pt; first to 3 points wins).\n"
            "Pass `ranked` as the second argument for a Ranked 3-on-3 match."
        ),
        brief="3-on-3 Beyblade Burst Rival battle! 🌀",
    )
    async def rivalbattle(
        self, ctx: commands.Context, opponent: discord.Member,
        mode: str = "casual", bey_level: int = None, avatars: bool = True,
    ) -> None:
        ranked = await self._validate_pvp_gates(ctx, opponent, mode, bey_level, avatars)
        if ranked is None:
            return

        c_profile = await get_user(ctx.author.id)
        o_profile = await get_user(opponent.id)
        c_slots = filled_deck_slots(c_profile)
        o_slots = filled_deck_slots(o_profile)

        if len(c_slots) < 3:
            return await ctx.send(
                f"❌ {ctx.author.mention} Rival 3-on-3 battles require **all 3 Deck Slots** filled "
                f"(you currently have **{len(c_slots)}/3**).\n"
                f"Use `;deck` or `/inventory` to set Slots 1, 2, and 3!"
            )
        if len(o_slots) < 3:
            return await ctx.send(
                f"❌ {opponent.mention} needs **all 3 Deck Slots** filled for a Rival 3-on-3 battle "
                f"(currently **{len(o_slots)}/3**). Use `;deck` first!"
            )

        team1: list[tuple[int, dict, dict, dict]] = []
        team2: list[tuple[int, dict, dict, dict]] = []
        try:
            for member, prof, slots, dest in (
                (ctx.author, c_profile, c_slots, team1),
                (opponent, o_profile, o_slots, team2),
            ):
                for s_idx, entry in slots:
                    blade, scoped, _ = self._resolve_slot_fighter(prof, entry, bey_level)
                    if not blade:
                        return await ctx.send(
                            f"❌ {member.display_name}'s Deck Slot {s_idx + 1} (**{entry['name']}**) could not be resolved."
                        )
                    dest.append((s_idx, entry, blade, scoped))
        except ValueError as exc:
            return await ctx.send(f"❌ {exc}")

        def fmt_lineup(team):
            return "\n".join(
                f"`Slot {s_idx + 1}` {RARITY_EMOJIS.get(b.get('rarity', 'Common'), '')} **{b['name']}**"
                for s_idx, _e, b, _p in team
            )

        challenge_embed = discord.Embed(
            title="🌀 Beyblade Burst — 3-on-3 Rival Challenge!",
            description=(
                f"{ctx.author.mention} challenges {opponent.mention} to a **3-on-3 Rival Battle**!\n\n"
                f"*Order: Slot 1 → Slot 2 → Slot 3 · First to **3 points** wins "
                f"(💥 Burst = 2, 🌀 Ring-Out / ⏳ Survival = 1)*"
            ),
            color=discord.Color.gold() if ranked else discord.Color.red(),
        )
        challenge_embed.add_field(name=f"🔴 {ctx.author.display_name}", value=fmt_lineup(team1), inline=True)
        challenge_embed.add_field(name=f"🔵 {opponent.display_name}", value=fmt_lineup(team2), inline=True)
        challenge_embed.add_field(
            name="Battle rules",
            value=(
                f"Format: **3-on-3 Rival** · Mode: **{'Ranked' if ranked else 'Casual'}**\n"
                f"Bey level: **{bey_level if bey_level is not None else 'Actual levels'}** · "
                f"Avatars: **{'On' if avatars else 'Off'}**"
            ),
            inline=False,
        )

        view = ChallengeView(ctx.author, opponent)
        msg = await ctx.send(embed=challenge_embed, view=view)
        await view.wait()
        if not view.accepted:
            await msg.edit(view=None)
            return
        await msg.edit(view=None)

        if self._any_player_busy(ctx.author, opponent):
            return await ctx.send(
                "⚠️ One of you entered another active battle before this challenge was accepted."
            )

        self.pending_picks.add(ctx.author.id)
        self.pending_picks.add(opponent.id)
        try:
            await self._run_rival_match(
                ctx, opponent, team1, team2,
                ranked=ranked, bey_level=bey_level, avatars=avatars,
            )
        except Exception as e:
            import traceback
            print(f"Rival battle error: {e}")
            traceback.print_exc()
            await ctx.send("⚠️ An error occurred during the Rival battle. The match has been ended.")
        finally:
            self.pending_picks.discard(ctx.author.id)
            self.pending_picks.discard(opponent.id)
            self.active_battles.pop(ctx.author.id, None)
            self.active_battles.pop(opponent.id, None)

    async def _ranked_rounds(self, ctx, me, them, blade1, blade2,
                             pts: dict, history: list, max_rounds: int,
                             *, profiles: dict = None) -> list:
        """Play rounds until somebody reaches the target or the cap is hit."""
        from utils import ranked as RK

        round_no = 0
        sessions = []
        while (max(pts.values()) < RK.MATCH_TARGET) and round_no < max_rounds:
            round_no += 1
            await ctx.send(embed=discord.Embed(
                title=f"🏅 Ranked — Round {round_no}",
                description=(f"**{me.display_name}** {pts[me.id]} — "
                             f"{pts[them.id]} **{them.display_name}**\n"
                             f"First to **{RK.MATCH_TARGET}** points wins."),
                colour=0xF1C40F))

            session = await BattleSession.create(
                bot=self.bot, channel=ctx.channel, p1=me, p2=them,
                blade1=blade1, blade2=blade2, ranked=True,
                profiles=profiles,
            )
            self.active_battles[me.id] = session
            self.active_battles[them.id] = session
            try:
                await session.run()
            finally:
                self.active_battles.pop(me.id, None)
                self.active_battles.pop(them.id, None)

            if isinstance(getattr(session, "corruption_settled", None), asyncio.Event):
                await session.corruption_settled.wait()
                sessions.append(session)
            winner_id = getattr(session, "winner_id", None)
            if not winner_id:
                history.append(f"R{round_no}: 🤝 draw — no points")
                continue
            loser_id = them.id if winner_id == me.id else me.id
            kind = session.finish_for(str(loser_id))
            gained = RK.finish_points(kind)
            pts[winner_id] += gained
            who = me if winner_id == me.id else them
            history.append(f"R{round_no}: {RK.finish_label(kind)} — "
                           f"**{who.display_name}** +{gained}")
        return sessions

    async def _run_ranked_match(self, ctx, opponent, blade1, blade2,
                                *, profiles: dict = None) -> None:
        """First to RK.MATCH_TARGET points across as many rounds as it takes."""
        from utils import ranked as RK
        from utils.database import mutate_user
        from cogs.avatar import avatar_skills as AS

        me, them = ctx.author, opponent
        pts = {me.id: 0, them.id: 0}
        history: list[str] = []

        MAX_ROUNDS = 9

        try:
            sessions = await self._ranked_rounds(ctx, me, them, blade1, blade2,
                                      pts, history, MAX_ROUNDS, profiles=profiles)
        finally:
            pass

        # ── Match result ──────────────────────────────────────────────────────
        if pts[me.id] == pts[them.id]:
            winner, loser = None, None
        elif pts[me.id] > pts[them.id]:
            winner, loser = me, them
        else:
            winner, loser = them, me

        e = discord.Embed(
            title=("🏅 RANKED MATCH — DRAW" if winner is None
                   else f"🏅 RANKED MATCH — {winner.display_name} WINS"),
            description=(f"**{me.display_name}** {pts[me.id]} — "
                         f"{pts[them.id]} **{them.display_name}**\n\n"
                         + "\n".join(history)),
            colour=0x99AAB5 if winner is None else 0x2ECC71)

        if winner is not None:
            w_streak = await mutate_user(winner.id, RK.apply_ranked_win)
            await mutate_user(loser.id, RK.apply_ranked_loss)
            from utils.ranks import WIN_SCORE, LOSS_SCORE
            e.add_field(name="Ladder",
                        value=f"**{winner.display_name}** +{WIN_SCORE} rank "
                              f"score · streak **{w_streak}**\n"
                              f"**{loser.display_name}** −{LOSS_SCORE}",
                        inline=False)

        if winner and sessions and not any(getattr(s, "corruption_forfeit", False) for s in sessions):
            from utils.corruption_progress import settle_session_win
            winning_round = next((s for s in reversed(sessions) if s.winner_id == winner.id), None)
            if winning_round:
                essence = await settle_session_win(winning_round, mode="ranked")
                if essence:
                    e.add_field(name="Dark Essence", value=f"+{essence}", inline=False)

        for a, b in ((me, them), (them, me)):
            try:
                await mutate_user(a.id, lambda p, _b=b: RK.record_pair_match(p, _b.id))
            except Exception:                            # noqa: BLE001
                pass
        left = RK.pair_remaining(await get_user(me.id), them.id)
        e.set_footer(text=f"{left} ranked match(es) left against "
                          f"{them.display_name} today.")
        await ctx.send(embed=e)

    async def _run_rival_match(
        self, ctx, opponent: discord.Member,
        team1: list, team2: list,
        *, ranked: bool = False, bey_level: Optional[int] = None, avatars: bool = True,
    ) -> None:
        """Beyblade Burst 3-on-3 Rival match: Slots 1->2->3 (cycling on ties) to 3 points."""
        import copy
        from utils import ranked as RK
        from utils.boss_unlocks import record_pvp_unlock
        from utils.ranks import WIN_SCORE, LOSS_SCORE

        me, them = ctx.author, opponent
        pts = {me.id: 0, them.id: 0}
        history: list[str] = []
        fought_blades: dict[int, dict[str, dict]] = {me.id: {}, them.id: {}}
        dual_picked: dict[tuple[int, int], bool] = {}
        MAX_ROUNDS = 9

        round_no = 0
        sessions = []
        while (max(pts.values()) < RK.MATCH_TARGET) and round_no < MAX_ROUNDS:
            round_no += 1
            slot_idx = (round_no - 1) % 3
            _, _e1, b1, sp1 = team1[slot_idx]
            _, _e2, b2, sp2 = team2[slot_idx]

            for member, blade in ((me, b1), (them, b2)):
                if blade.get("dual_special") and not dual_picked.get((member.id, slot_idx)):
                    await _resolve_dual_special(ctx, member, blade)
                    dual_picked[(member.id, slot_idx)] = True

            fought_blades[me.id][b1["name"]] = b1
            fought_blades[them.id][b2["name"]] = b2

            r1 = RARITY_EMOJIS.get(b1.get("rarity", "Common"), "")
            r2 = RARITY_EMOJIS.get(b2.get("rarity", "Common"), "")
            await ctx.send(embed=discord.Embed(
                title=f"{'🏅 RANKED ' if ranked else '🌀 '}Rival 3v3 — Round {round_no} (Slot {slot_idx + 1})",
                description=(
                    f"{r1} **{b1['name']}** ({me.display_name}) vs "
                    f"{r2} **{b2['name']}** ({them.display_name})\n\n"
                    f"**Score:** {me.display_name} `{pts[me.id]}` — `{pts[them.id]}` {them.display_name} "
                    f"*(First to {RK.MATCH_TARGET})*"
                ),
                colour=0xF1C40F if ranked else discord.Color.gold(),
            ))

            session = await BattleSession.create(
                bot=self.bot, channel=ctx.channel,
                p1=me, p2=them,
                blade1=copy.deepcopy(b1), blade2=copy.deepcopy(b2),
                ranked=ranked, spend_energy=ranked, payout=False,
                bey_level=bey_level, avatars_enabled=avatars,
                profiles={str(me.id): sp1, str(them.id): sp2},
            )
            self.active_battles[me.id] = session
            self.active_battles[them.id] = session
            try:
                await session.run()
            finally:
                self.active_battles.pop(me.id, None)
                self.active_battles.pop(them.id, None)

            if isinstance(getattr(session, "corruption_settled", None), asyncio.Event):
                await session.corruption_settled.wait()
                sessions.append(session)
            winner_id = getattr(session, "winner_id", None)
            if not winner_id:
                history.append(f"R{round_no} [Slot {slot_idx + 1}]: 🤝 Draw (`{b1['name']}` vs `{b2['name']}`) — 0 pts")
                continue
            loser_id = them.id if winner_id == me.id else me.id
            kind = session.finish_for(str(loser_id))
            gained = RK.finish_points(kind)
            pts[winner_id] += gained
            who = me if winner_id == me.id else them
            win_blade = b1["name"] if winner_id == me.id else b2["name"]
            history.append(
                f"R{round_no} [Slot {slot_idx + 1}]: {RK.finish_label(kind)} — "
                f"**{who.display_name}** (`{win_blade}`) +{gained}"
            )

        if pts[me.id] == pts[them.id]:
            winner, loser = None, None
        elif pts[me.id] > pts[them.id]:
            winner, loser = me, them
        else:
            winner, loser = them, me

        if winner is not None:
            enemy_blades = list(fought_blades[loser.id].values())
            def settle_win(p):
                p["wins"] = p.get("wins", 0) + 1
                p["coins"] = p.get("coins", 0) + COINS_WIN
                for bl in fought_blades[winner.id].values():
                    _bey_xp(p, bl, won=True)
                for ob in enemy_blades:
                    record_pvp_unlock(p, ob)
                return RK.apply_ranked_win(p) if ranked else 0

            def settle_loss(p):
                p["losses"] = p.get("losses", 0) + 1
                p["coins"] = p.get("coins", 0) + COINS_LOSS
                for bl in fought_blades[loser.id].values():
                    _bey_xp(p, bl, won=False)
                if ranked:
                    RK.apply_ranked_loss(p)

            w_streak = await mutate_user(winner.id, settle_win)
            await mutate_user(loser.id, settle_loss)
            await asyncio.to_thread(grant_xp, winner.id, XP_WIN)
            await asyncio.to_thread(grant_xp, loser.id, XP_LOSS)
        else:
            w_streak = 0
            for member in (me, them):
                def settle_draw(p, _m=member):
                    p["coins"] = p.get("coins", 0) + COINS_LOSS
                    for bl in fought_blades[_m.id].values():
                        _bey_xp(p, bl, won=False)
                await mutate_user(member.id, settle_draw)
                await asyncio.to_thread(grant_xp, member.id, XP_LOSS)

        embed = discord.Embed(
            title=(
                f"{'🏅 RANKED ' if ranked else '🌀 '}RIVAL 3-ON-3 — DRAW"
                if winner is None
                else f"{'🏅 RANKED ' if ranked else '🌀 '}RIVAL 3-ON-3 — {winner.display_name} WINS!"
            ),
            description=(
                f"**{me.display_name}** `{pts[me.id]}` — `{pts[them.id]}` **{them.display_name}**\n\n"
                + "\n".join(history)
            ),
            colour=0x99AAB5 if winner is None else 0x2ECC71,
        )
        if winner is not None:
            embed.add_field(
                name="Rewards",
                value=(
                    f"🏆 **{winner.display_name}**: +{COINS_WIN} 💰 · +{XP_WIN} XP\n"
                    f"💀 **{loser.display_name}**: +{COINS_LOSS} 💰 · +{XP_LOSS} XP"
                ),
                inline=False,
            )
            if ranked:
                embed.add_field(
                    name="Ladder",
                    value=(
                        f"**{winner.display_name}** +{WIN_SCORE} rank score · streak **{w_streak}**\n"
                        f"**{loser.display_name}** −{LOSS_SCORE}"
                    ),
                    inline=False,
                )

        if winner and sessions and not any(getattr(s, "corruption_forfeit", False) for s in sessions):
            from utils.corruption_progress import settle_session_win
            essence = 0
            for winning_round in reversed(sessions):
                if winning_round.winner_id == winner.id:
                    essence += await settle_session_win(winning_round, mode="ranked" if ranked else "pvp")
            if essence:
                embed.add_field(name="Dark Essence", value=f"+{essence}", inline=False)

        if ranked:
            for a, b in ((me, them), (them, me)):
                try:
                    await mutate_user(a.id, lambda p, _b=b: RK.record_pair_match(p, _b.id))
                except Exception:                            # noqa: BLE001
                    pass
            left = RK.pair_remaining(await get_user(me.id), them.id)
            embed.set_footer(text=f"{left} ranked match(es) left against {them.display_name} today.")

        await ctx.send(embed=embed)
        try:
            self.bot.dispatch(
                "beycord_battle_end",
                int(winner.id) if winner else None,
                [int(me.id), int(them.id)],
                ctx.channel.guild.id if ctx.channel.guild else None,
            )
        except Exception:
            pass

    # ── ;forfeit ─────────────────────────────────────────────────────────────

    @commands.command(
        name="forfeit",
        help="Forfeit your current battle. You will take a loss.",
        brief="Give up your current battle.",
    )
    async def forfeit(self, ctx: commands.Context) -> None:
        session = self.active_battles.get(ctx.author.id)

        if not session:
            return await ctx.send("❌ You are not in an active battle.")
        if not session.is_player(ctx.author):
            return await ctx.send("❌ You are not a participant in the current battle.")

        # Check if battle is already over
        if session.hp.get(str(ctx.author.id), 0) <= 0:
            return await ctx.send("❌ The battle is already over!")

        key = str(ctx.author.id)
        raid = getattr(session, "_org_raid", None)
        if raid is not None:
            if not raid.forfeit(key):
                return await ctx.send("You can forfeit the raid only during move selection.")
            return await ctx.send(f"🏳️ **{ctx.author.display_name}** forfeits their raid challenge. The remaining party can continue.")
        session.corruption_forfeit = True
        session.hp[key] = 0
        await ctx.send(f"🏳️ **{ctx.author.display_name}** forfeits the battle!")
        try:
            await session._end_battle()
        except Exception as e:
            import traceback
            print(f"Forfeit end_battle error: {e}")
            traceback.print_exc()

    # ── ;battlestats ──────────────────────────────────────────────────────────

    @commands.command(
        name="battlestats",
        aliases=["bs"],
        help="Show your win/loss record and trainer level.",
        brief="Show your battle record.",
    )
    async def battlestats(
        self, ctx: commands.Context, member: discord.Member = None
    ) -> None:
        target  = member or ctx.author
        profile = await get_user(target.id)
        # Safely unpack xp_to_next_level return value
        try:
            lvl_xp_result = xp_to_next_level(profile.get("xp", 0))
            if len(lvl_xp_result) == 3:
                lvl, xp_needed, xp_prog = lvl_xp_result
            else:
                lvl = lvl_xp_result[0] if len(lvl_xp_result) > 0 else 1
                xp_needed = lvl_xp_result[1] if len(lvl_xp_result) > 1 else 100
                xp_prog = lvl_xp_result[2] if len(lvl_xp_result) > 2 else 0
        except Exception as e:
            print(f"xp_to_next_level error: {e}")
            lvl, xp_needed, xp_prog = 1, 100, 0

        badge = level_badge(lvl)

        blade_name = profile.get("active_beyblade") or "None equipped"

        embed = discord.Embed(
            title=f"{badge} {target.display_name}'s Battle Record",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="🏆 Wins",    value=str(profile.get("wins",   0)), inline=True)
        embed.add_field(name="💀 Losses",  value=str(profile.get("losses", 0)), inline=True)
        embed.add_field(name="⚡ Level",   value=f"{lvl}", inline=True)
        embed.add_field(name="📊 XP",      value=f"{xp_prog}/{xp_needed}", inline=True)
        embed.add_field(name="🌀 Equipped", value=blade_name, inline=True)
        embed.set_thumbnail(url=target.display_avatar.url)
        await ctx.send(embed=embed)


# ── Cog loader ────────────────────────────────────────────────────────────────

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BattleCog(bot))
