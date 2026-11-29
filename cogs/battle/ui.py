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
    """Secret launch-Bey picker when launching 1v1 from a multi-slot Deck."""

    def __init__(self, players_and_choices: list[tuple[discord.Member, list[tuple[int, dict]]]]):
        super().__init__(timeout=60)
        self.needed = {m.id for m, choices in players_and_choices if len(choices) > 1}
        self.choices_by_user = {m.id: choices for m, choices in players_and_choices}
        self.picks: dict[int, int] = {
            m.id: choices[0][0]
            for m, choices in players_and_choices
            if len(choices) == 1
        }
        self.message = None

        row = 0
        for member, choices in players_and_choices:
            if len(choices) <= 1:
                continue
            for slot_idx, entry in choices[:3]:
                label = f"Slot {slot_idx + 1}: {str(entry.get('name', '?'))[:65]}"
                btn = ui.Button(
                    label=label,
                    style=discord.ButtonStyle.primary if row == 0 else discord.ButtonStyle.secondary,
                    row=row,
                )
                btn.callback = self._make_pick_cb(member.id, slot_idx, str(entry.get("name", "?")))
                self.add_item(btn)
            row += 1

    def select_slot(self, user_id: int, slot_idx: int) -> bool:
        """Record a pick; returns True when all multi-slot participants have locked in."""
        valid = {s_idx for s_idx, _ in self.choices_by_user.get(user_id, [])}
        if slot_idx not in valid:
            return False
        self.picks[user_id] = slot_idx
        return self.needed.issubset(self.picks)

    def _make_pick_cb(self, owner_id: int, slot_idx: int, blade_name: str):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != owner_id:
                await interaction.response.send_message(
                    "⚠️ Use your own row of Beyblade buttons!", ephemeral=True
                )
                return
            done = self.select_slot(owner_id, slot_idx)
            await interaction.response.send_message(
                f"🔒 Locked in **Slot {slot_idx + 1}: {blade_name}**"
                + (" — starting battle!" if done else " (waiting for opponent...)"),
                ephemeral=True,
            )
            if done:
                self.stop()
        return callback

    async def on_timeout(self) -> None:
        for uid in self.needed:
            if uid not in self.picks and self.choices_by_user.get(uid):
                self.picks[uid] = self.choices_by_user[uid][0][0]
        self.stop()
