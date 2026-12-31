"""
cogs/ui/deck_ui.py
------------------
3-Beyblade Burst Rival Deck management UI and prefix commands.

  ;deck [@user]               (;rivaldeck alias)
  ;deck set <1|2|3> <bey>     Equip an official Bey, #slot, Boss Copy, or Custom Bey
  ;deck swap <1|2|3> <1|2|3>  Reorder deck slots (Slot 1 stays synced with active Bey)
  ;deck clear <2|3>           Clear Slot 2 or Slot 3
"""
from __future__ import annotations

import math
import re
from typing import Optional

import discord
from discord.ext import commands

from utils.bey_components import assemble, reconcile
from utils.bey_deck import (
    DECK_SIZE,
    DeckError,
    clear_deck_slot,
    filled_deck_slots,
    get_deck_slots,
    is_equipped_in_deck,
    scoped_profile_for_slot,
    set_deck_slot,
    swap_deck_slots,
)
from utils.database import get_user, mutate_user
from utils.embeds import RARITY_EMOJIS, rarity_colour
from utils.hp_system import blade_hp_stat, max_hp_for_blade
from utils.loadout import bey_level_and_stats, part_bonuses
from utils.mobile_ui import trunc as _trunc

MAX_SELECT_OPTIONS = 25
VIEW_TIMEOUT = 180
TYPE_EMOJI = {"attack": "⚔️", "defense": "🛡️", "stamina": "🌀", "balance": "⚖️"}
SLOT_LABELS = {
    0: "🛡️ Slot 1 (Primary)",
    1: "⚔️ Slot 2",
    2: "🔥 Slot 3",
}


def _collect_deck_candidates(profile: dict) -> list[dict]:
    """Build selectable Bey entries across Custom Bey, Boss Copies, and Official Beys."""
    reconcile(profile)
    slots = get_deck_slots(profile)
    slot_by_token: dict[tuple[str, str], int] = {}
    slot_by_species: dict[str, int] = {}
    for idx, entry in enumerate(slots):
        if entry is None:
            continue
        slot_by_token[(entry["kind"], str(entry["id"]).casefold())] = idx + 1
        slot_by_species[str(entry["name"]).strip().casefold()] = idx + 1

    candidates: list[dict] = []

    custom = profile.get("custom_bey")
    if isinstance(custom, dict) and custom.get("name"):
        status = custom.get("approval_status", "approved")
        if status in ("approved", None) or profile.get("active_custom_bey"):
            name = str(custom["name"])
            slot_num = slot_by_token.get(("custom", "custom")) or slot_by_species.get(name.casefold())
            candidates.append({
                "token": "custom",
                "kind": "custom",
                "name": name,
                "rarity": custom.get("rarity", "Custom"),
                "sub": "Custom Bey · Approved",
                "deck_slot": slot_num,
                "species_in_slot": slot_by_species.get(name.casefold()),
            })

    try:
        from cogs.battle.boss import boss_copy as _bc, boss_info as _bi
        for c in (profile.get("boss_copies") or []):
            src = _bi.REGISTRY.get(c.get("source"))
            if src is None:
                continue
            cid = str(c["id"])
            desc = _bc.describe(c, src)
            name = str(c["name"])
            slot_num = slot_by_token.get(("copy", cid.casefold()))
            candidates.append({
                "token": f"copy:{cid}",
                "kind": "copy",
                "id": cid,
                "name": name,
                "rarity": desc.get("rarity", "?"),
                "sub": f"Boss Copy · {c.get('grade', '?')} · #{cid}",
                "deck_slot": slot_num,
                "species_in_slot": slot_by_species.get(name.casefold()),
            })
    except Exception:
        pass

    custom_name_cf = str((custom or {}).get("name") or "").strip().casefold()
    for inv_idx, inst in enumerate(profile.get("bey_instances") or [], start=1):
        name = str(inst.get("name") or "?")
        if custom_name_cf and name.strip().casefold() == custom_name_cf:
            continue
        iid = str(inst.get("instance_id") or "")
        slot_num = slot_by_token.get(("instance", iid.casefold()))
        lvl = int((profile.get("bey_levels") or {}).get(name, 1) or 1)
        part_names = [
            str(p) for p in (inst.get("parts") or {}).values()
            if isinstance(p, str) and p
        ] if isinstance(inst.get("parts"), dict) else []
        parts_txt = " · " + ", ".join(part_names) if part_names else ""
        candidates.append({
            "token": f"inst:{iid}",
            "kind": "instance",
            "id": iid,
            "name": name,
            "rarity": "Official",
            "sub": f"Inv #{inv_idx} · Lv.{lvl}{parts_txt}",
            "deck_slot": slot_num,
            "species_in_slot": slot_by_species.get(name.strip().casefold()),
        })

    return candidates


