"""
battle/ui.py
------------
Discord UI components for the battle system.

ChallengeView  — accept/decline challenge prompt sent to the opponent.

The per-round control panel (_InChannelControlPanel) lives in session.py
because it holds a direct reference to BattleSession and would create a
circular import if placed here.
"""

import discord
from discord import ui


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


class BlindDeckPickView(ui.View):
    """Secret launch-Bey picker across all owned Beyblades for 1v1 battles."""

    PAGE_SIZE = 25

    def __init__(self, players_and_choices: list[tuple[discord.Member, list[tuple[int, dict]]]]):
        super().__init__(timeout=60)
        self._players_and_choices = [(m, list(choices)) for m, choices in players_and_choices]
        self.needed = {m.id for m, choices in self._players_and_choices if len(choices) > 1}
        self.choices_by_user = {m.id: choices for m, choices in self._players_and_choices}
        self.entry_by_choice = {m.id: dict(choices) for m, choices in self._players_and_choices}
        self.picks: dict[int, int] = {
            m.id: choices[0][0]
            for m, choices in self._players_and_choices
            if len(choices) == 1
        }
        self.pages: dict[int, int] = {m.id: 0 for m, _ in self._players_and_choices}
        self.message = None
        self._edited_done = False
        self._rebuild_items()

    def build_embed(self) -> discord.Embed:
        """Render the public status embed without leaking either player's secret pick."""
        embed = discord.Embed(
            title="🎯 Choose Your Launch Beyblade!",
            description=(
                "Select **1 Beyblade** from your dropdown below.\n"
                "*Your choice stays hidden until both players lock in (60s timeout → Equipped Bey).*"
            ),
            color=discord.Color.blurple(),
        )
        for member, choices in self._players_and_choices:
            if len(choices) <= 1:
                status = f"🔒 Locked (1 Bey): **{choices[0][1].get('name', '?')}**"
            elif member.id in self.picks:
                status = "🔒 **Locked in!** *(hidden until launch)*"
            else:
                status = f"⏳ Choosing from **{len(choices)}** Beys..."
            embed.add_field(name=f"{member.display_name}", value=status, inline=True)
        return embed

    @staticmethod
    def _option_for_choice(choice_idx: int, entry: dict) -> discord.SelectOption:
        dslot = entry.get("deck_slot")
        kind = entry.get("kind")
        if dslot == 1:
            prefix = "⭐ "
        elif dslot in (2, 3):
            prefix = "🛡️ "
        elif kind == "custom":
            prefix = "✨ "
        elif kind == "copy":
            prefix = "👑 "
        else:
            prefix = "🌀 "
        label = f"{prefix}{entry.get('name', '?')}"[:100]
        raw_desc = entry.get("desc")
        desc = str(raw_desc).strip()[:100] if raw_desc else None
        return discord.SelectOption(label=label, value=str(choice_idx), description=desc)

    def _rebuild_items(self) -> None:
        self.clear_items()
        row = 0
        for member, choices in self._players_and_choices:
            if len(choices) <= 1 or row >= 5:
                continue
            uid = member.id
            locked = uid in self.picks
            total_pages = max(1, (len(choices) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
            page = max(0, min(self.pages.get(uid, 0), total_pages - 1))
            self.pages[uid] = page
            start = page * self.PAGE_SIZE
            chunk = choices[start : start + self.PAGE_SIZE]
            options = [self._option_for_choice(idx, entry) for idx, entry in chunk]

            if locked:
                placeholder = f"🔒 {member.display_name} — Locked in (secret)"[:100]
            elif total_pages > 1:
                placeholder = f"🎯 {member.display_name} — Choose 1 Bey (Page {page + 1}/{total_pages})"[:100]
            else:
                placeholder = f"🎯 {member.display_name} — Choose 1 Beyblade ({len(choices)} owned)"[:100]

            select = ui.Select(
                placeholder=placeholder,
                min_values=1,
                max_values=1,
                options=options,
                disabled=locked,
                row=row,
            )
            select.callback = self._make_select_cb(uid, select)
            self.add_item(select)
            row += 1

            if total_pages > 1 and not locked and row < 5:
                prev_btn = ui.Button(
                    label=f"◀ {member.display_name[:18]}",
                    style=discord.ButtonStyle.secondary,
                    disabled=(page == 0),
                    row=row,
                )
                page_btn = ui.Button(
                    label=f"Page {page + 1}/{total_pages}",
                    style=discord.ButtonStyle.secondary,
                    disabled=True,
                    row=row,
                )
                next_btn = ui.Button(
                    label=f"{member.display_name[:18]} ▶",
                    style=discord.ButtonStyle.secondary,
                    disabled=(page >= total_pages - 1),
                    row=row,
                )
                prev_btn.callback = self._make_page_cb(uid, page - 1)
                next_btn.callback = self._make_page_cb(uid, page + 1)
                self.add_item(prev_btn)
                self.add_item(page_btn)
                self.add_item(next_btn)
                row += 1

    def select_slot(self, user_id: int, slot_idx: int) -> bool:
        """Record a pick; returns True when all multi-Bey participants have locked in."""
        valid = {s_idx for s_idx, _ in self.choices_by_user.get(user_id, [])}
        if slot_idx not in valid:
            return False
        self.picks[user_id] = slot_idx
        return self.needed.issubset(self.picks)

    def _make_select_cb(self, owner_id: int, select: ui.Select):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    "⚠️ Use your own Beyblade selector!", ephemeral=True
                )
                return
            raw_vals = getattr(select, "values", None) or (getattr(interaction, "data", None) or {}).get("values") or []
            if not raw_vals:
                await interaction.response.send_message("⚠️ Select a Beyblade first.", ephemeral=True)
                return
            slot_idx = int(raw_vals[0])
            entry = self.entry_by_choice.get(owner_id, {}).get(slot_idx, {})
            blade_name = str(entry.get("name", "?"))
            done = self.select_slot(owner_id, slot_idx)
            self._rebuild_items()
            if done:
                self._edited_done = True
                self.stop()
            note = (
                f"🔒 Locked in **{blade_name}**"
                + (" — starting battle!" if done else " (waiting for opponent...)")
            )
            try:
                await interaction.response.edit_message(
                    embed=self.build_embed(),
                    view=None if done else self,
                )
                await interaction.followup.send(note, ephemeral=True)
            except Exception:
                if not interaction.response.is_done():
                    await interaction.response.send_message(note, ephemeral=True)
        return callback

    def _make_page_cb(self, owner_id: int, new_page: int):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    "⚠️ Use your own Beyblade selector!", ephemeral=True
                )
                return
            self.pages[owner_id] = new_page
            self._rebuild_items()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)
        return callback

    async def on_timeout(self) -> None:
        for uid in self.needed:
            if uid not in self.picks and self.choices_by_user.get(uid):
                self.picks[uid] = self.choices_by_user[uid][0][0]
        self.stop()
