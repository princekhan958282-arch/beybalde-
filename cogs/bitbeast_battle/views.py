"""Interactive Discord UI views & embeds for the Bit Beast battle system."""

from __future__ import annotations

from utils.render_workers import render_battle_card as _render_worker

import asyncio
from typing import Awaitable, Callable, Optional

import discord

from cogs.avatar import avatar_engine
from utils.database import mutate_user
from . import abilities, progression
from .engine import (
    BattleAction,
    BattleUnit,
    BitBeastBattle,
    SideState,
    choose_ai_action,
)
from .moves import MOVES
from .species import BitBeastSpecies, compute_stats
from .types import TYPE_EMOJI

STATUS_BADGE = {
    "burn": "🔥 BRN",
    "paralyze": "⚡ PAR",
    "poison": "☠️ PSN",
    "freeze": "🧊 FRZ",
}

CAT_ICON = {
    "physical": "💥",
    "special": "✨",
    "status": "🌀",
}


def hp_bar(hp: int, max_hp: int, width: int = 10) -> str:
    """Render an ASCII HP bar."""
    ratio = max(0.0, min(1.0, hp / max(1, max_hp)))
    filled = int(round(ratio * width))
    return f"`{'█' * filled}{'░' * (width - filled)}` **{hp}/{max_hp}**"


def format_types(types: tuple[str, ...]) -> str:
    return " / ".join(f"{TYPE_EMOJI.get(t, '')} {t}".strip() for t in types)


def _stage_text(unit: BattleUnit) -> str:
    parts = [
        f"{k.upper()}{v:+d}"
        for k, v in unit.stages.items()
        if v != 0
    ]
    return f" | Boosts: `{' '.join(parts)}`" if parts else ""


def _team_pips(side: SideState) -> str:
    return "".join("🟢" if not u.fainted else "🔴" for u in side.team)


def _side_summary(side: SideState) -> str:
    u = side.active
    ab = abilities.get_ability(u.ability_key)
    status = f" [{STATUS_BADGE[u.status]}]" if u.status else ""
    screens: list[str] = []
    if side.reflect_turns > 0:
        screens.append(f"Reflect({side.reflect_turns})")
    if side.light_screen_turns > 0:
        screens.append(f"LightScr({side.light_screen_turns})")
    if side.tailwind_turns > 0:
        screens.append(f"Tailwind({side.tailwind_turns})")
    screen_line = f"\nField: `{' • '.join(screens)}`" if screens else ""
    return (
        f"**{u.name}** `Lv.{u.level}` {status}\n"
        f"{format_types(u.types)}\n"
        f"HP: {hp_bar(u.hp, u.max_hp)}\n"
        f"Ability: **{ab.name}**{_stage_text(u)}\n"
        f"Team: {_team_pips(side)}{screen_line}"
    )


def build_battle_embed(
    battle: BitBeastBattle,
    *,
    footer_note: str = "",
    has_card: bool = False,
) -> discord.Embed:
    """Build the live public embed for an active or completed Bit Beast battle."""
    if battle.is_over:
        if battle.winner == 0:
            title = "🤝 Bit Beast Battle — Double KO Draw!"
        else:
            win_side = battle.side(battle.winner)
            title = f"🏆 {win_side.display_name} Wins the Bit Beast Battle!"
        color = discord.Color.gold()
    else:
        title = f"⚡ Bit Beast Battle — {battle.side1.display_name} vs {battle.side2.display_name}"
        color = discord.Color.blurple()

    embed = discord.Embed(title=title, color=color)
    embed.add_field(name=f"🔵 {battle.side1.display_name}", value=_side_summary(battle.side1), inline=True)
    embed.add_field(name=f"🔴 {battle.side2.display_name}", value=_side_summary(battle.side2), inline=True)

    if battle.turn_log:
        log_lines = battle.turn_log[-10:]
        embed.add_field(name="📜 Combat Log", value="\n".join(log_lines)[:1024], inline=False)

    mode_label = f"{battle.mode.upper()}{' • Equal Lv.100' if battle.equal_level else ''}"
    status_hint = ""
    if not battle.is_over:
        if battle.pending_switch_sides:
            names = ", ".join(battle.side(n).display_name for n in battle.pending_switch_sides)
            status_hint = f" • Waiting for switch-in: {names}"
        else:
            waiting: list[str] = []
            for n in (1, 2):
                s = battle.side(n)
                if not s.is_ai and s.selected_action is None:
                    waiting.append(s.display_name)
            if waiting:
                status_hint = f" • Waiting for: {', '.join(waiting)}"
    if footer_note:
        status_hint += f" • {footer_note}"
    embed.set_footer(text=f"Turn {battle.turn} • {mode_label}{status_hint}")
    if has_card:
        embed.set_image(url="attachment://bitbeast_battle.jpg")
    return embed