def _resolve_deck_target(profile: dict, query: str) -> dict:
    """Resolve a user text target (`Valtryek`, `#2`, `#c4a9`, `copy:c4a9`) to `set_deck_slot` kwargs."""
    reconcile(profile)
    raw = str(query or "").strip()
    if not raw:
        raise DeckError("Provide a Beyblade name, inventory `#slot`, or Boss Copy `#id`.")

    low = raw.casefold()
    copies = profile.get("boss_copies") or []
    instances = profile.get("bey_instances") or []
    custom = profile.get("custom_bey")

    # Explicit copy:<id> or #<copy_id>
    clean_id = raw[5:].strip() if low.startswith("copy:") else raw.lstrip("#").strip()
    for c in copies:
        if str(c.get("id", "")).casefold() == clean_id.casefold():
            return {"copy_id": str(c["id"])}

    # Inventory #N index (e.g. "#2" -> 2nd inventory Bey)
    m = re.fullmatch(r"#(\d+)", raw)
    if m:
        inv_pos = int(m.group(1))
        if 1 <= inv_pos <= len(instances):
            inst = instances[inv_pos - 1]
            if isinstance(custom, dict) and str(custom.get("name", "")).casefold() == str(inst.get("name", "")).casefold():
                return {"custom": True}
            return {"instance_id": str(inst["instance_id"])}
        raise DeckError(f"Inventory slot `#{inv_pos}` does not exist (you own {len(instances)} Bey(s)).")

    # Exact custom bey name
    if isinstance(custom, dict) and custom.get("name"):
        if str(custom["name"]).casefold() == low:
            return {"custom": True}

    # Exact official inventory match
    for inst in instances:
        if str(inst.get("name", "")).casefold() == low:
            return {"bey_name": str(inst["name"])}

    # Exact Boss Copy name match
    for c in copies:
        if str(c.get("name", "")).casefold() == low:
            return {"copy_id": str(c["id"])}

    # Substring fallback across owned Beys & Boss Copies
    matched_names: list[str] = []
    for inst in instances:
        nm = str(inst.get("name", ""))
        if low in nm.casefold() and nm not in matched_names:
            matched_names.append(nm)
    if len(matched_names) == 1:
        if isinstance(custom, dict) and str(custom.get("name", "")).casefold() == matched_names[0].casefold():
            return {"custom": True}
        return {"bey_name": matched_names[0]}
    if len(matched_names) > 1:
        sample = ", ".join(f"**{n}**" for n in matched_names[:5])
        raise DeckError(f"Multiple owned Beys match `{raw}`: {sample}. Be more specific or use `#slot`.")

    if isinstance(custom, dict) and custom.get("name") and low in str(custom["name"]).casefold():
        return {"custom": True}

    matched_copies = [c for c in copies if low in str(c.get("name", "")).casefold()]
    if len(matched_copies) == 1:
        return {"copy_id": str(matched_copies[0]["id"])}
    if len(matched_copies) > 1:
        sample = ", ".join(f"**{c['name']}** (`#{c['id']}`)" for c in matched_copies[:5])
        raise DeckError(f"Multiple Boss Copies match `{raw}`: {sample}. Use `#<id>` to select one.")

    raise DeckError(f"You don't own any Beyblade matching `{raw}`.")


