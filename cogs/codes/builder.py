"""
cogs/codes/builder.py — pick a code's rewards instead of typing a spec.

`;code create coins:5000 blade:Dranzer` still works — this is a second door
onto the exact same `parse_rewards`/`create_code` pair in `redeem.py`, not a
parallel implementation. Every "add a reward" step here builds one
`kind:value` token and feeds it through `parse_rewards`, so a reward added
by clicking through this picker and one typed in the admin text box are
validated and stored identically — there is exactly one place that decides
what a reward means.

Discord's Select options top out at 25, and there are 100+ Beyblades and 45+
avatars — nowhere near listable that way. So this is a category picker
(Select) feeding a text Modal per category, fuzzy-matched on submit the same
way `;giveavatar` and `blade:` already are, rather than a dropdown of names.
"""

from __future__ import annotations

import logging
from typing import Optional

import discord

from . import redeem as R

log = logging.getLogger(__name__)


class _AddModal(discord.ui.Modal):
    """One text field, fed straight through `parse_rewards` as `kind:<value>`."""

    def __init__(self, view: "CodeBuilderView", kind: str, title: str,
                field_label: str, placeholder: str = "") -> None:
        super().__init__(title=title)
        self.view_ref = view
        self.kind = kind
        self.field = discord.ui.TextInput(
            label=field_label, placeholder=placeholder, max_length=100)
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        value = str(self.field.value or "").strip()
        rewards, err = R.parse_rewards(
            f"{self.kind}:{value}",
            max_rarity=getattr(self.view_ref, "max_rarity", None),
            allow_corruption=getattr(self.view_ref, "can_issue_corruption", False),
        )
        if err:
            return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        self.view_ref.rewards.extend(rewards)
        self.view_ref.note_line = f"✅ Added {R.describe(rewards)}."
        await self.view_ref.refresh(interaction)


class _BeyRewardModal(discord.ui.Modal, title="Add a Beyblade gift"):
    """Choose name, starting level, amount and (admin only) Corruption together."""

    def __init__(self, view: "CodeBuilderView") -> None:
        super().__init__()
        self.view_ref = view
        self.name = discord.ui.TextInput(placeholder="e.g. Dranzer", max_length=100)
        self.level = discord.ui.TextInput(default="1", max_length=3)
        self.add_item(discord.ui.Label(text="Beyblade name or ID", component=self.name))
        self.add_item(discord.ui.Label(text="Bey level (1–100)", component=self.level))
        self.quantity = None
        self.corruption = None
        self.boost = None
        if view.can_issue_corruption:
            self.quantity = discord.ui.TextInput(default="1", max_length=4)
            self.add_item(discord.ui.Label(text="Quantity (1–2000)", component=self.quantity))
            from utils import corruption_awards as CA
            self.corruption = discord.ui.Select(
                placeholder="Choose Corruption level", min_values=1, max_values=1,
                options=[discord.SelectOption(label=label, value=key, default=key == CA.NORMAL)
                         for key, label in CA.choices()])
            self.add_item(discord.ui.Label(text="Corruption level", component=self.corruption))
            self.boost = discord.ui.Select(placeholder="Choose Boost (FC or higher)",
                min_values=1, max_values=1,
                options=[discord.SelectOption(label=label, value=key, default=key == "AUTO")
                         for key, label in CA.boost_choices()])
            self.add_item(discord.ui.Label(text="Corruption Boost level (FC+)", component=self.boost))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.view_ref
        if not await view.guard(interaction):
            return
        name = str(self.name.value or "").strip()
        level = str(self.level.value or "").strip()
        if not name or any(delimiter in name for delimiter in ("@", "#", "*", "~", ",")):
            return await interaction.response.send_message(
                "❌ Use only the Beyblade name or ID here.", ephemeral=True)
        if not level.isascii() or not level.isdecimal() or not 1 <= int(level) <= 100:
            return await interaction.response.send_message(
                "❌ Bey level must be from 1 to 100.", ephemeral=True)
        spec = f"blade:{name}@{level}"
        if self.corruption is not None:
            if not view.can_issue_corruption:
                return await interaction.response.send_message(
                    "🔒 Admin access is required.", ephemeral=True)
            from utils import corruption_awards as CA
            spec += f"#{self.corruption.values[0] if self.corruption.values else CA.NORMAL}"
            raw_boost = self.boost.values[0] if self.boost is not None and self.boost.values else "AUTO"
            if raw_boost != "AUTO":
                spec += f"~{raw_boost}"
            spec += f"*{str(self.quantity.value or '').strip()}"
        rewards, error = R.parse_rewards(spec, max_rarity=view.max_rarity,
                                         allow_corruption=view.can_issue_corruption)
        if not error:
            try:
                R.validate_bey_quantities(view.rewards + rewards,
                                          allow_bulk=view.can_issue_corruption)
            except ValueError as exc:
                error = str(exc)
        if error:
            return await interaction.response.send_message(f"❌ {error}", ephemeral=True)
        view.rewards.extend(rewards)
        view.note_line = f"✅ Added {R.describe(rewards)}."
        await view.refresh(interaction)