def _unit_chips(side: SideState) -> list[str]:
    u = side.active
    chips: list[str] = []
    if u.status:
        chips.append(u.status.upper())
    for stat, val in u.stages.items():
        if val:
            chips.append(f"{stat.upper()}{val:+d}")
    if side.reflect_turns > 0:
        chips.append(f"REFLECT {side.reflect_turns}")
    if side.light_screen_turns > 0:
        chips.append(f"SCREEN {side.light_screen_turns}")
    if side.tailwind_turns > 0:
        chips.append(f"TAILWIND {side.tailwind_turns}")
    return chips


def _unit_raw_url(avatar_id: str) -> str:
    card = avatar_engine.get_avatar(avatar_id)
    if isinstance(card, dict):
        return str(card.get("image") or card.get("url") or "").strip()
    return ""


async def render_bitbeast_card_file(
    battle: BitBeastBattle, bot=None
) -> Optional[discord.File]:
    """Render the Bit Beast battle card using each Bit Beast's image URL."""
    try:
        from cogs.admin.actions import battle_ui_mode
        from utils.avatar_info_card import resolve_avatar_image_url
        from utils.image_generator import CARD_ENABLED, render_bitbeast_battle_card

        if battle_ui_mode() == "classic" or not CARD_ENABLED:
            return None

        u1, u2 = battle.side1.active, battle.side2.active
        raw1, raw2 = _unit_raw_url(u1.avatar_id), _unit_raw_url(u2.avatar_id)
        if bot is not None:
            url1, url2 = await asyncio.gather(
                resolve_avatar_image_url(bot, raw1) if raw1 else asyncio.sleep(0, result=""),
                resolve_avatar_image_url(bot, raw2) if raw2 else asyncio.sleep(0, result=""),
            )
        else:
            url1, url2 = raw1, raw2

        def _side_payload(side: SideState, img_url: str) -> dict:
            u = side.active
            return {
                "name": side.display_name,
                "unit": u.name,
                "level": u.level,
                "types": " / ".join(u.types),
                "hp": u.hp,
                "max_hp": u.max_hp,
                "team_alive": sum(1 for m in side.team if not m.fainted),
                "team_total": len(side.team),
                "ability": abilities.get_ability(u.ability_key).name,
                "statuses": _unit_chips(side),
                "image_url": img_url,
            }

        buf = await _render_worker(
            render_bitbeast_battle_card,
            battle.turn,
            _side_payload(battle.side1, str(url1 or "")),
            _side_payload(battle.side2, str(url2 or "")),
            is_over=battle.is_over,
        )
        return discord.File(fp=buf, filename="bitbeast_battle.jpg")
    except Exception:
        return None