def _auto_fill_deck(profile: dict) -> list[tuple[int, dict]]:
    """Fill empty Deck Slots 2–3 with the strongest/first unique owned Beys."""
    reconcile(profile)
    slots = get_deck_slots(profile)
    added: list[tuple[int, dict]] = []
    candidates = _collect_deck_candidates(profile)
    for slot_idx in range(DECK_SIZE):
        if slots[slot_idx] is not None:
            continue
        used_species = {str(s["name"]).strip().casefold() for s in slots if s is not None}
        pick = next(
            (c for c in candidates if c["name"].strip().casefold() not in used_species),
            None,
        )
        if pick is None:
            break
        if pick["kind"] == "custom":
            entry = set_deck_slot(profile, slot_idx, custom=True)
        elif pick["kind"] == "copy":
            entry = set_deck_slot(profile, slot_idx, copy_id=pick["id"])
        else:
            entry = set_deck_slot(profile, slot_idx, instance_id=pick["id"])
        slots = get_deck_slots(profile)
        added.append((slot_idx + 1, entry))
    return added


def _format_slot_field(profile: dict, slot_idx: int, entry: Optional[dict]) -> tuple[str, str]:
    header = SLOT_LABELS.get(slot_idx, f"Slot {slot_idx + 1}")
    if entry is None:
        return (
            f"{header} — *Empty*",
            "Select this slot and pick a unique Beyblade below to unlock 3-on-3 Rival battles.",
        )

    scoped, blade, copy = scoped_profile_for_slot(profile, entry)
    if blade is None:
        return (f"{header} — {entry['name']}", "⚠️ Could not load blade data.")

    from utils.spin_mode import resolve as resolve_spin
    blade = resolve_spin(scoped, blade)
    if entry["kind"] == "instance" and "main_frame" in blade:
        blade, _ = assemble(scoped, blade)
    lvl, norm_stats = bey_level_and_stats(scoped, blade)
    pdeltas = part_bonuses(scoped, blade) if copy is None else {}
    stats = norm_stats or (blade.get("stats") or {})
    eff = dict(blade, stats=stats, level=lvl)

    rarity = eff.get("rarity", blade.get("rarity", "Common"))
    btype = str(eff.get("type", blade.get("type", "Balance"))).title()
    spin = str(eff.get("spin", blade.get("spin", "")) or "").upper()
    hp = blade_hp_stat(eff) + int(pdeltas.get("hp", 0) or 0)
    max_hp = max_hp_for_blade(dict(eff, stats={**stats, "hp": hp}))
    atk = max(0, int(stats.get("attack", 0)) + int(pdeltas.get("attack", 0) or 0))
    def_ = max(0, int(stats.get("defense", 0)) + int(pdeltas.get("defense", 0) or 0))
    sta = max(0, int(stats.get("stamina", 0)) + int(pdeltas.get("stamina", 0) or 0))
    lvl = int(lvl or 1)

    r_em = RARITY_EMOJIS.get(rarity, "⚪")
    t_em = TYPE_EMOJI.get(btype.lower(), "⚖️")

    if copy is not None:
        kind_tag = f"🧬 Boss Copy · **{copy.get('grade', '?')}** · `#{copy['id']}`"
    elif entry["kind"] == "custom":
        kind_tag = f"✨ Custom Bey · Lv.{lvl}"
    else:
        kind_tag = f"Lv.{lvl}"

    spin_txt = f" · `{spin}-Spin`" if spin else ""
    parts_txt = ""
    if entry["kind"] == "instance":
        for inst in (profile.get("bey_instances") or []):
            if inst.get("instance_id") == entry["id"]:
                pdict = inst.get("parts") if isinstance(inst.get("parts"), dict) else {}
                pnames = [str(v) for v in pdict.values() if isinstance(v, str) and v]
                if pnames:
                    parts_txt = f"\n⚙️ Parts: `{', '.join(pnames)}`"
                break

    value = (
        f"{r_em} **{entry['name']}** ({kind_tag})\n"
        f"{t_em} {btype}{spin_txt} · ❤️ **{hp}** HP (`{max_hp}` pool) · "
        f"⚔️ `{atk}` · 🛡️ `{def_}` · 🌀 `{sta}`"
        f"{parts_txt}"
    )
    return header, value