class _CardModal(discord.ui.Modal):
    """Shared modal for Avatar and Bit Beast gifts (name/ID, level 1-5, stars 1-15)."""

    def __init__(self, view: "CodeBuilderView", *, kind: str, title: str,
                 label_prefix: str, placeholder: str) -> None:
        super().__init__(title=title)
        self.view_ref = view
        self.kind = kind
        self.name = discord.ui.TextInput(
            label=f"{label_prefix} name or ID", placeholder=placeholder, max_length=100)
        self.level = discord.ui.TextInput(
            label=f"{label_prefix} level (1-5)", default='1', max_length=1)
        self.stars = discord.ui.TextInput(
            label=f"{label_prefix} stars (1-15)", default='1', max_length=2)
        for field in (self.name, self.level, self.stars):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        spec = (f"{self.kind}:{str(self.name.value or '').strip()}"
                f"@{str(self.level.value or '').strip()}#{str(self.stars.value or '').strip()}")
        rewards, err = R.parse_rewards(spec, max_rarity=getattr(self.view_ref, "max_rarity", None),
                                       allow_new_blader_gifts=getattr(self.view_ref, "can_issue_corruption", False))
        if err:
            return await interaction.response.send_message(f'❌ {err}', ephemeral=True)
        self.view_ref.rewards.extend(rewards)
        self.view_ref.note_line = f'✅ Added {R.describe(rewards)}.'
        await self.view_ref.refresh(interaction)


class _AvatarModal(_CardModal):
    def __init__(self, view: "CodeBuilderView") -> None:
        super().__init__(view, kind="avatar", title="Add an avatar gift",
                         label_prefix="Avatar", placeholder="Tyson")


class _BitBeastModal(_CardModal):
    def __init__(self, view: "CodeBuilderView") -> None:
        super().__init__(view, kind="bitbeast", title="Add a Bit Beast gift",
                         label_prefix="Bit Beast", placeholder="Dranzer")


class _BeyLevelModal(discord.ui.Modal, title="Set gift Bey level"):
    """Set the starting level for the most recently added Bey reward."""

    def __init__(self, view: "CodeBuilderView", current_level: int = 1) -> None:
        super().__init__()
        self.view_ref = view
        self.reward = next((r for r in reversed(view.rewards) if r.get("kind") == "blade"), None)
        self.level = discord.ui.TextInput(
            label="Bey level (1-100)",
            placeholder="e.g. 75",
            default=str(current_level),
            min_length=1,
            max_length=3,
        )
        self.add_item(self.level)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        raw = str(self.level.value or "").strip()
        if not raw.isdigit() or not 1 <= int(raw) <= 100:
            return await interaction.response.send_message(
                "❌ Bey level must be a number from 1 to 100.", ephemeral=True)
        blade = next((r for r in reversed(self.view_ref.rewards)
                      if r.get("kind") == "blade"), None)
        if blade is None or blade is not self.reward:
            return await interaction.response.send_message(
                "❌ That Bey reward changed. Open the level picker again.", ephemeral=True)
        blade["level"] = int(raw)
        self.view_ref.note_line = (
            f"🎚️ **{blade['value']}** gift level set to **Lv.{int(raw)}**.")
        await self.view_ref.refresh(interaction)


