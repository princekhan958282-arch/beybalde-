"""
cogs/ui/inventory_ui.py
-----------------------
Unified Inventory System — mobile-first UI.

  ;inventory / ;inv [@user]

Design rules (phone-screen optimised):
  • 6 items per page, 2 short lines each — fits one screen, no scrolling
  • Row 0: category dropdown — Beys, Bladers, Bit Beasts, Parts, Copies
  • Row 1: Previous | Page x/y (tap to jump) | Next | Favorites | Bulk Sell (on Bey tabs)
  • Row 2: equipment dropdown → exact copy or detail → action dropdown
  • Optional rarity filter below equipment; all navigation edits the SAME message
  • Inventory snapshot cached on the view; refreshed only after an equip action
  • Max 5 component rows, ≤5 buttons per row, ≤25 options per select

Duplicates are grouped by canonical Bey species before pagination. Every
physical instance and attached part remains in the profile, and selecting a
stack opens a paginated exact-copy picker. Only a selected copy's mounted build
is assembled; the list uses labeled stock stats. Rarity filters, page jumps,
and 12-entry Bey pages still support large collections within Discord limits.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import logging
import os

import discord
from discord.ext import commands

from utils.database import (
    get_user, update_user, beyblade_ref, mutate_user,
    set_equipped_avatar, set_equipped_bit_beast,
)
from utils.embeds import RARITY_EMOJIS, rarity_colour
from utils.mobile_ui import trunc as _trunc
from utils.hp_system import blade_hp_stat, max_hp_for_blade
from utils import info_card
from cogs.economy.shop import PARTS_CATALOG
from cogs.economy.shop import part_penalties as _part_penalties

ITEMS_PER_PAGE = 6
VIEW_TIMEOUT   = 180
log = logging.getLogger(__name__)

# Per-tab page size. Beys get the big page — their line is two short ones and
# a page of 12 is ~900 characters against Discord's 4,096-character embed
# description limit, so there is headroom even at the longest blade names.
PAGE_SIZE = {"favorite": 12, "bey": 12, "all": 12, "copy": 8, "blader": 6, "bit_beast": 6, "avatar": 6}

# Discord's hard limit on an item or rarity select. The numeric page modal
# reaches every page without consuming another select row.
MAX_SELECT_OPTIONS = 25

# Filterable tabs are the ones whose items carry a rarity. Parts do not.
RARITY_TABS = ("favorite", "bey", "copy", "blader", "bit_beast", "avatar", "all")

# The "no filter" option's value. It CANNOT be the empty string: Discord
# requires a select option's value to be 1–100 characters and rejects the whole
# message with a 400 at send time, so `;inv` did not degrade — it stopped
# opening at all for anyone holding two or more rarities.
#
# `__all__` is this codebase's existing sentinel for exactly this, in
# `profile.RaritySelect` (the `;list` rarity filter) and in
# `achievements.py`. Same spelling here so there is one idiom, not three.
ALL_RARITIES = "__all__"

TYPE_EMOJI = {"attack": "⚔️", "defense": "🛡️", "stamina": "🌀", "balance": "⚖️"}
CATEGORIES = [("bey", "🌀 Beys"), ("blader", "👤 Bladers"),
              ("bit_beast", "🐉 Bit Beasts"), ("part", "⚙️ Parts"), ("copy", "🧬 Copies"),
              ("favorite", "⭐ Favorites")]

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_AVATAR_PATH = os.path.join(_PROJECT_ROOT, "cogs", "avatar", "avatar_data.json")
_avatar_cache: dict[str, dict] | None = None


def _avatar_lookup() -> dict[str, dict]:
    """id → avatar dict, cached at module level (static data)."""
    global _avatar_cache
    if _avatar_cache is None:
        try:
            from utils.character_registry import load_avatars
            raw = load_avatars()
            _avatar_cache = {a["id"]: a for a in raw.get("avatars", [])}
        except Exception:
            _avatar_cache = {}
    return _avatar_cache


def _part_lookup(name: str) -> dict | None:
    from utils.character_registry import REGISTRY
    if REGISTRY.part(name):
        return REGISTRY.part(name)
    low = name.lower()
    return next((p for p in PARTS_CATALOG if p["name"].lower() == low), None)


def _stat_line(st: dict, hp: int | None = None) -> str:
    core = (f"`A{st.get('attack', 0)} D{st.get('defense', 0)} "
            f"S{st.get('stamina', 0)} P{st.get('special', 0)}`")
    return f"{core} `\u2764\ufe0f{hp}`" if hp is not None else core


class InventoryView(discord.ui.View):
    """One persistent view; every press rebuilds components + edits in place."""

    def __init__(self, owner: discord.Member, target: discord.Member):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.owner    = owner              # who may press buttons
        self.target   = target             # whose inventory is shown
        self.can_edit = owner.id == target.id
        self.category = "bey"
        self.page     = 0
        self.rarity: str | None = None     # active rarity filter, None = all
        self.detail: dict | None = None    # currently opened physical item
        self.copy_group: str | None = None
        self.copy_page = 0
        self._bey_groups: dict[str, dict] = {}
        self._favorite_groups: dict[str, dict] = {}
        self._bey_copies: dict[str, dict] = {}
        self._bey_part_records: dict[str, dict] = {}
        self.parts_mode = False            # "Change Parts" sub-view
        self.bulk_sale = None               # owner-only bulk sale chooser
        self.copy_sale_quote = None
        self._copy_sale_busy = False
        self.message: discord.Message | None = None
        self._cache: dict[str, list[dict]] = {}
        self._view_cache: dict[tuple, list[dict]] = {}
        self._slots: tuple[int, int] | None = None   # (used, capacity)
        self._empire_materials = (0, 0)
        # `_load_cache` now awaits the profile fetch (BUG-02) and `__init__`
        # can't await — call `InventoryView.create(...)` instead.

    @classmethod
    async def create(cls, owner: discord.Member, target: discord.Member) -> "InventoryView":
        view = cls(owner, target)
        await view._load_cache()
        view._rebuild()
        return view

    # ── Data layer (cached snapshot) ─────────────────────────────────────────

    async def _load_cache(self) -> None:
        prof = await get_user(self.target.id)
        # Prepare only plain snapshot data off the gateway thread; publish the
        # complete replacement at once, not a partially populated view.
        cache = await asyncio.to_thread(self._build_cache, prof, self.can_edit)
        self.__dict__.update(cache)

    @staticmethod
    def _build_cache(prof: dict, can_edit: bool) -> dict:
        state = SimpleNamespace(can_edit=can_edit)
        from utils.fallen_empire import passes, clones
        state._empire_materials = (passes(prof), clones(prof)) if state.can_edit else (0, 0)
        # Read once, here, off the profile this method already loaded — the
        # footer must not put a store read on every re-render.
        from utils.inventory import capacity as _cap, used as _used
        state._slots = (_used(prof), _cap(prof))
        # A copy and a database bey can share a display name, so while a copy
        # is equipped no bey should render the ✅ — active_copy is the tiebreak.
        active = ("" if prof.get("active_copy")
                  else str(prof.get("active_beyblade") or "").lower())
        custom = prof.get("custom_bey") if isinstance(prof.get("custom_bey"), dict) else None

        # Index ownership and deck membership once. Never assemble every
        # physical duplicate just to display a counted inventory row.
        from utils.bey_components import reconcile
        from utils.bey_deck import get_deck_slots
        reconcile(prof)
        deck = get_deck_slots(prof)
        deck_ids = {entry["id"]: idx for idx, entry in enumerate(deck, 1)
                    if entry and entry["kind"] == "instance"}
        copy_slots = {str(entry["id"]).casefold(): idx for idx, entry in enumerate(deck, 1)
                      if entry and entry["kind"] == "copy"}
        custom_slot = next((idx for idx, entry in enumerate(deck, 1)
                            if entry and entry["kind"] == "custom"), None)
        from utils.bey_favorites import favorite_ids
        favorites = favorite_ids(prof) if state.can_edit else set()
        groups = {}
        state._bey_copies = {}
        state._bey_part_records = {part["instance_id"]: part for part in prof.get("part_instances", [])}
        state._legacy_equipped_parts = prof.get("equipped_parts", [])
        definitions = {}
        for slot, instance in enumerate(prof["bey_instances"], 1):
            name = instance["name"]
            is_custom = bool(custom and str(name).casefold() == str(custom.get("name", "")).casefold())
            lookup_key = (is_custom, str(name).casefold())
            if lookup_key not in definitions:
                definitions[lookup_key] = (custom if is_custom else beyblade_ref(str(name))) or {}
            blade = definitions[lookup_key]
            # Canonical species IDs merge aliases but not variants or boss copies.
            key = ("custom:" if is_custom else "bey:") + str(blade.get("id") or name).casefold()
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "kind": "bey", "name": str(blade.get("name") or name),
                    "group_key": key, "count": 0, "instances": [], "favorite_count": 0,
                    "custom": is_custom, "rarity": blade.get("rarity", "?"),
                    "type": str(blade.get("type", "")).lower(),
                    "stats": blade.get("stats", {}), "hp": blade_hp_stat(blade),
                    "max_hp": max_hp_for_blade(blade), "blade": blade,
                    "image": blade.get("image_url"), "equipped": False,
                    "deck_slot": None,
                }
            iid = instance["instance_id"]
            dslot = custom_slot if is_custom else deck_ids.get(iid)
            equipped = (bool(prof.get("active_custom_bey")) if is_custom else
                        (str(name).lower() == active and iid == prof.get("active_bey_instance")))
            group["count"] += 1
            group["instances"].append(iid)
            group["favorite_count"] += int(iid in favorites)
            group["equipped"] = group["equipped"] or equipped
            group["deck_slot"] = group["deck_slot"] or dslot
            state._bey_copies[iid] = {
                "instance": instance, "inventory_slot": slot,
                "copy_number": group["count"], "group_key": key,
                "equipped": equipped, "deck_slot": dslot, "favorite": iid in favorites,
            }
        state._bey_groups = groups
        beys = list(groups.values())
        # Singletons retain one-click detail access and exact physical identity.
        for group in beys:
            if group["count"] == 1:
                group["instance_id"] = group["instances"][0]
                group["inventory_slot"] = state._bey_copies[group["instance_id"]]["inventory_slot"]

        # Favorite view groups only starred copies, not their unstarred twins.
        state._favorite_groups = {}
        for group in beys:
            if not group["favorite_count"]:
                continue
            ids = [iid for iid in group["instances"] if iid in favorites]
            filtered = {k: v for k, v in group.items() if k not in ("instance_id", "inventory_slot")}
            filtered.update(count=len(ids), instances=ids,
                            equipped=any(state._bey_copies[i]["equipped"] for i in ids),
                            deck_slot=next((state._bey_copies[i]["deck_slot"] for i in ids
                                            if state._bey_copies[i]["deck_slot"]), None))
            if len(ids) == 1:
                filtered.update(instance_id=ids[0], inventory_slot=state._bey_copies[ids[0]]["inventory_slot"])
            state._favorite_groups[group["group_key"]] = filtered

        # Boss copies are rolled INSTANCES, not entries in beyblades.json, so
        # they can't ride along in prof["inventory"] without breaking equip,
        # sell and trade — all of which resolve names against the database.
        # They get their own kind and their own category tab instead.
        copies = []
        try:
            from cogs.battle.boss import boss_copy as _bc, boss_info as _bi
            active_copy = str(prof.get("active_copy") or "").lower()
            for c in _bc.copies_from_profile(prof):
                src = _bi.REGISTRY.get(c.get("source"))
                if src is None:
                    continue
                d = _bc.describe(c, src)
                copies.append({
                    "kind": "copy", "name": c["name"], "id": c["id"],
                    "grade": c["grade"], "rarity": d["rarity"],
                    "type": str(src.get("type", "")).lower(),
                    "stats": c["stats"], "hp": c.get("card_hp", 0),
                    "total": d["total"], "band": d.get("band"),
                    "emoji": d["emoji"], "colour": d["colour"],
                    "specials": d["specials"], "ultimates": d["ultimates"],
                    "abilities": d["abilities"],
                    "awakening": c.get("awakening"),
                    "awaken_chance": c.get("awaken_chance", 0.0),
                    "loadout": c.get("loadout", ""),
                    "copy": c, "src": src,
                    "deck_slot": copy_slots.get(str(c.get("id", "")).casefold()),
                    "equipped": str(c.get("id","")).lower() == active_copy,
                })
        except Exception:
            copies = []

        eq_av = prof.get("equipped_avatar")
        eq_bb = prof.get("equipped_bit_beast")
        bladers = []
        bit_beasts = []
        from cogs.avatar import avatar_collection as AC, avatar_progress as AP
        for aid in prof.get("avatar_inventory") or []:
            av = _avatar_lookup().get(aid, {})
            from cogs.avatar.avatar_utils import is_bit_beast
            rarity = av.get("rarity", "?")
            is_bb = is_bit_beast(av)
            item_data = {
                "kind": "bit_beast" if is_bb else "blader",
                "name": f"{av.get('name', aid)} · {AC.stars(prof, aid)}★ · Lv{AP.card_level(prof, aid)}",
                "id": aid,
                "spare_copies": AC.spare_copies(prof, aid),
                "stages": AC.stages(prof, aid),
                "rarity": rarity,
                "image": av.get("image"),
                "bonuses": av.get("bonuses", {}),
                "equipped": (aid == eq_bb) if is_bb else (aid == eq_av),
            }
            if is_bb:
                bit_beasts.append(item_data)
            else:
                bladers.append(item_data)

        from utils.bey_components import owned_parts
        from utils.character_registry import REGISTRY
        raw_parts = []
        for cat in owned_parts(prof, reconciled=True):
            raw_parts.append({
                "kind": "part", "name": cat["name"], "instance_id": cat["instance_id"],
                "ptype": cat["category"], "stat": cat.get("stat"), "stats": cat["stats"],
                "bonus": cat.get("bonus", 0), "penalties": _part_penalties(cat),
                "equipped": cat["equipped_on"] == prof.get("active_bey_instance"),
                "equipped_on": cat["equipped_on"]
            })
        for nm in prof.get("parts", []):
            if REGISTRY.part(nm):
                continue
            cat = _part_lookup(nm) or {}
            raw_parts.append({
                "kind": "part", "name": nm, "instance_id": None,
                "ptype": cat.get("type", "?"), "stat": cat.get("stat"),
                "bonus": cat.get("bonus", 0), "penalties": _part_penalties(cat),
                "equipped": nm in prof.get("equipped_parts", []),
                "equipped_on": None
            })

        state._raw_parts = raw_parts
        stacked = {}
        for p in raw_parts:
            key = p["name"].casefold()
            if key not in stacked:
                stacked[key] = {
                    "kind": "part", "name": p["name"], "instance_id": p.get("instance_id"),
                    "ptype": p.get("ptype", "?"), "stat": p.get("stat"), "stats": p.get("stats"),
                    "bonus": p.get("bonus", 0), "penalties": p.get("penalties") or {},
                    "count": 0, "equipped_count": 0, "equipped": False,
                    "instances": [], "available_instances": [],
                }
            item = stacked[key]
            item["count"] += 1
            if p.get("equipped"):
                item["equipped"] = True
            if p.get("equipped_on") or p.get("equipped"):
                item["equipped_count"] += 1
            else:
                if p.get("instance_id"):
                    item["available_instances"].append(p["instance_id"])
            if p.get("instance_id"):
                item["instances"].append(p["instance_id"])

        parts = list(stacked.values())

        state._cache = {
            "bey": beys,
            "favorite": list(state._favorite_groups.values()),
            "copy": copies,
            "blader": bladers,
            "bit_beast": bit_beasts,
            "avatar": bladers,
            "part": parts,
            "all": beys + copies + bladers + bit_beasts + parts,
        }
        # The filtered view is derived from `_cache`, so it dies with it.
        state._view_cache = {}
        return vars(state)

    def _copy_part_names(self, iid: str) -> dict:
        from utils.character_registry import REGISTRY
        rec = self._bey_copies.get(iid)
        if not rec:
            return {}
        names = {}
        for slot, part_id in rec["instance"].get("parts", {}).items():
            record = self._bey_part_records.get(part_id)
            part = REGISTRY.part(record["definition_id"]) if record else None
            if part:
                names[slot] = part["name"]
        return names

    def _physical_bey(self, iid: str) -> dict | None:
        """Materialize only the selected copy's actual attached equipment."""
        rec = self._bey_copies.get(iid)
        if not rec:
            return None
        group = self._bey_groups[rec["group_key"]]
        item = {k: v for k, v in group.items() if k not in ("count", "instances")}
        item.update({k: v for k, v in rec.items() if k != "instance"})
        item["instance_id"] = iid
        item["group_count"] = group["count"]
        item["part_names"] = self._copy_part_names(iid)
        blade = item["blade"]
        if "main_frame" in blade:
            from utils.bey_components import assemble
            # The component assembler only needs this one physical instance
            # and its two part records, not the entire player's collection.
            instance = rec["instance"]
            build_profile = {
                "component_equipment_version": 2,
                "active_bey_instance": iid,
                "bey_instances": [dict(instance, name=blade["name"])],
                "part_instances": [self._bey_part_records[p] for p in instance["parts"].values()],
                "equipped_parts": self._legacy_equipped_parts,
            }
            display, _ = assemble(build_profile, blade)
            item["stats"] = display["stats"]
            item["hp"] = blade_hp_stat(display)
            item["max_hp"] = max_hp_for_blade(display)
        return item

    def _opened_group(self) -> dict | None:
        groups = self._favorite_groups if self.category == "favorite" else self._bey_groups
        return groups.get(self.copy_group)

    def _copy_pages(self) -> int:
        group = self._opened_group()
        return max(1, -(-(group["count"] if group else 0) // PAGE_SIZE["bey"]))

    def _copy_page_ids(self) -> list[str]:
        group = self._opened_group()
        if not group:
            return []
        self.copy_page = max(0, min(self.copy_page, self._copy_pages() - 1))
        per = PAGE_SIZE["bey"]
        return group["instances"][self.copy_page * per:(self.copy_page + 1) * per]

    @staticmethod
    def _count_items(items: list[dict]) -> int:
        return sum(it.get("count", 1) if it["kind"] == "bey" else 1 for it in items)

    def _copy_group_embed(self) -> discord.Embed:
        group = self._opened_group()
        lines = []
        for iid in self._copy_page_ids():
            rec = self._bey_copies[iid]
            parts = self._copy_part_names(iid)
            slot = rec["deck_slot"]
            badge = f" ✅ [S{slot}]" if slot else (" ✅" if rec["equipped"] else "")
            star = " ⭐" if rec.get("favorite") else ""
            lines.append(f"**Copy {rec['copy_number']}** · Inventory slot #{rec['inventory_slot']}{badge}{star}\n"
                         f"💿 {_trunc(parts.get('disk', '—'), 60)} · 🔩 {_trunc(parts.get('driver', '—'), 60)}")
        embed = discord.Embed(
            title=f"{_trunc(group['name'], 150)} · {group['count']:,}x (Page {self.copy_page + 1}/{self._copy_pages()})",
            description="Choose an individual copy to view or equip its exact build.\n\n" + "\n".join(lines),
            colour=rarity_colour(group["rarity"]),
        )
        return embed

    # ── Paging and filtering ─────────────────────────────────────────────────

    def _all_items(self) -> list[dict]:
        """The whole tab, before the rarity filter — what the counts are of."""
        return self._cache.get(self.category, [])

    def _items(self) -> list[dict]:
        """The tab as filtered. Memoised: this is called five times a render,
        and at 2,000 items an un-memoised filter is 10,000 comparisons a tap."""
        key = (self.category, self.rarity)
        hit = self._view_cache.get(key)
        if hit is None:
            items = self._all_items()
            if self.rarity:
                items = [it for it in items if it.get("rarity") == self.rarity]
            self._view_cache[key] = hit = items
        return hit

    def _per_page(self) -> int:
        return PAGE_SIZE.get(self.category, ITEMS_PER_PAGE)

    def _pages(self) -> int:
        return max(1, -(-len(self._items()) // self._per_page()))

    def _clamp_page(self) -> None:
        """Keep `page` inside the current view.

        Filtering 334 pages down to 2 while sitting on page 300 would otherwise
        render an empty list with both nav buttons disabled — a dead panel.
        """
        self.page = max(0, min(self.page, self._pages() - 1))

    def _page_items(self) -> list[dict]:
        per = self._per_page()
        i   = self.page * per
        return self._items()[i:i + per]

    def _rarities(self) -> list[tuple[str, int]]:
        """Rarities present in this tab, in roster order, with counts."""
        counts: dict[str, int] = {}
        for it in self._all_items():
            r = it.get("rarity")
            if r and r != "?":
                counts[r] = counts.get(r, 0) + self._count_items([it])
        order = list(RARITY_EMOJIS)
        return sorted(counts.items(),
                      key=lambda kv: (order.index(kv[0])
                                      if kv[0] in order else len(order)))

    # ── Rendering ─────────────────────────────────────────────────────────────

    @staticmethod
    def _icon(it: dict) -> str:
        if it["kind"] == "bey":
            return TYPE_EMOJI.get(it["type"], "🌀")
        if it["kind"] == "copy":
            return it.get("emoji", "🧬")
        if it["kind"] in ("blader", "avatar"):
            return "👤"
        if it["kind"] == "bit_beast":
            return "🐉"
        return {"driver": "🔩", "disk": "💿", "ring": "💍"}.get(it.get("ptype"), "⚙️")

    def _line(self, idx: int, it: dict) -> str:
        dslot = it.get("deck_slot")
        eq = f" ✅`[S{dslot}]`" if dslot else (" ✅" if it.get("equipped") else "")
        cnt_badge = f" `{it['count']}x`" if it.get("count", 1) > 1 else ""
        star = (f" ⭐ {it['favorite_count']}/{it['count']}" if it.get("favorite_count") and it.get("count", 1) > 1
                else (" ⭐" if it.get("favorite_count") else ""))
        head = f"**{idx}.** {self._icon(it)} **{it['name']}**{cnt_badge}{eq}{star}"
        if it["kind"] == "bey":
            em  = RARITY_EMOJIS.get(it["rarity"], "")
            sub = f"{em} Base {self._stat_sub(it)}"
        elif it["kind"] == "copy":
            lo, hi = it.get("band") or (0, 1)
            sub = (f"{it['grade']} · **{it['total']}** total "
                   f"({lo}-{hi}) · `#{it['id']}`"
                   + ("  ✨" if it.get("awakening") else ""))
        elif it["kind"] in ("blader", "avatar", "bit_beast"):
            sub = f"{RARITY_EMOJIS.get(it['rarity'], '')} {it['rarity']} · {it.get('spare_copies', 0)} spare copies"
        else:
            sub = (" ".join(f"`{s[:3].upper()} {v:+}`" for s,v in it["stats"].items()) if it.get("stats") else f"`+{it['bonus']} {str(it.get('stat'))[:3].upper()}`")
            for _stat, _amt in (it.get("penalties") or {}).items():
                sub += f" `-{_amt} {str(_stat)[:3].upper()}`"
            if it.get("count", 1) > 1:
                avail = it["count"] - it["equipped_count"]
                sub += f" · {it['count']} owned ({it['equipped_count']} equipped, {avail} avail)"
        return f"{head}\n{sub}"

    def _stat_sub(self, it: dict) -> str:
        return _stat_line(it.get("stats", {}), it.get("hp"))

    def build_embed(self) -> discord.Embed:
        if self.bulk_sale is not None:
            return self.bulk_sale.build_embed()
        if self.detail:
            return self._detail_embed()
        if self._opened_group():
            return self._copy_group_embed()
        self._clamp_page()
        items = self._page_items()
        per   = self._per_page()
        cat_label = dict(CATEGORIES).get(self.category, "👤 Bladers" if self.category == "avatar" else ("🎒 All" if self.category == "all" else self.category.title()))
        shown, total = self._count_items(self._items()), self._count_items(self._all_items())

        if not items and self.rarity:
            # Reachable only if the tab emptied under the view (an equip that
            # sold the last one). Say which filter is hiding everything.
            body = f"*No {self.rarity} items here — tap **All rarities**.*"
        else:
            body = "\n".join(self._line(self.page * per + i + 1, it)
                             for i, it in enumerate(items)) or "*Nothing here yet!*"

        e = discord.Embed(
            title=f"{cat_label} — {self.target.display_name} "
                  f"(Page {self.page + 1}/{self._pages()})",
            description=body,
            color=discord.Color.blurple(),
        )
        if self.can_edit and self.category == "copy" and any(self._empire_materials):
            passes, clones = self._empire_materials
            e.add_field(name="👑 Fallen Empire materials",
                        value=f"Azeroth Battle Pass ×{passes:,}\nAzeroth Clone ×{clones:,} (CS sacrifice only)",
                        inline=False)
        # The footer is the only place a filtered count can live without
        # pushing the title past Discord's 256 characters on a long nickname.
        foot = (f"{shown:,} of {total:,} shown · {self.rarity}"
                if self.rarity else f"{total:,} item(s)")
        if self.category in ("bey", "favorite"):
            foot += f" · {len(self._items()):,} distinct Beys"
        if self.category in ("bey", "all") and self._slots:
            foot += f" · 🎒 {self._slots[0]:,}/{self._slots[1]:,} slots"
        e.set_footer(text=foot)
        return e

    def _detail_embed(self) -> discord.Embed:
        it = self.detail
        e  = discord.Embed(title=f"{self._icon(it)} {it['name']}", color=discord.Color.blurple())
        if it["kind"] == "bey":
            e.color = rarity_colour(it["rarity"])
            dslot = it.get("deck_slot")
            eq_line = (
                "\n✅ **Equipped — Deck Slot 1 (Primary)**" if dslot == 1
                else f"\n🛡️ **Equipped — Deck Slot {dslot}**" if dslot
                else ("\n✅ **Equipped**" if it["equipped"] else "")
            )
            e.description = (
                f"{RARITY_EMOJIS.get(it['rarity'], '')} {it['rarity']} • "
                f"{it['type'].title()}\n{self._stat_sub(it)}\n"
                f"❤️ **{it.get('hp', '?')} HP** — `{it.get('max_hp', '?')}` battle pool"
                + eq_line
            )
            if it.get("favorite"):
                e.description += "\n⭐ **Favorite — protected from automatic selling**"
            if it.get("copy_number"):
                e.description += f"\n📦 Copy {it['copy_number']}/{it.get('group_count', 1)} · Inventory slot #{it['inventory_slot']}"
                parts = it.get("part_names", {})
                if parts:
                    e.description += f"\n💿 {parts.get('disk', '—')} · 🔩 {parts.get('driver', '—')}"
            if it.get("image"):
                e.set_thumbnail(url=it["image"])
        elif it["kind"] == "copy":
            e.color = it.get("colour", discord.Color.blurple())
            lo, hi = it.get("band") or (0, 1)
            st = it["stats"]
            kit = []
            if it["ultimates"]: kit.append("💀 " + ", ".join(it["ultimates"]))
            if it["specials"]:  kit.append("⚡ " + ", ".join(it["specials"]))
            if it["abilities"]: kit.append("◆ " + ", ".join(it["abilities"]))
            if it.get("awakening"):
                kit.append(f"✨ Awakening ({it['awaken_chance'] * 100:.0f}%)")
            dslot = it.get("deck_slot")
            eq_line = (
                "\n\n✅ **Equipped — Deck Slot 1 (Primary)**" if dslot == 1
                else f"\n\n🛡️ **Equipped — Deck Slot {dslot}**" if dslot
                else ("\n\n✅ **Equipped**" if it.get("equipped") else "")
            )
            e.description = (
                f"{it['emoji']} **{it['grade']}** boss copy · `#{it['id']}`\n"
                f"❤️ {it['hp']} · ⚔️ {st['attack']} · 🛡️ {st['defense']} · "
                f"🔋 {st['stamina']}\n"
                f"**{it['total']}** total  *(band {lo}-{hi})*\n\n"
                + "\n".join(kit)
                + eq_line
            )
            e.set_footer(text=f"{it['loadout']}  •  ;copy {it['id']} for the card")
            if self.copy_sale_quote:
                e.description += f"\n\n⚠️ Sell this exact boss copy for **{self.copy_sale_quote[1]:,} coins**? This cannot be undone."
        elif it["kind"] in ("blader", "avatar", "bit_beast"):
            bn = it.get("bonuses", {}) or {}
            perks = " ".join(
                f"`{k.split('_')[0][:3].upper()}+{v}`"
                for k, v in bn.items() if v
            ) or "`no bonuses`"
            e.description = (f"{RARITY_EMOJIS.get(it['rarity'], '')} {it['rarity']}\n{perks}"
                             + ("\n✅ **Equipped**" if it["equipped"] else ""))
            if it.get("image"):
                e.set_thumbnail(url=it["image"])
        else:
            avail = it.get("count", 1) - it.get("equipped_count", 0)
            stock_line = f"\n📦 **Quantity**: `{it.get('count', 1)}x` total ({it.get('equipped_count', 0)} equipped, {avail} available)" if it.get("count", 1) > 1 else ""
            e.description = (
                f"{str(it.get('ptype', '?')).title()}\n"
                + (" ".join(f"`{s[:3].upper()} {v:+}`" for s,v in it["stats"].items()) if it.get("stats") else f"`+{it['bonus']} {str(it.get('stat')).upper()}`")
                + "".join(f" `-{a} {str(s).upper()}`"
                          for s, a in (it.get("penalties") or {}).items())
                + stock_line
                + ("\n✅ **Equipped on Active Bey**" if it.get("equipped") else "")
            )
        return e

    # ── Component construction (≤4 rows, ≤5 buttons/row) ─────────────────────

    def _rebuild(self) -> None:
        self.clear_items()
        if self.bulk_sale is not None:
            self.bulk_sale.build_components()
        elif self.detail:
            self._build_detail_components()
        elif self._opened_group():
            self._build_copy_group_components()
        else:
            self.copy_group = None
            self._build_list_components()

    def _build_category_select(self) -> None:
        options = [
            discord.SelectOption(
                label=f"{label} ({self._count_items(self._cache.get(key, [])):,})",
                value=key, default=key == self.category)
            for key, label in CATEGORIES if key != "favorite" or self.can_edit
        ]
        category = discord.ui.Select(placeholder="Select a category…", options=options, row=0)
        category.callback = self._category_cb
        self.add_item(category)

    def _build_page_buttons(self, *, copies: bool = False) -> None:
        page = self.copy_page if copies else self.page
        pages = self._copy_pages() if copies else self._pages()

        for label, step, disabled in (
            ("◀ Previous", -1, page <= 0),
            (f"Page {page + 1}/{pages}", 0, pages <= 1),
            ("Next ▶", 1, page >= pages - 1),
        ):
            button = discord.ui.Button(
                label=label, row=1, disabled=disabled,
                style=discord.ButtonStyle.secondary)

            async def turn(interaction, step=step):
                if self.detail or self.bulk_sale is not None or self.copy_sale_quote is not None:
                    return await self._error(interaction, "Return to inventory first.")
                if step == 0:
                    return await interaction.response.send_modal(
                        InventoryPageModal(self, copies=copies))
                if copies:
                    self.copy_page = max(0, min(self._copy_pages() - 1, self.copy_page + step))
                else:
                    self.page = max(0, min(self._pages() - 1, self.page + step))
                await self._refresh(interaction)

            button.callback = turn
            self.add_item(button)
        if self.can_edit and self.category in ("bey", "favorite"):
            fav = discord.ui.Button(label="All Beys" if self.category == "favorite" else "⭐ Favorites",
                                    row=1, style=discord.ButtonStyle.secondary)
            async def open_favorites(interaction):
                if self.detail or self.bulk_sale is not None or self.copy_sale_quote is not None:
                    return await self._error(interaction, "Return to inventory first.")
                self.category = "bey" if self.category == "favorite" else "favorite"
                self.page, self.detail, self.rarity = 0, None, None
                self.copy_group, self.copy_page = None, 0
                await self._refresh(interaction)
            fav.callback = open_favorites
            self.add_item(fav)
        if self.can_edit and self.category == "bey":
            sell = discord.ui.Button(label="💰 Bulk Sell", row=1, style=discord.ButtonStyle.secondary)
            sell.callback = self._bulk_sale_cb
            self.add_item(sell)

    def _build_list_components(self) -> None:
        self._clamp_page()
        self._build_category_select()
        self._build_page_buttons()

        # Row 2 — equipment select (current page only)
        per   = self._per_page()
        items = self._page_items()
        if items:
            opts = [
                discord.SelectOption(
                    # `trunc` strips before it cuts, so a name that is only
                    # whitespace cannot produce a zero-length label — the same
                    # 400 as the empty value, one field over.
                    label=f"{self.page * per + i + 1}. "
                          + (f"[S{it['deck_slot']}] " if it.get("deck_slot") else "")
                          + f"{_trunc(str(it['name']), 65) or '?'}"
                          + (f" {it['count']}x" if it.get("count", 1) > 1 else "")
                          + (f" ⭐ {it['favorite_count']}" if it.get("favorite_count") else ""),
                    description=(f"{it['count']:,} copies — choose one" if it["kind"] == "bey" and it.get("count", 1) > 1
                                 else (f"Inventory slot #{it['inventory_slot']}" if it.get("inventory_slot") else None)),
                    value=str(i),
                    emoji="✅" if (it.get("equipped") or it.get("deck_slot")) else None)
                for i, it in enumerate(items[:MAX_SELECT_OPTIONS])
            ]
            sel = discord.ui.Select(placeholder={
                "bey": "Select a Beyblade…", "blader": "Select a Blader…",
                "bit_beast": "Select a Bit Beast…", "part": "Select a Part…",
                "copy": "Select a Copy…", "favorite": "Select a favorite Bey…",
            }.get(self.category, "Select equipment…"), options=opts, row=2)
            async def select_item(interaction):
                if self.bulk_sale is not None or self.detail or self._opened_group() or self._page_items() != items:
                    return await self._error(interaction, "The inventory page changed. Select the equipment again.")
                await self._select_cb(interaction)

            sel.callback = select_item
            self.add_item(sel)

        # Row 3 — rarity filter, only where the items have a rarity and only
        # when there is more than one to choose between.
        rarities = self._rarities() if self.category in RARITY_TABS else []
        if len(rarities) > 1:
            total = self._count_items(self._all_items())
            opts = [discord.SelectOption(
                label=f"All rarities ({total:,})", value=ALL_RARITIES,
                emoji="🎒", default=self.rarity is None)]
            for r, n in rarities[:MAX_SELECT_OPTIONS - 1]:
                opts.append(discord.SelectOption(
                    # `or None` because an empty-string emoji is a 400 too, the
                    # same way an empty value is. profile.RaritySelect guards
                    # it the same way.
                    label=f"{r} ({n:,})", value=r,
                    emoji=RARITY_EMOJIS.get(r) or None,
                    default=self.rarity == r))
            sel = discord.ui.Select(placeholder="Filter by rarity…",
                                    options=opts, row=3)
            sel.callback = self._rarity_cb
            self.add_item(sel)

    def _build_copy_group_components(self) -> None:
        ids = self._copy_page_ids()  # also clamps the copy page
        self._build_category_select()
        self._build_page_buttons(copies=True)
        options = []
        for iid in ids:
            rec = self._bey_copies[iid]
            parts = self._copy_part_names(iid)
            label = f"Copy {rec['copy_number']} · Slot #{rec['inventory_slot']}"
            if rec.get("favorite"):
                label += " ⭐"
            if rec["deck_slot"]:
                label += f" [S{rec['deck_slot']}]"
            options.append(discord.SelectOption(
                label=label, value=iid,
                description=_trunc(f"{parts.get('disk', '—')} / {parts.get('driver', '—')}", 100),
                emoji="✅" if rec["equipped"] or rec["deck_slot"] else None))
        options.append(discord.SelectOption(label="Back to Beyblades", value="__back__", emoji="↩️"))
        select = discord.ui.Select(placeholder="Select an individual copy…", options=options, row=2)
        select.callback = self._select_copy_cb
        self.add_item(select)

    def _build_detail_components(self) -> None:
        it = self.detail
        if self.copy_sale_quote is not None and it["kind"] == "copy":
            quote = self.copy_sale_quote
            confirm = discord.ui.Button(label=f"Confirm Sell · {quote[1]:,}", row=0,
                                        style=discord.ButtonStyle.danger)
            cancel = discord.ui.Button(label="Cancel", row=0)
            async def confirm_sale(interaction):
                await self._confirm_copy_sale(interaction, quote)
            async def cancel_sale(interaction):
                if self.copy_sale_quote is not quote or self._copy_sale_busy:
                    return await self._error(interaction, "That confirmation is no longer current.")
                self.copy_sale_quote = None
                await self._refresh(interaction)
            confirm.callback = confirm_sale
            cancel.callback = cancel_sale
            self.add_item(confirm)
            self.add_item(cancel)
            return
        if self.parts_mode:
            # Part-swap select for owned parts
            owned = self._cache.get("part", [])
            page = min(getattr(self, "parts_page", 0), max(0, (len(owned)-1)//25))
            self.parts_page = page
            if owned:
                opts = [
                    discord.SelectOption(
                        label=p["name"][:80],
                        description=(p.get("instance_id") or f"+{p['bonus']} {str(p.get('stat'))[:6]}")[:100],
                        value=str(i),
                        emoji="✅" if p["equipped"] else None)
                    for i, p in enumerate(owned[page*25:(page+1)*25], start=page*25)
                ]
                sel = discord.ui.Select(placeholder="Tap a part to equip/unequip…",
                                        options=opts, row=0)
                sel.callback = self._part_toggle_cb
                if len(owned) > 25:
                    for label, step in (("Previous parts", -1), ("Next parts", 1)):
                        button = discord.ui.Button(label=label, row=1, disabled=(page == 0 if step < 0 else (page+1)*25 >= len(owned)))
                        async def turn(interaction, step=step):
                            self.parts_page += step
                            await self._refresh(interaction)
                        button.callback = turn
                        self.add_item(button)
                self.add_item(sel)
            back = discord.ui.Button(label="🔙 Back", style=discord.ButtonStyle.secondary, row=1)
            back.callback = self._back_from_parts_cb
            self.add_item(back)
            return

        actions = {}

        def add(key, label, callback, emoji=None):
            actions[key] = (discord.SelectOption(label=label, value=key, emoji=emoji), callback)

        if self.can_edit:
            if not it.get("equipped"):
                add("equip", "Equip", self._equip_cb, "⚙️")
            if it["kind"] == "bey":
                add("parts", "Change Parts", self._parts_mode_cb, "🔄")
                add("favorite", "Remove Favorite" if it.get("favorite") else "Add Favorite",
                    self._favorite_cb, "⭐")
            elif it["kind"] == "copy":
                from cogs.battle.boss import boss_copy as _bc
                worth = _bc.sell_value(it["copy"], it.get("src"))
                add("sell", f"Sell · {worth:,}", self._sell_copy_cb, "💰")
        if it["kind"] == "bey":
            add("info", "Info Card", self._info_card_cb, "📇")
        if self.can_edit and it["kind"] in ("bey", "copy"):
            dslot = it.get("deck_slot")
            for slot_idx in (1, 2):
                slot_num = slot_idx + 1
                if dslot != slot_num:
                    add(f"slot{slot_num}", f"Equip Slot {slot_num}",
                        self._make_deck_slot_cb(slot_idx), "🛡️")
            if dslot in (2, 3):
                add("clear", f"Clear Slot {dslot}", self._make_clear_deck_slot_cb(dslot - 1), "🗑️")
        add("back", "Back to Inventory", self._back_cb, "↩️")
        select = discord.ui.Select(placeholder="Choose an equipment action…",
                                   options=[opt for opt, _ in actions.values()], row=0)

        async def act(interaction):
            key = (interaction.data.get("values") or [""])[0]
            if self.detail is not it or self.parts_mode or self.bulk_sale is not None or self.copy_sale_quote is not None or key not in actions:
                return await interaction.response.send_message(
                    "That equipment panel changed. Select the item again.", ephemeral=True)
            await actions[key][1](interaction)

        select.callback = act
        self.add_item(select)

    # ── Interaction plumbing ──────────────────────────────────────────────────

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message(
                "This inventory panel belongs to someone else — use `;inv` yourself!",
                ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction: discord.Interaction) -> None:
        self._clamp_page()
        self._rebuild()
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
        else:
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @staticmethod
    async def _defer_update(interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

    @staticmethod
    async def _error(interaction: discord.Interaction, message: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def _category_cb(self, interaction: discord.Interaction):
        if self.bulk_sale is not None or self.copy_sale_quote is not None:
            return await self._error(interaction, "Return to inventory first.")
        key = (interaction.data.get("values") or [""])[0]
        if key not in dict(CATEGORIES) or (key == "favorite" and not self.can_edit):
            return await interaction.response.send_message("Choose a valid category.", ephemeral=True)
        self.category = key
        self.page, self.detail = 0, None
        self.copy_group, self.copy_page = None, 0
        self.parts_mode = False
        self.rarity = None
        await self._refresh(interaction)

    async def _rarity_cb(self, interaction: discord.Interaction):
        val = (interaction.data.get("values") or [ALL_RARITIES])[0]
        # `""` stays in the check deliberately: a panel opened before the
        # restart still has the old empty-valued option on screen, and a press
        # on it should clear the filter rather than filter by nothing.
        if val in ("", ALL_RARITIES):
            val = None
        # Changing the filter always returns to page 1 — staying on page 40 of
        # a two-page result is the dead panel `_clamp_page` exists to prevent,
        # and landing mid-list is disorienting even when it is legal.
        self.rarity, self.page = (val or None), 0
        await self._refresh(interaction)

    async def _select_cb(self, interaction: discord.Interaction):
        try:
            idx = int(interaction.data["values"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            return await self._error(interaction, "Choose an item on this page.")
        items = self._page_items()
        if 0 <= idx < len(items):
            item = items[idx]
            if item["kind"] == "bey":
                if item["count"] > 1:
                    self.copy_group, self.copy_page = item["group_key"], 0
                    self.detail = None
                else:
                    self.detail = self._physical_bey(item["instance_id"])
            else:
                self.detail = item
        await self._refresh(interaction)

    async def _select_copy_cb(self, interaction: discord.Interaction):
        if self.detail or self.bulk_sale is not None or self.copy_sale_quote is not None:
            return await self._error(interaction, "Return to the copy list first.")
        iid = (interaction.data.get("values") or [""])[0]
        if iid == "__back__":
            return await self._back_cb(interaction)
        if iid not in self._copy_page_ids():
            return await interaction.response.send_message("That copy is not on this page.", ephemeral=True)
        self.detail = self._physical_bey(iid)
        await self._refresh(interaction)

    async def _back_cb(self, interaction: discord.Interaction):
        if not self.detail:
            self.copy_group, self.copy_page = None, 0
        self.detail, self.parts_mode = None, False
        self.copy_sale_quote = None
        await self._refresh(interaction)

    async def _bulk_sale_cb(self, interaction: discord.Interaction):
        if (not self.can_edit or interaction.user.id != self.owner.id or self.bulk_sale is not None
                or self.detail or self.copy_sale_quote is not None):
            return await self._error(interaction, "Open your own Bey inventory to bulk sell.")
        from cogs.ui.inventory_bulk_sale import BulkSalePanel
        from utils.bey_bulk_sale import build_quote
        await self._defer_update(interaction)
        try:
            groups = build_quote(await get_user(self.owner.id), self.owner.id)
        except Exception:
            log.exception("Could not open bulk sale")
            return await self._error(interaction, "Couldn't load the bulk-sale inventory; try again.")
        if self.bulk_sale is not None or self.detail or self.copy_sale_quote is not None:
            return await self._error(interaction, "The inventory panel changed. Open Bulk Sell again.")
        self.bulk_sale = BulkSalePanel(self, groups)
        await self._refresh(interaction)

    async def _favorite_cb(self, interaction: discord.Interaction):
        it = self.detail
        if not self.can_edit or not it or it["kind"] != "bey" or not it.get("instance_id"):
            return await self._error(interaction, "Select an owned Bey copy first.")
        from utils.bey_favorites import set_favorite
        from utils.bey_components import EquipmentError
        await self._defer_update(interaction)
        try:
            await mutate_user(self.owner.id,
                              lambda p: set_favorite(p, it["instance_id"], not it.get("favorite")))
        except EquipmentError as exc:
            return await self._error(interaction, str(exc))
        await self._load_cache()
        self.detail = self._find_refreshed(it)
        await self._refresh(interaction)

    async def _parts_mode_cb(self, interaction: discord.Interaction):
        selected = self.detail
        await self._defer_update(interaction)
        if selected and selected.get("instance_id"):
            from utils.bey_components import select_instance, EquipmentError
            iid = selected["instance_id"]
            try:
                await mutate_user(self.owner.id, lambda p: select_instance(p, iid))
            except EquipmentError as exc:
                return await self._error(interaction, str(exc))
            await self._load_cache()
            self.detail = self._find_refreshed(selected)
        self.parts_mode = True
        await self._refresh(interaction)

    async def _back_from_parts_cb(self, interaction: discord.Interaction):
        self.parts_mode = False
        await self._defer_update(interaction)
        await self._load_cache()  # parts may have changed
        # keep detail fresh
        self.detail = self._find_refreshed(self.detail)
        await self._refresh(interaction)

    def _find_refreshed(self, old: dict | None) -> dict | None:
        if not old:
            return None
        if old["kind"] == "bey":
            return self._physical_bey(old.get("instance_id"))
        for it in self._cache.get(old["kind"], []):
            if old["kind"] in ("copy", "blader", "avatar", "bit_beast"):
                if it.get("id") == old.get("id"):
                    return it
            elif old["kind"] == "part":
                if str(it.get("name")).casefold() == str(old.get("name")).casefold():
                    return it
            elif (it.get("instance_id") == old.get("instance_id")
                  if old.get("instance_id") else it["name"] == old["name"]):
                return it
        return None

    async def _info_card_cb(self, interaction: discord.Interaction):
        """Send the full PNG info card as an ephemeral follow-up.

        Ephemeral keeps the panel message intact and stops one person's card
        spam from burying the channel.
        """
        it = self.detail
        if not it or it["kind"] != "bey":
            return await self._refresh(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            from utils.mastery_special import resolve as resolve_mastery_special
            blade = resolve_mastery_special(await get_user(interaction.user.id), it.get("blade") or {})
            buf = await info_card.render_info_card(blade, parts=self._card_parts())
        except Exception:
            buf = None
        if buf is None:
            return await interaction.followup.send(
                "⚠️ Couldn't render the card right now — "
                f"try `;info {it['name']}` instead.", ephemeral=True)
        fname = info_card.card_filename(buf, it["name"])
        await interaction.followup.send(file=discord.File(buf, filename=fname),
                                        ephemeral=True)

    def _card_parts(self) -> dict:
        """Show the selected copy's build, even when another copy is active."""
        by_type = {}
        selected = (self.detail or {}).get("instance_id")
        parts_list = getattr(self, "_raw_parts", None) or self._cache.get("part", [])
        for part in parts_list:
            if part.get("equipped_on") == selected and selected:
                by_type[part.get("ptype")] = part["name"]
            elif not selected and part.get("equipped"):
                by_type[part.get("ptype")] = part["name"]
        return {"disk": by_type.get("disk"), "driver": by_type.get("driver")}

    # ── Equip actions ─────────────────────────────────────────────────────────

    def _make_deck_slot_cb(self, slot_idx: int):
        async def _cb(interaction: discord.Interaction):
            it = self.detail
            if not (it and self.can_edit):
                return await self._refresh(interaction)
            await self._defer_update(interaction)
            from utils.bey_deck import DeckError, set_deck_slot
            try:
                if it["kind"] == "bey":
                    def _apply(prof: dict):
                        if it.get("custom"):
                            return set_deck_slot(prof, slot_idx, custom=True)
                        return set_deck_slot(prof, slot_idx, instance_id=it["instance_id"])
                elif it["kind"] == "copy":
                    def _apply(prof: dict):
                        return set_deck_slot(prof, slot_idx, copy_id=it["id"])
                else:
                    return await self._refresh(interaction)
                await mutate_user(self.owner.id, _apply)
            except DeckError as exc:
                return await self._error(interaction, f"❌ {exc}")
            await self._load_cache()
            self.detail = self._find_refreshed(it)
            await self._refresh(interaction)
        return _cb

    def _make_clear_deck_slot_cb(self, slot_idx: int):
        async def _cb(interaction: discord.Interaction):
            it = self.detail
            if not (it and self.can_edit):
                return await self._refresh(interaction)
            await self._defer_update(interaction)
            from utils.bey_deck import DeckError, clear_deck_slot
            try:
                await mutate_user(self.owner.id, lambda prof: clear_deck_slot(prof, slot_idx))
            except DeckError as exc:
                return await self._error(interaction, f"❌ {exc}")
            await self._load_cache()
            self.detail = self._find_refreshed(it)
            await self._refresh(interaction)
        return _cb

    async def _equip_cb(self, interaction: discord.Interaction):
        it = self.detail
        if not (it and self.can_edit):
            return await self._refresh(interaction)
        await self._defer_update(interaction)
        if it["kind"] == "bey":
            if it.get("custom"):
                from utils.bey_deck import DeckError, set_deck_slot
                try:
                    await mutate_user(self.owner.id, lambda prof: set_deck_slot(prof, 0, custom=True))
                except DeckError as exc:
                    return await self._error(interaction, str(exc))
            else:
                from utils.bey_components import select_instance, EquipmentError
                try:
                    await mutate_user(self.owner.id, lambda prof: select_instance(prof, it["instance_id"]))
                except EquipmentError as exc:
                    return await self._error(interaction, str(exc))
        elif it["kind"] == "copy":
            from cogs.battle.boss import boss_copy as _bc
            await _bc.equip(self.owner.id, it["id"])
        elif it["kind"] in ("blader", "avatar"):
            await set_equipped_avatar(self.owner.id, it.get("id"))
        elif it["kind"] == "bit_beast":
            await set_equipped_bit_beast(self.owner.id, it.get("id"))
        else:
            from utils.bey_components import EquipmentError
            try:
                await self._toggle_part(it.get("instance_id") or it["name"])
            except EquipmentError as exc:
                return await self._error(interaction, str(exc))
        await self._load_cache()
        self.detail = self._find_refreshed(it)
        await self._refresh(interaction)

    async def _sell_copy_cb(self, interaction: discord.Interaction):
        it = self.detail
        if not (it and self.can_edit and it.get("kind") == "copy"):
            return await self._refresh(interaction)
        from cogs.battle.boss import boss_copy as _bc
        self.copy_sale_quote = (it["id"], _bc.sell_value(it["copy"], it.get("src")))
        await self._refresh(interaction)

    async def _confirm_copy_sale(self, interaction: discord.Interaction, quote):
        if (interaction.user.id != self.owner.id or not self.can_edit
                or self.copy_sale_quote is not quote or self._copy_sale_busy
                or self.bulk_sale is not None or not self.detail
                or self.detail.get("id") != quote[0]):
            return await self._error(interaction, "That confirmation is no longer current.")
        self._copy_sale_busy = True
        try:
            await self._defer_update(interaction)
            from cogs.battle.boss import boss_copy as _bc
            try:
                gone = await _bc.sell_copy(self.owner.id, quote[0], quote[1])
            except ValueError as exc:
                self.copy_sale_quote = None
                await self._refresh(interaction)
                return await self._error(interaction, str(exc))
            except Exception:
                log.exception("Could not settle boss copy sale")
                self.copy_sale_quote = None
                return await self._error(interaction, "Couldn't verify that sale. Reopen inventory to check before retrying.")
            self.copy_sale_quote = None
            self.detail = None
            if gone is None:
                await self._load_cache()
                await self._refresh(interaction)
                return await self._error(interaction, "That copy is already gone.")
            # Credit and removal are already committed together. Send the
            # receipt even if refreshing the main inventory message fails.
            try:
                await self._load_cache()
                await self._refresh(interaction)
            finally:
                await interaction.followup.send(
                    f"🧬 Sold **{gone['name']}** ({gone['grade']} · `#{gone['id']}`) "
                    f"for 🪙 **{quote[1]:,}**.", ephemeral=True)
        finally:
            self._copy_sale_busy = False

    async def _toggle_part(self, part_name: str, *, expected_instance: str | None = None) -> None:
        """Equip a part (replacing any same-type part) or unequip if already on."""
        prof     = await get_user(self.owner.id)
        from utils.character_registry import REGISTRY
        from utils.bey_components import definition_for, EquipmentError
        if (definition_for(prof, part_name) or REGISTRY.part(part_name)) and REGISTRY.find_bey(prof.get("active_beyblade", "")):
            from utils.bey_components import equip
            def toggle(current):
                if expected_instance and (current.get("active_bey_instance") != expected_instance
                                          or current.get("active_copy") or current.get("active_custom_bey")):
                    raise EquipmentError("The active Bey changed. Reopen the selected copy before changing parts.")
                return equip(current, part_name)
            await mutate_user(self.owner.id, toggle)
            return
        if expected_instance:
            raise EquipmentError("The active Bey changed. Reopen the selected copy before changing parts.")
        equipped = prof.get("equipped_parts", [])
        cat      = _part_lookup(part_name) or {}
        ptype    = cat.get("type")
        if part_name.lower() in (p.lower() for p in equipped):
            equipped = [p for p in equipped if p.lower() != part_name.lower()]
        else:
            # replace existing part of the same slot type
            equipped = [p for p in equipped
                        if (_part_lookup(p) or {}).get("type") != ptype]
            equipped.append(part_name)
        prof["equipped_parts"] = equipped
        await update_user(self.owner.id, prof)

    async def _part_toggle_cb(self, interaction: discord.Interaction):
        idx   = int(interaction.data["values"][0])
        owned = self._cache.get("part", [])
        if 0 <= idx < len(owned):
            expected = self.detail.get("instance_id") if self.parts_mode and self.detail and not self.detail.get("custom") else None
            await self._defer_update(interaction)
            from utils.bey_components import EquipmentError
            try:
                await self._toggle_part(owned[idx].get("instance_id") or owned[idx]["name"], expected_instance=expected)
            except EquipmentError as exc:
                return await self._error(interaction, str(exc))
            await self._load_cache()
            self.detail = self._find_refreshed(self.detail)
        await self._refresh(interaction)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True
        try:
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass


class InventoryPageModal(discord.ui.Modal):
    """A button opens a numeric page selector: every page is reachable."""

    def __init__(self, view: InventoryView, *, copies: bool):
        super().__init__(title="Select inventory page")
        self.view = view
        self.copies = copies
        self.context = (view.category, view.rarity, view.copy_group)
        pages = view._copy_pages() if copies else view._pages()
        self.page_input = discord.ui.TextInput(
            label=f"Page number (1–{pages})",
            default=str((view.copy_page if copies else view.page) + 1),
            min_length=1, max_length=len(str(pages)))
        self.add_item(self.page_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.view
        if interaction.user.id != view.owner.id or view.is_finished() or view.bulk_sale is not None or view.detail or (
                view.category, view.rarity, view.copy_group) != self.context:
            return await interaction.response.send_message(
                "This inventory page selector is no longer current.", ephemeral=True)
        pages = view._copy_pages() if self.copies else view._pages()
        try:
            target = int(str(self.page_input.value))
        except ValueError:
            target = 0
        if not 1 <= target <= pages:
            return await interaction.response.send_message(
                f"Enter a page number from 1 to {pages}.", ephemeral=True)
        if self.copies:
            view.copy_page = target - 1
        else:
            view.page = target - 1
        await view._refresh(interaction)


class InventoryUICog(commands.Cog, name="Inventory"):
    """Unified, mobile-optimised inventory browser."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.guild_only()
    @commands.command(name="inventory", aliases=["inv", "items", "bag"],
                      brief="Browse your inventory 🎒")
    async def inventory(self, ctx: commands.Context,
                        member: discord.Member | None = None) -> None:
        target = member or ctx.author
        view   = await InventoryView.create(ctx.author, target)
        msg    = await ctx.send(embed=view.build_embed(), view=view)
        view.message = msg


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(InventoryUICog(bot))