def build_deck_embed(
    target: discord.abc.User,
    profile: dict,
    *,
    selected_slot: Optional[int] = None,
    swap_mode: bool = False,
    notice: Optional[str] = None,
) -> discord.Embed:
    """Render a player's 3-slot Beyblade Burst Rival Deck embed."""
    reconcile(profile)
    slots = get_deck_slots(profile)
    filled = filled_deck_slots(profile)

    primary_color = discord.Color.blurple()
    if slots[0] is not None:
        _, first_blade, _ = scoped_profile_for_slot(profile, slots[0])
        if first_blade:
            primary_color = rarity_colour(first_blade.get("rarity", "Common"))

    status_line = (
        "✅ **3-on-3 Rival Mode Ready** — Strict order: Slot 1 → Slot 2 → Slot 3 (loops on ties)"
        if len(filled) == DECK_SIZE
        else f"⚠️ **{len(filled)}/{DECK_SIZE} Slots Equipped** — Equip **{DECK_SIZE - len(filled)}** more unique Bey(s) for `;rivalbattle` / `/battle format:3v3`."
    )
    lines = [status_line]
    if selected_slot is not None:
        if swap_mode:
            lines.append(f"🔄 **Swap Mode:** Click **Slot 1 / 2 / 3** to swap positions with **Slot {selected_slot + 1}**.")
        else:
            lines.append(f"✏️ **Editing Slot {selected_slot + 1}** — Pick a Bey below, or run `;deck set {selected_slot + 1} <bey>`.")
    if notice:
        lines.append(f"> {notice}")

    embed = discord.Embed(
        title=f"🛡️ {target.display_name}'s Rival Deck",
        description="\n".join(lines),
        color=primary_color,
    )
    for idx in range(DECK_SIZE):
        marker = " ◀️" if selected_slot == idx else ""
        fname, fval = _format_slot_field(profile, idx, slots[idx])
        embed.add_field(name=f"{fname}{marker}", value=fval, inline=False)

    embed.set_footer(text=";deck set <1|2|3> <bey>  ·  ;deck swap <a> <b>  ·  ;deck clear <2|3>  ·  ;rivalbattle @user")
    return embed