class _BossBeyModal(discord.ui.Modal, title="Add a boss bey copy"):
    def __init__(self, view: "CodeBuilderView") -> None:
        super().__init__()
        self.view_ref = view
        self.name = discord.ui.TextInput(
            label="Boss name",
            placeholder="Drakos, Argus, Lionheart, or Nemesis")
        self.grade = discord.ui.TextInput(
            label="Grade (optional — blank rolls normally)",
            placeholder="Flawed / Standard / Refined / Pristine / Flawless / Perfect",
            required=False, max_length=20)
        self.add_item(self.name)
        self.add_item(self.grade)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        spec = f"bossbey:{str(self.name.value or '').strip()}"
        grade = str(self.grade.value or "").strip()
        if grade:
            spec += f":{grade}"
        rewards, err = R.parse_rewards(spec, max_rarity=getattr(self.view_ref, "max_rarity", None))
        if err:
            return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        self.view_ref.rewards.extend(rewards)
        self.view_ref.note_line = f"✅ Added {R.describe(rewards)}."
        await self.view_ref.refresh(interaction)


class _MetaModal(discord.ui.Modal, title="Code details"):
    def __init__(self, view: "CodeBuilderView") -> None:
        super().__init__()
        self.view_ref = view
        self.uses = discord.ui.TextInput(
            label="Max uses (0 = unlimited)", placeholder="0",
            required=False, max_length=10)
        self.days = discord.ui.TextInput(
            label="Expires in days (0 = never)", placeholder="0",
            required=False, max_length=10)
        self.note = discord.ui.TextInput(
            label="Note (optional)", required=False, max_length=200,
            style=discord.TextStyle.paragraph)
        self.add_item(self.uses)
        self.add_item(self.days)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        uses_raw = str(self.uses.value or "").strip()
        days_raw = str(self.days.value or "").strip()
        self.view_ref.uses = int(uses_raw) if uses_raw.isdigit() else 0
        self.view_ref.days = int(days_raw) if days_raw.isdigit() else 0
        self.view_ref.note = str(self.note.value or "").strip()
        self.view_ref.note_line = "✅ Details updated."
        await self.view_ref.refresh(interaction)


class RewardKindSelect(discord.ui.Select):
    # (kind, option label, modal field label, placeholder)
    KINDS = [
        ("coins",   "🪙 Beycoins",     "Amount",         "e.g. 5000"),
        ("casino",  "🎰 Casino coins", "Amount",         "e.g. 2000"),
        ("blade",   "🌀 Beyblade",     "Beyblade name",  "e.g. Dranzer"),
        ("avatar",  "🖼️ Avatar card",  "Avatar name",    "e.g. Yuki"),
        ("premium", "👑 Premium pass", "pro / elite / legend", "pro"),
    ]

    def __init__(self, view: "CodeBuilderView") -> None:
        options = [discord.SelectOption(
            label=("🌀 Beyblade (quantity / Corruption)" if kind == "blade" and view.can_issue_corruption
                   else "🖼️ Avatar / Burst Blader" if kind == "avatar" and view.can_issue_corruption else label),
            value=kind) for kind, label, _f, _p in self.KINDS]
        options.append(discord.SelectOption(label="🐉 Bit Beast", value="bitbeast"))
        if not getattr(view, "max_rarity", None):
            options.append(discord.SelectOption(label="👹 Boss bey copy", value="bossbey"))
        super().__init__(placeholder="➕ Add a reward…", options=options, row=0)
        self.view_ref = view

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await self.view_ref.guard(interaction):
            return
        kind = self.values[0]
        if kind == "blade":
            return await interaction.response.send_modal(_BeyRewardModal(self.view_ref))
        if kind == "bossbey":
            return await interaction.response.send_modal(_BossBeyModal(self.view_ref))
        if kind == 'avatar':
            return await interaction.response.send_modal(_AvatarModal(self.view_ref))
        if kind == "bitbeast":
            return await interaction.response.send_modal(_BitBeastModal(self.view_ref))
        _kind, label, field_label, placeholder = next(
            row for row in self.KINDS if row[0] == kind)
        modal = _AddModal(self.view_ref, kind, f"Add {label}", field_label, placeholder)
        await interaction.response.send_modal(modal)


