"""Discord commands and slash hub for the standalone Bit Beast battle system."""

from __future__ import annotations

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.avatar import avatar_engine
from cogs.avatar.avatar_collection import stars as card_stars
from cogs.avatar.avatar_utils import is_renderable_image
from utils.avatar_info_card import resolve_avatar_image_url
from utils.database import get_user, mutate_user

from . import abilities, progression
from .engine import BitBeastBattle, SideState
from .moves import MOVES
from .species import SPECIES, all_species, get_species
from .views import (
    BitBeastBattleView,
    ChallengeView,
    MoveTeacherView,
    build_battle_embed,
    build_dex_embed,
    build_moveset_embed,
    format_types,
    render_bitbeast_card_file,
)


async def _card_thumb(avatar_id: str, bot=None) -> Optional[str]:
    card = avatar_engine.get_avatar(avatar_id)
    if isinstance(card, dict):
        raw = card.get("image") or card.get("url")
        if raw:
            resolved = await resolve_avatar_image_url(bot, raw)
            if resolved and is_renderable_image(resolved):
                return resolved
    return None


def _parse_battle_flags(args: tuple[str, ...]) -> tuple[Optional[str], bool]:
    mode: Optional[str] = None
    equal = False
    for raw in args:
        tok = raw.strip().lower()
        if tok in ("1v1", "1"):
            mode = "1v1"
        elif tok in ("3v3", "3"):
            mode = "3v3"
        elif tok in ("equal", "lv100", "100", "fair"):
            equal = True
    return mode, equal


def parse_team_tokens(tokens: tuple[str, ...]) -> list[str]:
    """Parse space-separated Bit Beast names (including 2-word names) into IDs."""
    ids: list[str] = []
    i = 0
    while i < len(tokens):
        matched = None
        if i + 1 < len(tokens):
            matched = get_species(f"{tokens[i]} {tokens[i + 1]}")
            if matched:
                i += 2
        if not matched:
            matched = get_species(tokens[i])
            if not matched:
                raise ValueError(f"Unknown Bit Beast: `{tokens[i]}`.")
            i += 1
        if matched.avatar_id not in ids:
            ids.append(matched.avatar_id)
    return ids


def _create_ai_battle_view(
    user_id: int,
    display_name: str,
    prof: dict,
    *,
    req_mode: Optional[str] = None,
    equal: bool = False,
    bot=None,
) -> tuple[BitBeastBattle, BitBeastBattleView]:
    owned = progression.owned_bitbeast_ids(prof)
    max_team = 1 if req_mode == "1v1" else (3 if (req_mode == "3v3" or len(owned) >= 2) else 1)
    mode = "3v3" if max_team == 3 and len(owned) >= 2 else "1v1"
    p_units = progression.build_battle_units(prof, max_team=max_team, equal_lv100=equal)
    ai_lvl = 100 if equal else max(u.level for u in p_units)
    ai_units = progression.build_ai_units(len(p_units), level=ai_lvl)
    battle = BitBeastBattle(
        SideState(player_id=user_id, display_name=display_name, team=p_units),
        SideState(player_id=0, display_name="Bit Beast AI", team=ai_units, is_ai=True),
        mode=mode,
        equal_level=equal,
    )
    view = BitBeastBattleView(
        battle,
        on_finish=lambda b: _record_rewards(b, win_xp=40, lose_xp=15),
        bot=bot,
    )
    return battle, view


async def _record_rewards(
    battle: BitBeastBattle,
    *,
    win_xp: int,
    lose_xp: int,
) -> str:
    """Persist wins/losses and Bit Beast XP after a completed battle."""
    notes: list[str] = []
    for side_num in (1, 2):
        side = battle.side(side_num)
        if side.is_ai:
            continue
        won = battle.winner == side_num
        xp = win_xp if won else lose_xp
        part_ids = [u.avatar_id for u in side.team]
        lvl_ups: list[tuple[str, int, int]] = []

        def _mut(prof: dict, _won=won, _ids=part_ids, _xp=xp) -> None:
            res = progression.record_battle_result(
                prof, won=_won, participant_ids=_ids, xp_gain=_xp
            )
            lvl_ups.extend(res["level_ups"])

        await mutate_user(side.player_id, _mut)
        up_str = ", ".join(f"{SPECIES[aid].name} Lv.{new}" for aid, _, new in lvl_ups)
        tag = f"+{xp} XP" + (f" (Level Up: {up_str}!)" if up_str else "")
        notes.append(f"{side.display_name}: {tag}")
    return " | ".join(notes)