class DeckView(discord.ui.View):
    """Interactive 3-slot Beyblade Deck manager (`;deck`)."""

    def __init__(
        self,
        owner: discord.abc.User,
        target: discord.abc.User,
        profile: dict,
        *,
        selected_slot: int = 0,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner = owner
        self.target = target
        self.can_edit = owner.id == target.id
        self.profile = profile
        self.selected_slot = max(0, min(DECK_SIZE - 1, selected_slot))
        self.swap_mode = False
        self.page = 0
        self.notice: Optional[str] = None
        self.candidates: list[dict] = _collect_deck_candidates(profile) if self.can_edit else []
        self._rebuild()

    @classmethod
    async def create(
        cls,
        owner: discord.abc.User,
        target: discord.abc.User,
        *,
        selected_slot: int = 0,
    ) -> "DeckView":
        prof = await get_user(target.id)
        return cls(owner, target, prof, selected_slot=selected_slot)

    async def _reload(self) -> None:
        self.profile = await get_user(self.target.id)
        self.candidates = _collect_deck_candidates(self.profile) if self.can_edit else []
        pages = self._pages()
        self.page = max(0, min(self.page, pages - 1))
        self._rebuild()

    def _pages(self) -> int:
        return max(1, math.ceil(len(self.candidates) / MAX_SELECT_OPTIONS))

    def build_embed(self) -> discord.Embed:
        return build_deck_embed(
            self.target,
            self.profile,
            selected_slot=self.selected_slot if self.can_edit else None,
            swap_mode=self.swap_mode if self.can_edit else False,
            notice=self.notice,
        )

    def _rebuild(self) -> None:
        self.clear_items()
        if not self.can_edit:
            return

        slots = get_deck_slots(self.profile)

        # Row 0: Slot 1 / 2 / 3 selectors + Swap + Clear
        for idx in range(DECK_SIZE):
            is_sel = idx == self.selected_slot
            style = (
                discord.ButtonStyle.success if (is_sel and not self.swap_mode)
                else discord.ButtonStyle.primary if is_sel
                else discord.ButtonStyle.secondary
            )
            btn = discord.ui.Button(
                label=f"Slot {idx + 1}" + (" ★" if idx == 0 else ""),
                style=style,
                row=0,
            )
            btn.callback = self._make_slot_cb(idx)
            self.add_item(btn)

        swap_btn = discord.ui.Button(
            label="🔄 Cancel Swap" if self.swap_mode else "🔄 Swap",
            style=discord.ButtonStyle.primary if self.swap_mode else discord.ButtonStyle.secondary,
            row=0,
        )
        swap_btn.callback = self._swap_toggle_cb
        self.add_item(swap_btn)

        clr_btn = discord.ui.Button(
            label="🗑️ Clear",
            style=discord.ButtonStyle.danger,
            row=0,
            disabled=(self.selected_slot == 0 or slots[self.selected_slot] is None),
        )
        clr_btn.callback = self._clear_cb
        self.add_item(clr_btn)

        # Row 1: Owned Bey selector (25 per page)
        start = self.page * MAX_SELECT_OPTIONS
        chunk = self.candidates[start:start + MAX_SELECT_OPTIONS]
        if chunk:
            opts = []
            for item in chunk:
                dslot = item.get("deck_slot")
                sp_slot = item.get("species_in_slot")
                badge = f"[S{dslot}] " if dslot else (f"[Same species in S{sp_slot}] " if sp_slot else "")
                opts.append(discord.SelectOption(
                    label=_trunc(f"{badge}{item['name']}", 100) or "?",
                    description=_trunc(item["sub"], 100),
                    value=item["token"],
                    emoji="✅" if dslot else None,
                ))
            sel = discord.ui.Select(
                placeholder=f"Equip Bey into Slot {self.selected_slot + 1}...",
                options=opts,
                row=1,
            )
            sel.callback = self._pick_cb
            self.add_item(sel)

        # Row 2: Pagination + Auto-Fill
        pages = self._pages()
        if pages > 1:
            prev_btn = discord.ui.Button(label="⬅️", style=discord.ButtonStyle.secondary, row=2, disabled=(self.page <= 0))
            prev_btn.callback = self._prev_cb
            self.add_item(prev_btn)

            ind_btn = discord.ui.Button(label=f"Page {self.page + 1}/{pages}", style=discord.ButtonStyle.secondary, row=2, disabled=True)
            self.add_item(ind_btn)

            next_btn = discord.ui.Button(label="➡️", style=discord.ButtonStyle.secondary, row=2, disabled=(self.page >= pages - 1))
            next_btn.callback = self._next_cb
            self.add_item(next_btn)

        has_empty = any(s is None for s in slots)
        auto_btn = discord.ui.Button(
            label="✨ Auto-Fill Empty",
            style=discord.ButtonStyle.secondary,
            row=2,
            disabled=not has_empty,
        )
        auto_btn.callback = self._autofill_cb
        self.add_item(auto_btn)

    async def _guard_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message(
                "Only the deck owner can edit this Rival Deck. Run `;deck` for your own!",
                ephemeral=True,
            )
            return False
        return True

    def _make_slot_cb(self, idx: int):
        async def _cb(interaction: discord.Interaction) -> None:
            if not await self._guard_owner(interaction):
                return
            if self.swap_mode:
                if idx == self.selected_slot:
                    self.swap_mode = False
                    self.notice = None
                else:
                    src, dst = self.selected_slot, idx
                    try:
                        await mutate_user(self.owner.id, lambda prof: swap_deck_slots(prof, src, dst))
                    except DeckError as exc:
                        self.swap_mode = False
                        return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
                    self.swap_mode = False
                    self.selected_slot = dst
                    self.notice = f"Swapped **Slot {src + 1}** ↔ **Slot {dst + 1}**."
                await self._reload()
                return await interaction.response.edit_message(embed=self.build_embed(), view=self)

            self.selected_slot = idx
            self.notice = None
            self._rebuild()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

        return _cb

    async def _swap_toggle_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        self.swap_mode = not self.swap_mode
        self.notice = None
        self._rebuild()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _clear_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        slot = self.selected_slot
        try:
            removed = await mutate_user(self.owner.id, lambda prof: clear_deck_slot(prof, slot))
        except DeckError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        self.swap_mode = False
        self.notice = f"Cleared **Slot {slot + 1}** ({removed['name'] if removed else 'Empty'})."
        await self._reload()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _pick_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        token = interaction.data["values"][0]
        slot = self.selected_slot

        def _apply(prof: dict) -> dict:
            if token == "custom":
                return set_deck_slot(prof, slot, custom=True)
            if token.startswith("copy:"):
                return set_deck_slot(prof, slot, copy_id=token[5:])
            if token.startswith("inst:"):
                return set_deck_slot(prof, slot, instance_id=token[5:])
            raise DeckError("Invalid selection token.")

        try:
            entry = await mutate_user(self.owner.id, _apply)
        except DeckError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)

        self.swap_mode = False
        self.notice = f"Equipped **{entry['name']}** in **Slot {slot + 1}**."
        await self._reload()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _prev_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        self.page = max(0, self.page - 1)
        self._rebuild()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _next_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        self.page = min(self._pages() - 1, self.page + 1)
        self._rebuild()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _autofill_cb(self, interaction: discord.Interaction) -> None:
        if not await self._guard_owner(interaction):
            return
        added = await mutate_user(self.owner.id, _auto_fill_deck)
        if not added:
            self.notice = "No additional unique Bey species are available to fill empty slots."
        else:
            summary = ", ".join(f"Slot {s}: **{e['name']}**" for s, e in added)
            self.notice = f"Auto-filled {summary}."
        self.swap_mode = False
        await self._reload()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