class _BeyCorruptionSelect(discord.ui.Select):
    """Form choice belongs to the particular reward just added to the builder."""
    def __init__(self, view, reward):
        from utils import corruption_awards as CA
        self.view_ref = view
        self.reward = reward
        chosen = (reward or {}).get("corruption") or CA.NORMAL
        super().__init__(placeholder=("Corruption form for last Bey" if reward else "Corruption — add a Beyblade first"),
                         disabled=reward is None, row=2,
                         options=[discord.SelectOption(label=label, value=key, default=key == chosen)
                                  for key, label in CA.choices()])

    async def callback(self, interaction):
        if not await self.view_ref.guard(interaction):
            return
        if not self.view_ref.can_issue_corruption:
            return await interaction.response.send_message("Corruption rewards are available only through /admin.", ephemeral=True)
        latest = next((r for r in reversed(self.view_ref.rewards) if r.get("kind") == "blade"), None)
        if latest is None or latest is not self.reward:
            return await interaction.response.send_message("That reward selection changed. Pick its form again.", ephemeral=True)
        from utils import corruption_awards as CA
        from utils.character_registry import REGISTRY
        try:
            form = CA.validate(REGISTRY.find_bey(latest["value"]), self.values[0])
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        if form:
            latest["corruption"] = form
        else:
            latest.pop("corruption", None)
        if not CA.boost_unlocked(form):
            latest.pop("corruption_boost", None)
        self.view_ref.note_line = f"✅ Set **{latest['value']}** gift to **{CA.label(form) or 'Normal'}**."
        await self.view_ref.refresh(interaction)


class _BeyBoostSelect(discord.ui.Select):
    """Adjust only the last reward, with a form-bound stale-menu check."""
    def __init__(self, view, reward):
        from utils import corruption_awards as CA
        self.view_ref, self.reward = view, reward
        self.form = (reward or {}).get("corruption")
        chosen = str((reward or {}).get("corruption_boost", "AUTO"))
        unlocked = CA.boost_unlocked(self.form)
        super().__init__(placeholder="Corruption Boost for last Bey" if unlocked else "Boost locked — requires FC+",
                         disabled=not unlocked, row=3,
                         options=[discord.SelectOption(label=label, value=key, default=key == chosen)
                                  for key, label in CA.boost_choices()])

    async def callback(self, interaction):
        if not await self.view_ref.guard(interaction):
            return
        if not self.view_ref.can_issue_corruption:
            return await interaction.response.send_message("Corruption rewards are available only through /admin.", ephemeral=True)
        latest = next((r for r in reversed(self.view_ref.rewards) if r.get("kind") == "blade"), None)
        if latest is None or latest is not self.reward or latest.get("corruption") != self.form:
            return await interaction.response.send_message("That reward selection changed. Pick its Boost again.", ephemeral=True)
        from utils import corruption_awards as CA
        from utils.character_registry import REGISTRY
        try:
            form = CA.validate(REGISTRY.find_bey(latest["value"]), self.form)
            if not CA.boost_unlocked(form):
                raise ValueError("Corruption Boost is locked until FC.")
            raw = self.values[0]
            level = CA.validate_boost(form, None if raw == "AUTO" else raw)
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        if raw == "AUTO":
            latest.pop("corruption_boost", None)
        else:
            latest["corruption_boost"] = level
        self.view_ref.note_line = f"✅ Set **{latest['value']}** gift to **{CA.boost_label(level)}**."
        await self.view_ref.refresh(interaction)