class BitBeastHubView(discord.ui.View):
    """Interactive `/bitbeast` slash hub."""

    def __init__(self, user_id: int, owned_ids: list[str], *, bot=None) -> None:
        super().__init__(timeout=120)
        self.user_id = user_id
        self.owned_ids = owned_ids
        self.bot = bot

        dex_opts = [
            discord.SelectOption(
                label=sp.name,
                value=sp.avatar_id,
                description=" / ".join(sp.types),
            )
            for sp in all_species()
        ]
        dex_sel = discord.ui.Select(placeholder="Inspect Bit Beast Dex...", options=dex_opts, row=0)
        dex_sel.callback = self._on_dex
        self.add_item(dex_sel)

        if owned_ids:
            teach_opts = [
                discord.SelectOption(
                    label=f"Teach Moves: {SPECIES[aid].name}",
                    value=aid,
                )
                for aid in owned_ids
            ]
            teach_sel = discord.ui.Select(
                placeholder="Edit 4 Equipped Moves (14 available)...",
                options=teach_opts,
                row=1,
            )
            teach_sel.callback = self._on_teach
            self.add_item(teach_sel)

    @discord.ui.button(label="Battle AI Trainer", style=discord.ButtonStyle.success, emoji="⚔️", row=2)
    async def battle_ai_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Run `/bitbeast` to start your own battle!", ephemeral=True)
            return
        prof = await get_user(self.user_id)
        owned = progression.owned_bitbeast_ids(prof)
        if not owned:
            await interaction.response.send_message(
                "You don't own any Bit Beasts yet! Unlock one first from packs or `;bitbeasts`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        battle, view = _create_ai_battle_view(
            self.user_id, interaction.user.display_name, prof, bot=self.bot
        )
        card = await render_bitbeast_card_file(battle, self.bot)
        kwargs: dict = {
            "embed": build_battle_embed(battle, has_card=card is not None),
            "view": view,
        }
        if card is not None:
            kwargs["file"] = card
        view.message = await interaction.followup.send(wait=True, **kwargs)

    async def _on_dex(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        aid = interaction.data["values"][0]  # type: ignore[index]
        sp = SPECIES[aid]
        prof = await get_user(interaction.user.id)
        lvl, _ = progression.get_level_info(prof, aid)
        st = card_stars(prof, aid)
        eq = progression.get_moveset(prof, aid)
        thumb = await _card_thumb(aid, self.bot)
        embed = build_dex_embed(sp, level=lvl, stars=st, equipped=eq, thumb_url=thumb)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _on_teach(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Run `/bitbeast` or `;bbmoves` yourself.", ephemeral=True)
            return
        aid = interaction.data["values"][0]  # type: ignore[index]
        sp = SPECIES[aid]
        prof = await get_user(self.user_id)
        equipped = progression.get_moveset(prof, aid)
        view = MoveTeacherView(self.user_id, sp, equipped)
        await interaction.response.send_message(
            embed=build_moveset_embed(sp, equipped), view=view, ephemeral=True
        )


class BitBeastBattleCog(commands.Cog):
    """Pokémon-style Bit Beast Battle commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="bbdex")
    async def bbdex_cmd(self, ctx: commands.Context, *, name: str = "") -> None:
        """Inspect base stats, dual typing, Ability, and 14-move learnset for Bit Beasts."""
        if not name.strip():
            embed = discord.Embed(
                title="📘 Bit Beast Pokémon Dex",
                description="Use `;bbdex <name>` to inspect a Bit Beast's 14 moves and scaled stats.",
                color=discord.Color.teal(),
            )
            for sp in all_species():
                ab = abilities.get_ability(sp.ability_key)
                bst = sp.hp + sp.atk + sp.def_ + sp.spa + sp.spd + sp.spe
                embed.add_field(
                    name=f"{sp.name} ({format_types(sp.types)}) — BST {bst}",
                    value=(
                        f"`HP {sp.hp} | ATK {sp.atk} | DEF {sp.def_} | SPA {sp.spa} | SPD {sp.spd} | SPE {sp.spe}`\n"
                        f"Ability: **{ab.name}** — {ab.summary}"
                    ),
                    inline=False,
                )
            await ctx.send(embed=embed)
            return

        sp = get_species(name)
        if not sp:
            await ctx.send("Unknown Bit Beast. Choose from: Dragoon, Dranzer, Driger, Wonder Valkyrie, Omega Whisper.")
            return
        prof = await get_user(ctx.author.id)
        lvl, _ = progression.get_level_info(prof, sp.avatar_id)
        st = card_stars(prof, sp.avatar_id)
        eq = progression.get_moveset(prof, sp.avatar_id)
        thumb = await _card_thumb(sp.avatar_id, self.bot)
        embed = build_dex_embed(sp, level=lvl, stars=st, equipped=eq, thumb_url=thumb)
        await ctx.send(embed=embed)

    @commands.command(name="bbteam")
    async def bbteam_cmd(self, ctx: commands.Context, *slots: str) -> None:
        """View or configure your up-to-3 Bit Beast battle team."""
        prof = await get_user(ctx.author.id)
        owned = progression.owned_bitbeast_ids(prof)
        if not owned:
            await ctx.send("You don't own any Bit Beasts yet! Check `;bitbeasts` or open avatar packs.")
            return

        if slots:
            try:
                chosen_ids = parse_team_tokens(slots)

                def _mut(p: dict) -> None:
                    progression.set_team_ids(p, chosen_ids)
                await mutate_user(ctx.author.id, _mut)
            except ValueError as exc:
                await ctx.send(f"❌ {exc}")
                return
            prof = await get_user(ctx.author.id)

        team_ids = progression.get_team_ids(prof)
        state = progression.ensure_state(prof)
        embed = discord.Embed(
            title=f"⚡ {ctx.author.display_name}'s Bit Beast Team",
            description=(
                f"Record: **{state['wins']}W - {state['losses']}L**\n"
                f"Owned Bit Beasts: {', '.join(SPECIES[a].name for a in owned)}"
            ),
            color=discord.Color.blurple(),
        )
        for idx, aid in enumerate(team_ids, start=1):
            sp = SPECIES[aid]
            lvl, xp = progression.get_level_info(prof, aid)
            need = progression.xp_for_next_level(lvl)
            xp_txt = "MAX" if lvl >= progression.MAX_LEVEL else f"{xp}/{need} XP"
            eq = progression.get_moveset(prof, aid)
            mv_names = ", ".join(MOVES[k].name for k in eq)
            embed.add_field(
                name=f"Slot {idx}: {sp.name} (Lv.{lvl} • {xp_txt})",
                value=f"{format_types(sp.types)}\nMoves: {mv_names}",
                inline=False,
            )
        embed.set_footer(text="Reorder up to 3 slots: ;bbteam dragoon dranzer driger | Teach moves: ;bbmoves <name>")
        await ctx.send(embed=embed)

    @commands.command(name="bbmoves", aliases=["bbteach"])
    async def bbmoves_cmd(self, ctx: commands.Context, *, name: str = "") -> None:
        """Swap any 4 of a Bit Beast's 14 unlocked moves."""
        prof = await get_user(ctx.author.id)
        owned = progression.owned_bitbeast_ids(prof)
        if not name.strip():
            if not owned:
                await ctx.send("Usage: `;bbmoves <bitbeast>` (you don't own any Bit Beasts yet).")
                return
            sp = SPECIES[owned[0]]
        else:
            sp = get_species(name)
            if not sp:
                await ctx.send("Unknown Bit Beast. Choose from: Dragoon, Dranzer, Driger, Wonder Valkyrie, Omega Whisper.")
                return

        if sp.avatar_id not in owned:
            await ctx.send(f"You don't own **{sp.name}** yet! Inspect its moves anytime with `;bbdex {sp.name}`.")
            return

        equipped = progression.get_moveset(prof, sp.avatar_id)
        view = MoveTeacherView(ctx.author.id, sp, equipped)
        await ctx.send(embed=build_moveset_embed(sp, equipped), view=view)

    @commands.command(name="bbbattle")
    async def bbbattle_cmd(
        self,
        ctx: commands.Context,
        opponent: Optional[discord.Member] = None,
        *flags: str,
    ) -> None:
        """Start a Pokémon-style Bit Beast battle vs AI (`;bbbattle`) or PvP (`;bbbattle @user [1v1|3v3] [equal]`)."""
        req_mode, equal = _parse_battle_flags(flags)
        p1_prof = await get_user(ctx.author.id)
        p1_owned = progression.owned_bitbeast_ids(p1_prof)
        if not p1_owned:
            await ctx.send("You need at least 1 Bit Beast to battle! Check `;bitbeasts` or `;avatarpacks`.")
            return

        if opponent is None:
            battle, view = _create_ai_battle_view(
                ctx.author.id,
                ctx.author.display_name,
                p1_prof,
                req_mode=req_mode,
                equal=equal,
                bot=self.bot,
            )
            card = await render_bitbeast_card_file(battle, self.bot)
            kwargs: dict = {
                "embed": build_battle_embed(battle, has_card=card is not None),
                "view": view,
            }
            if card is not None:
                kwargs["file"] = card
            msg = await ctx.send(**kwargs)
            view.message = msg
            return

        if opponent.bot or opponent.id == ctx.author.id:
            await ctx.send("Challenge another human player, or omit `@opponent` to battle the Bit Beast AI.")
            return

        p2_prof = await get_user(opponent.id)
        p2_owned = progression.owned_bitbeast_ids(p2_prof)
        if not p2_owned:
            await ctx.send(f"{opponent.display_name} does not own any Bit Beasts yet!")
            return

        max_team = 1 if req_mode == "1v1" else (3 if (req_mode == "3v3" or (len(p1_owned) >= 2 and len(p2_owned) >= 2)) else 1)
        mode = req_mode or ("3v3" if max_team == 3 else "1v1")

        async def _accept(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            fresh1 = await get_user(ctx.author.id)
            fresh2 = await get_user(opponent.id)
            u1 = progression.build_battle_units(fresh1, max_team=max_team, equal_lv100=equal)
            u2 = progression.build_battle_units(fresh2, max_team=max_team, equal_lv100=equal)
            battle = BitBeastBattle(
                SideState(player_id=ctx.author.id, display_name=ctx.author.display_name, team=u1),
                SideState(player_id=opponent.id, display_name=opponent.display_name, team=u2),
                mode=mode,
                equal_level=equal,
            )
            bview = BitBeastBattleView(
                battle,
                on_finish=lambda b: _record_rewards(b, win_xp=60, lose_xp=25),
                bot=self.bot,
            )
            card = await render_bitbeast_card_file(battle, self.bot)
            await interaction.edit_original_response(
                content=None,
                embed=build_battle_embed(battle, has_card=card is not None),
                attachments=[card] if card else [],
                view=bview,
            )
            bview.message = interaction.message

        cview = ChallengeView(ctx.author.id, opponent.id, _accept)
        eq_txt = " • Equal Lv.100" if equal else ""
        msg = await ctx.send(
            f"⚔️ {opponent.mention}, **{ctx.author.display_name}** challenges you to a **{mode.upper()}{eq_txt}** Bit Beast Battle!",
            view=cview,
        )
        cview.message = msg

    @app_commands.command(name="bitbeast", description="Open the Pokémon-style Bit Beast Battle Hub")
    async def bitbeast_slash(self, interaction: discord.Interaction) -> None:
        prof = await get_user(interaction.user.id)
        owned = progression.owned_bitbeast_ids(prof)
        team = progression.get_team_ids(prof)
        state = progression.ensure_state(prof)
        team_str = (
            ", ".join(f"{SPECIES[a].name} (Lv.{progression.get_level_info(prof, a)[0]})" for a in team)
            if team
            else "None owned yet"
        )
        embed = discord.Embed(
            title="🐉 Bit Beast Pokémon Battle Hub",
            description=(
                f"**Active Team:** {team_str}\n"
                f"**Battle Record:** {state['wins']}W - {state['losses']}L\n\n"
                "Pick **Battle AI Trainer**, inspect the **Dex**, or swap any of the **14 moves** below.\n"
                "Prefix PvP: `;bbbattle @user [1v1|3v3] [equal]`"
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(
            embed=embed, view=BitBeastHubView(interaction.user.id, owned, bot=self.bot), ephemeral=True
        )