class DeckCog(commands.Cog, name="Deck"):
    """Manage your 3-Beyblade Burst Rival Deck."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.group(name="deck", aliases=["rivaldeck"], invoke_without_command=True)
    async def deck_cmd(self, ctx: commands.Context, member: Optional[discord.Member] = None) -> None:
        """View or interactively edit your 3-Beyblade Rival Deck."""
        target = member or ctx.author
        view = await DeckView.create(ctx.author, target)
        await ctx.send(embed=view.build_embed(), view=view)

    @deck_cmd.error
    async def _deck_cmd_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.send(
                "Usage: `;deck [@user]`, `;deck set <1|2|3> <bey | #slot | #copy_id>`, "
                "`;deck swap <1|2|3> <1|2|3>`, or `;deck clear <2|3>`."
            )
            return
        raise error

    @deck_cmd.command(name="set", aliases=["equip", "add"])
    async def deck_set(self, ctx: commands.Context, slot: int, *, bey: str) -> None:
        """Equip an official Beyblade, inventory #slot, Boss Copy, or Custom Bey into Slot 1–3."""
        if not 1 <= slot <= DECK_SIZE:
            return await ctx.send("❌ Slot must be **1**, **2**, or **3**.")

        def _apply(prof: dict) -> dict:
            kw = _resolve_deck_target(prof, bey)
            return set_deck_slot(prof, slot - 1, **kw)

        try:
            entry = await mutate_user(ctx.author.id, _apply)
        except DeckError as exc:
            return await ctx.send(f"❌ {exc}")

        prof = await get_user(ctx.author.id)
        filled = len(filled_deck_slots(prof))
        ready_txt = " — ✅ **3-on-3 Rival Ready!**" if filled == DECK_SIZE else f" ({filled}/{DECK_SIZE} equipped)"
        await ctx.send(f"🛡️ Equipped **{entry['name']}** in **Deck Slot {slot}**{ready_txt}.")

    @deck_cmd.command(name="swap", aliases=["move", "reorder"])
    async def deck_swap(self, ctx: commands.Context, slot_a: int, slot_b: int) -> None:
        """Swap two deck slots (e.g. `;deck swap 1 2`)."""
        if not (1 <= slot_a <= DECK_SIZE and 1 <= slot_b <= DECK_SIZE):
            return await ctx.send("❌ Deck slots must be **1**, **2**, or **3**.")
        try:
            await mutate_user(ctx.author.id, lambda prof: swap_deck_slots(prof, slot_a - 1, slot_b - 1))
        except DeckError as exc:
            return await ctx.send(f"❌ {exc}")
        await ctx.send(f"🔄 Swapped **Deck Slot {slot_a}** ↔ **Deck Slot {slot_b}**.")

    @deck_cmd.command(name="clear", aliases=["remove", "unequip"])
    async def deck_clear(self, ctx: commands.Context, slot: int) -> None:
        """Clear Deck Slot 2 or Slot 3."""
        if not 1 <= slot <= DECK_SIZE:
            return await ctx.send("❌ Deck slot must be **1**, **2**, or **3**.")
        try:
            removed = await mutate_user(ctx.author.id, lambda prof: clear_deck_slot(prof, slot - 1))
        except DeckError as exc:
            return await ctx.send(f"❌ {exc}")
        name = removed["name"] if removed else "Empty"
        await ctx.send(f"🗑️ Cleared **Deck Slot {slot}** (**{name}**).")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DeckCog(bot))