class CodeBuilderView(discord.ui.View):
    def __init__(self, bot, invoker_id: int, *,
                 max_rarity: Optional[str] = None, scope: str = "admin") -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.invoker_id = int(invoker_id)
        self.max_rarity = max_rarity
        self.scope = scope
        self.rewards: list[dict] = []
        self.uses = 0
        self.days = 0
        self.note = ""
        self.note_line = ""
        self._created = False
        self.rebuild()

    @property
    def can_issue_corruption(self) -> bool:
        from types import SimpleNamespace
        from cogs.admin import actions as A
        return (self.scope == "admin" and not self.max_rarity
                and A.is_owner(SimpleNamespace(id=self.invoker_id)))

    async def guard(self, interaction: discord.Interaction) -> bool:
        from cogs.admin import actions as A
        allowed = (
            A.is_owner(interaction.user) or A.is_staff(interaction.user)
            if self.scope == "staff" or self.max_rarity
            else A.is_owner(interaction.user)
        )
        if self._created:
            await interaction.response.send_message("This code is already created.", ephemeral=True)
            return False
        if interaction.user.id != self.invoker_id or not allowed:
            await interaction.response.send_message("That panel isn't yours.",
                                                    ephemeral=True)
            return False
        return True

    def rebuild(self) -> None:
        self.clear_items()
        self.add_item(RewardKindSelect(self))
        for item in (self.bey_level, self.details, self.clear_rewards, self.create_code_btn):
            self.add_item(item)
        blade = next((r for r in reversed(self.rewards) if r.get("kind") == "blade"), None)
        if self.can_issue_corruption:
            self.add_item(_BeyCorruptionSelect(self, blade))
            self.add_item(_BeyBoostSelect(self, blade))

    def embed(self) -> discord.Embed:
        e = discord.Embed(title="🎟️  Build a gift code", colour=0x9B59B6)
        if self.max_rarity:
            e.description = f"Tier limit: up to **{self.max_rarity}** only."
        elif self.can_issue_corruption:
            e.description = "Choose **Beyblade** to select its level, quantity (up to 2,000), Corruption form, and Boost level (FC+)."
        e.add_field(name="Rewards so far",
                    value=R.describe(self.rewards)[:1024] if self.rewards
                    else "none yet — pick one below",
                    inline=False)
        e.add_field(name="Uses", value=("unlimited" if not self.uses else str(self.uses)),
                    inline=True)
        e.add_field(name="Expires", value=("never" if not self.days else f"in {self.days}d"),
                    inline=True)
        if self.note:
            e.add_field(name="Note", value=self.note, inline=False)
        if self.note_line:
            e.add_field(name="​", value=self.note_line, inline=False)
        return e

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.rebuild()
        await self.deliver(interaction, self.embed())

    async def deliver(self, interaction: discord.Interaction, embed: discord.Embed) -> None:
        """Do not hide a successful selection or minted code after a failed edit."""
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(embed=embed, view=self)
            else:
                await interaction.response.edit_message(embed=embed, view=self)
        except discord.HTTPException:
            log.warning("Gift-code panel edit failed; sending a private replacement", exc_info=True)
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, view=self, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, view=self, ephemeral=True)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True


    @discord.ui.button(label="Bey level", emoji="🎚️", row=1,
                       style=discord.ButtonStyle.secondary)
    async def bey_level(self, interaction: discord.Interaction, _b) -> None:
        if not await self.guard(interaction):
            return
        blade = next((r for r in reversed(self.rewards) if r.get("kind") == "blade"), None)
        if blade is None:
            return await interaction.response.send_message(
                "❌ Add a Beyblade reward first, then set its level.", ephemeral=True)
        current = max(1, min(100, int(blade.get("level", 1) or 1)))
        await interaction.response.send_modal(_BeyLevelModal(self, current))

    @discord.ui.button(label="Details (uses / expiry / note)", emoji="📝", row=1,
                       style=discord.ButtonStyle.secondary)
    async def details(self, interaction: discord.Interaction, _b) -> None:
        if not await self.guard(interaction):
            return
        await interaction.response.send_modal(_MetaModal(self))

    @discord.ui.button(label="Clear rewards", emoji="🗑️", row=1,
                       style=discord.ButtonStyle.danger)
    async def clear_rewards(self, interaction: discord.Interaction, _b) -> None:
        if not await self.guard(interaction):
            return
        self.rewards = []
        self.note_line = "🗑️ Cleared."
        await self.refresh(interaction)

    @discord.ui.button(label="Create code", emoji="✅", row=1,
                       style=discord.ButtonStyle.success)
    async def create_code_btn(self, interaction: discord.Interaction, _b) -> None:
        if not await self.guard(interaction):
            return
        if not self.rewards:
            self.note_line = "❌ Add at least one reward first."
            return await self.refresh(interaction)

        try:
            key, entry = R.create_code(self.rewards, self.uses, self.days, self.note,
                                       self.invoker_id, allow_corruption=self.can_issue_corruption,
                                       allow_new_blader_gifts=self.can_issue_corruption)
        except ValueError as exc:
            self.note_line = f"❌ {exc}"
            return await self.refresh(interaction)
        self._created = True
        e = discord.Embed(
            title="🎟️  Code created", colour=0x2ECC71,
            description=f"## `{R._pretty(key)}`\n\n{R.describe(entry['rewards'])}")
        e.add_field(name="Uses", value=("unlimited" if not self.uses else str(self.uses)),
                    inline=True)
        e.add_field(name="Expires",
                    value=("never" if not entry["expires"]
                          else f"<t:{int(entry['expires'])}:R>"),
                    inline=True)
        if self.note:
            e.add_field(name="Note", value=self.note, inline=False)
        e.set_footer(text="Players claim it with ;redeem <code>")
        for child in self.children:
            child.disabled = True
        try:
            await self.deliver(interaction, e)
        finally:
            self.stop()