def build_dex_embed(
    species: BitBeastSpecies,
    *,
    level: int = 50,
    stars: int = 1,
    equipped: Optional[list[str]] = None,
    thumb_url: Optional[str] = None,
) -> discord.Embed:
    """Build an informational dex embed for a Bit Beast species."""
    ab = abilities.get_ability(species.ability_key)
    scaled = compute_stats(species, level=level, stars=stars)
    bst = species.hp + species.atk + species.def_ + species.spa + species.spd + species.spe

    embed = discord.Embed(
        title=f"{species.name} — Bit Beast Dex",
        description=f"**Type:** {format_types(species.types)}\n**Ability — {ab.name}:** {ab.summary}",
        color=discord.Color.teal(),
    )
    if thumb_url:
        embed.set_thumbnail(url=thumb_url)

    embed.add_field(
        name=f"📊 Base Stats (BST {bst})",
        value=(
            f"HP `{species.hp}` • ATK `{species.atk}` • DEF `{species.def_}`\n"
            f"SPA `{species.spa}` • SPD `{species.spd}` • SPE `{species.spe}`"
        ),
        inline=False,
    )
    embed.add_field(
        name=f"⚔️ Combat Stats (Lv.{level}, {stars}★)",
        value=(
            f"HP `{scaled['hp']}` • ATK `{scaled['atk']}` • DEF `{scaled['def']}`\n"
            f"SPA `{scaled['spa']}` • SPD `{scaled['spd']}` • SPE `{scaled['spe']}`"
        ),
        inline=False,
    )

    sig_set = set(species.default_moves)
    eq_set = set(equipped or [])
    sig_lines: list[str] = []
    extra_lines: list[str] = []
    for key in species.learnset:
        mv = MOVES[key]
        em = TYPE_EMOJI.get(mv.move_type, "")
        cat = CAT_ICON.get(mv.category, "")
        bp = f"{mv.power}BP" if mv.power > 0 else "Status"
        tag = " ✅" if key in eq_set else ""
        line = f"{em}{cat} **{mv.name}** (`{bp}`){tag}"
        if key in sig_set:
            sig_lines.append(line)
        else:
            extra_lines.append(line)

    embed.add_field(name="🌟 Signature Moves (4)", value="\n".join(sig_lines), inline=True)
    embed.add_field(name="📘 Pokémon Moves (10)", value="\n".join(extra_lines), inline=True)
    embed.set_footer(text="Use ;bbmoves <bitbeast> or /bitbeast to swap your 4 equipped moves.")
    return embed


def build_moveset_embed(species: BitBeastSpecies, equipped: list[str]) -> discord.Embed:
    """Build the embed for `;bbmoves <bitbeast>` move customization."""
    embed = discord.Embed(
        title=f"🎓 Move Tutor — {species.name}",
        description=(
            f"**Type:** {format_types(species.types)}\n"
            "All **14 moves** (4 Signature + 10 Pokémon moves) are unlocked. "
            "Select **4 moves** below to customize your battle loadout."
        ),
        color=discord.Color.blue(),
    )
    eq_lines: list[str] = []
    for i, key in enumerate(equipped, start=1):
        mv = MOVES[key]
        em = TYPE_EMOJI.get(mv.move_type, "")
        cat = CAT_ICON.get(mv.category, "")
        bp = f"{mv.power} BP" if mv.power > 0 else "Status"
        acc = f"{mv.accuracy}% Acc" if mv.accuracy is not None else "Sure Hit"
        eq_lines.append(f"`{i}.` {em}{cat} **{mv.name}** (`{bp}`, `{acc}`, `{mv.pp} PP`) — {mv.description}")
    embed.add_field(name="⚔️ Equipped Battle Moves (4)", value="\n".join(eq_lines), inline=False)
    return embed


class ActionPickerView(discord.ui.View):
    """Ephemeral private move/switch picker so opponents cannot see choices early."""

    def __init__(self, battle_view: "BitBeastBattleView", side_num: int) -> None:
        super().__init__(timeout=90)
        self.battle_view = battle_view
        self.side_num = side_num
        battle = battle_view.battle
        side = battle.side(side_num)
        unit = side.active
        self.expected_turn = battle.turn
        self.expected_active_idx = side.active_idx

        if side_num in battle.pending_switch_sides:
            for idx in side.bench_alive_indices():
                bench_u = side.team[idx]
                btn = discord.ui.Button(
                    label=f"Send {bench_u.name} ({bench_u.hp}/{bench_u.max_hp})",
                    style=discord.ButtonStyle.success,
                    row=0,
                )
                btn.callback = self._make_forced_switch_cb(idx)
                self.add_item(btn)
            return

        avail = set(battle.available_move_indices(side_num))
        for idx, slot in enumerate(unit.moves):
            mv = slot.move
            bp = f"{mv.power}" if mv.power > 0 else "ST"
            label = f"{mv.name} ({bp} • {slot.pp}/{slot.max_pp})"[:80]
            style = discord.ButtonStyle.secondary if mv.category == "status" else discord.ButtonStyle.primary
            btn = discord.ui.Button(
                label=label,
                emoji=TYPE_EMOJI.get(mv.move_type),
                style=style,
                disabled=(idx not in avail),
                row=0 if idx < 2 else 1,
            )
            btn.callback = self._make_move_cb(idx)
            self.add_item(btn)

        bench = side.bench_alive_indices()
        if bench and not unit.locked_move_key and not unit.charging_move_key:
            opts = [
                discord.SelectOption(
                    label=f"{side.team[i].name} (Lv.{side.team[i].level})",
                    description=f"HP {side.team[i].hp}/{side.team[i].max_hp}",
                    value=str(i),
                )
                for i in bench
            ]
            sel = discord.ui.Select(placeholder="Switch Bit Beast...", options=opts, row=2)
            sel.callback = self._switch_select_cb
            self.add_item(sel)

        forfeit_btn = discord.ui.Button(label="Forfeit", style=discord.ButtonStyle.danger, row=3)
        forfeit_btn.callback = self._forfeit_cb
        self.add_item(forfeit_btn)

    def _make_move_cb(self, move_idx: int):
        async def _cb(interaction: discord.Interaction) -> None:
            await self.battle_view.submit_action(
                interaction,
                self.side_num,
                BattleAction(kind="move", index=move_idx),
                expected_turn=self.expected_turn,
                expected_active_idx=self.expected_active_idx,
            )
        return _cb

    def _make_forced_switch_cb(self, team_idx: int):
        async def _cb(interaction: discord.Interaction) -> None:
            await self.battle_view.submit_forced_switch(interaction, self.side_num, team_idx)
        return _cb

    async def _switch_select_cb(self, interaction: discord.Interaction) -> None:
        val = int(interaction.data["values"][0])  # type: ignore[index]
        await self.battle_view.submit_action(
            interaction,
            self.side_num,
            BattleAction(kind="switch", index=val),
            expected_turn=self.expected_turn,
            expected_active_idx=self.expected_active_idx,
        )

    async def _forfeit_cb(self, interaction: discord.Interaction) -> None:
        await self.battle_view.submit_action(
            interaction,
            self.side_num,
            BattleAction(kind="forfeit"),
            expected_turn=self.expected_turn,
            expected_active_idx=self.expected_active_idx,
        )


class BitBeastBattleView(discord.ui.View):
    """Public battle message view coordinating hidden turn inputs and live updates."""

    def __init__(
        self,
        battle: BitBeastBattle,
        *,
        on_finish: Optional[Callable[[BitBeastBattle], Awaitable[str]]] = None,
        bot=None,
    ) -> None:
        super().__init__(timeout=180)
        self.battle = battle
        self.on_finish = on_finish
        self.bot = bot
        self.message: Optional[discord.Message] = None
        self._finished_handled = False

    def _side_for_user(self, user_id: int) -> Optional[int]:
        if user_id == self.battle.side1.player_id and not self.battle.side1.is_ai:
            return 1
        if user_id == self.battle.side2.player_id and not self.battle.side2.is_ai:
            return 2
        return None

    async def _finalize_if_over(self) -> str:
        if self.battle.is_over and not self._finished_handled:
            self._finished_handled = True
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
            self.stop()
            if self.on_finish:
                return await self.on_finish(self.battle)
        return ""

    async def submit_forced_switch(
        self,
        interaction: discord.Interaction,
        side_num: int,
        team_idx: int,
    ) -> None:
        ok = self.battle.perform_forced_switch(side_num, team_idx)
        if not ok:
            await interaction.response.edit_message(content="That switch is no longer valid.", view=None)
            return
        name = self.battle.side(side_num).active.name
        await interaction.response.edit_message(content=f"🔄 Sent out **{name}**!", view=None)
        if self.message:
            card = await render_bitbeast_card_file(self.battle, self.bot)
            await self.message.edit(
                embed=build_battle_embed(self.battle, has_card=card is not None),
                attachments=[card] if card else [],
                view=self,
            )

    async def submit_action(
        self,
        interaction: discord.Interaction,
        side_num: int,
        action: BattleAction,
        *,
        expected_turn: Optional[int] = None,
        expected_active_idx: Optional[int] = None,
    ) -> None:
        if self.battle.is_over:
            await interaction.response.edit_message(content="This battle has already ended.", view=None)
            return
        if self.battle.pending_switch_sides:
            await interaction.response.edit_message(
                content="Waiting for fainted Bit Beast replacement first.", view=None
            )
            return

        side = self.battle.side(side_num)
        if expected_turn is not None and (
            expected_turn != self.battle.turn
            or (expected_active_idx is not None and expected_active_idx != side.active_idx)
        ):
            await interaction.response.edit_message(
                content="⏳ That menu is from an earlier turn. Click **Choose Move / Switch** again.",
                view=None,
            )
            return

        side.selected_action = action

        if action.kind == "move":
            label = side.active.moves[action.index].move.name
            confirm = f"⚔️ Locked in **{label}**!"
        elif action.kind == "switch":
            label = side.team[action.index].name
            confirm = f"🔄 Locked in switch to **{label}**!"
        else:
            confirm = "🏳️ Forfeiting battle..."

        await interaction.response.edit_message(content=confirm, view=None)

        if self.battle.side2.is_ai and self.battle.side2.selected_action is None:
            self.battle.side2.selected_action = choose_ai_action(self.battle, 2)

        if self.battle.side1.selected_action and self.battle.side2.selected_action:
            self.battle.resolve_turn(self.battle.side1.selected_action, self.battle.side2.selected_action)
            note = await self._finalize_if_over()
            if self.message:
                card = await render_bitbeast_card_file(self.battle, self.bot)
                await self.message.edit(
                    embed=build_battle_embed(self.battle, footer_note=note, has_card=card is not None),
                    attachments=[card] if card else [],
                    view=self,
                )
        elif self.message:
            has_card = bool(getattr(self.message, "attachments", None))
            await self.message.edit(
                embed=build_battle_embed(self.battle, has_card=has_card),
                view=self,
            )

    @discord.ui.button(label="Choose Move / Switch", style=discord.ButtonStyle.primary, emoji="⚔️")
    async def pick_action(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.battle.is_over:
            await interaction.response.send_message("This battle is already over.", ephemeral=True)
            return
        side_num = self._side_for_user(interaction.user.id)
        if side_num is None:
            await interaction.response.send_message("Only active battle participants can pick moves.", ephemeral=True)
            return
        if self.battle.pending_switch_sides and side_num not in self.battle.pending_switch_sides:
            await interaction.response.send_message(
                "Waiting for your opponent to send out their next Bit Beast.", ephemeral=True
            )
            return

        picker = ActionPickerView(self, side_num)
        prompt = (
            "🔄 Choose which Bit Beast to send out next:"
            if side_num in self.battle.pending_switch_sides
            else f"Choose your Turn {self.battle.turn + 1} action for **{self.battle.side(side_num).active.name}** (hidden from opponent):"
        )
        await interaction.response.send_message(prompt, view=picker, ephemeral=True)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message and not self.battle.is_over:
            try:
                has_card = bool(getattr(self.message, "attachments", None))
                await self.message.edit(
                    embed=build_battle_embed(self.battle, footer_note="Battle timed out", has_card=has_card),
                    view=self,
                )
            except discord.HTTPException:
                pass


class ChallengeView(discord.ui.View):
    """Accept/Decline prompt for PvP Bit Beast battles."""

    def __init__(
        self,
        challenger_id: int,
        opponent_id: int,
        on_accept: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=60)
        self.challenger_id = challenger_id
        self.opponent_id = opponent_id
        self.on_accept = on_accept
        self.message: Optional[discord.Message] = None

    @discord.ui.button(label="Accept Challenge", style=discord.ButtonStyle.success, emoji="⚔️")
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.opponent_id:
            await interaction.response.send_message("Only the challenged player can accept.", ephemeral=True)
            return
        self.stop()
        await self.on_accept(interaction)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id not in (self.challenger_id, self.opponent_id):
            await interaction.response.send_message("This challenge isn't for you.", ephemeral=True)
            return
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        self.stop()
        await interaction.response.edit_message(content="❌ Challenge declined.", embed=None, view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⌛ Bit Beast battle challenge expired.", view=self)
            except discord.HTTPException:
                pass


class MoveTeacherView(discord.ui.View):
    """Interactive 4-of-14 move selector for `;bbmoves <bitbeast>`."""

    def __init__(
        self,
        user_id: int,
        species: BitBeastSpecies,
        equipped: list[str],
    ) -> None:
        super().__init__(timeout=120)
        self.user_id = user_id
        self.species = species
        self.equipped = list(equipped)
        self._build_controls()

    def _build_controls(self) -> None:
        self.clear_items()
        eq_set = set(self.equipped)
        sig_set = set(self.species.default_moves)
        options = []
        for key in self.species.learnset:
            mv = MOVES[key]
            bp = f"{mv.power}BP" if mv.power > 0 else "Status"
            tag = "Signature" if key in sig_set else "Pokémon Move"
            options.append(
                discord.SelectOption(
                    label=mv.name,
                    value=key,
                    description=f"{mv.move_type} • {mv.category.title()} • {bp} • {tag}"[:100],
                    emoji=TYPE_EMOJI.get(mv.move_type),
                    default=(key in eq_set),
                )
            )
        select = discord.ui.Select(
            placeholder="Pick exactly 4 moves to equip...",
            min_values=4,
            max_values=4,
            options=options,
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

        reset_btn = discord.ui.Button(
            label="Reset to Signature 4",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            row=1,
        )
        reset_btn.callback = self._on_reset
        self.add_item(reset_btn)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Use `;bbmoves` yourself to edit your Bit Beast!", ephemeral=True)
            return
        picked = list(interaction.data["values"])  # type: ignore[index]

        def _mut(prof: dict) -> None:
            progression.set_moveset(prof, self.species.avatar_id, picked)

        await mutate_user(self.user_id, _mut)
        self.equipped = picked
        self._build_controls()
        await interaction.response.edit_message(
            embed=build_moveset_embed(self.species, self.equipped), view=self
        )

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Use `;bbmoves` yourself to edit your Bit Beast!", ephemeral=True)
            return

        def _mut(prof: dict) -> None:
            progression.reset_moveset(prof, self.species.avatar_id)

        await mutate_user(self.user_id, _mut)
        self.equipped = list(self.species.default_moves)
        self._build_controls()
        await interaction.response.edit_message(
            embed=build_moveset_embed(self.species, self.equipped), view=self
        )
