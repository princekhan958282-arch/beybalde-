"""
boss_battle.py  —  👹 Boss battles

    Bosses appear randomly during server activity. Challenge the spawn button.
    ;bosses         → the roster and what you've beaten
    ;bossrewards    → collect original Beys held while inventory was full

Self-contained on purpose. The live PvP engine in cogs/battle/session.py is
wired through StaminaManager, AbilityEngine, StabilityManager and friends, and
injecting a synthetic second player into that would mean maintaining a parallel
code path through all of it. This runs the same *rules* (five moves, the
counter table, gauge and stamina economy) over its own resolver in boss_ai.py,
which is also what lets the AI search the position.

Your real blade's stats are used, so gear and mastery still matter.
"""

import asyncio
import logging
import random
import re
import time
import uuid
from typing import Optional

import discord
from discord.ext import commands

from cogs.casino import casino_wallet
from utils.database import get_beyblade, get_user, update_user, mutate_user, grant_xp
from utils import bey_levels as bcopy_levels
from utils.mobile_ui import MobileListView
from utils.embeds import RARITY_EMOJIS, rarity_colour
from utils.boss_unlocks import nemesis_unlocked, NEMESIS_REQUIREMENT

from . import blade_abilities as bk
from . import boss_abilities as ab
from . import boss_ai as ai
from . import boss_card as bcard
from . import boss_copy as bcopy
from . import boss_originals as originals
from . import boss_info as binfo
from . import boss_tiers as btiers
from . import drakos as dk
from . import argus as ag
from . import lionheart as lh
from . import gemini

# The player's HP pool in a boss fight. Matches PvP (cogs.core.constants
# BASE_HP) and Story Mode, so a blade's durability means the same thing in
# every mode rather than doubling the moment you type ;boss.
BASE_PLAYER_HP = 2000
TURN_SECONDS   = 60
BOSS_AI_DIFFICULTY = "veteran"  # IQ 2, independent of stat/reward tier.


def _boss_ai_difficulty(cfg: dict) -> str:
    return str(cfg.get("ai_difficulty") or BOSS_AI_DIFFICULTY)


def _max_party_for(cfg: dict) -> int:
    return 1 if cfg.get("solo_only") else MAX_PARTY
BOSS_SPAWN_CHANCE = 0.05       # Ordinary boss encounter chance per natural spawn cycle.
NEMESIS_SPAWN_CHANCE = 1 / 10_000_000_000  # Nemesis: 1 in 10 billion per natural spawn cycle.
BOSS_SPAWN_SECONDS = 300       # Five minutes to challenge a random encounter.
log = logging.getLogger("beyblade_bot.boss")

# ── System lock ───────────────────────────────────────────────────────────────
# Reopened. Note the bosses are now 10,000 HP: that is an endgame wall, not a
# mid-game fight — a base-stats player deals roughly 50 damage a turn and will
# not finish one. Flip back to True to close the system again; nothing else
# needs changing either way.
BOSS_SYSTEM_LOCKED = False
LOCK_TITLE   = "🔒 Boss Battles are closed"
LOCK_MESSAGE = ("Boss Battles are being reworked and will **open in the next "
                "update**.\n\nYour boss copies are safe — `;copies` still "
                "works, and you can still equip and sell them.")

# Commands left OPEN while the system is locked.
#
# Copies are items players already OWN. Locking those too would strand them:
# anyone with a copy currently equipped could not see it, swap off it, or sell
# it until the system reopened. The lock is meant to close new fights, not to
# freeze inventory. Add these names to the locked set if that changes.
LOCK_EXEMPT = {"copies", "copy", "equipcopy", "sellcopy"}

# Owner bypass, so the rework can be tested on the live bot while it's shut.
MASTER_ID = 956773141265391676
ADMIN_IDS = {956773141265391676, 100654502861}


class BossSystemLocked(commands.CheckFailure):
    """Raised by the cog check while BOSS_SYSTEM_LOCKED is set."""

# Battle stamina the boss opens with.
#
# Note this is deliberately ABOVE ai.STAMINA_MAX (15): regeneration is clamped
# to that ceiling, so the extra is a one-off opening RESERVE, not a permanently
# higher cap. The boss can act freely early — no forced Stamina turns while it
# is still setting up — and then settles into the same economy as the player
# once the reserve is spent. Raising ai.STAMINA_MAX instead would let the boss
# top back up to 35 forever, which is a much larger buff than it looks.
BOSS_START_SP = 35.0

COOLDOWN_MIN   = 10          # per boss, per player

# One attempt per boss per DAILY_LIMIT_H, per player.
#
# Persisted in the profile rather than the in-memory `_cooldowns` dict: that
# dict is wiped by every restart, and this bot is redeployed from a phone, so
# an in-memory daily limit would reset several times a day.
#
# Charged when the fight STARTS, not when it is won. Charging on a win would
# let a player retry a loss forever, which is not a daily limit at all.
DAILY_LIMIT_H  = 2           # hours between attempts at the same boss

# Bosses that charge coins to enter are not ALSO time-gated.
#
# Argus asks 100,000 at Standard and 1,000,000 at Nightmare, every attempt, and
# pays back nothing in coins. The wallet is the limiter, and a much harder one
# than the clock: a player who can afford to queue it repeatedly has already
# paid for the privilege, and one who cannot is stopped whether or not two
# hours have passed. Stacking a timer on top only punishes the people who paid.
UNTIMED_BOSSES = frozenset({"argus"})

# NEMESIS unlocks after a PvP win against the official Void Longinus.
# Owning that Bey or clearing Drakos does not satisfy this requirement.


def _daily_key(key: str) -> str:
    return f"boss_daily_{key}"


def daily_remaining(profile: dict, key: str, now: Optional[float] = None
                    ) -> float:
    """Seconds until this boss can be fought again. 0 when it's available."""
    if key in UNTIMED_BOSSES:
        return 0.0
    now = now if now is not None else time.time()
    last = float((profile.get("boss_daily") or {}).get(key, 0) or 0)
    return max(0.0, DAILY_LIMIT_H * 3600 - (now - last))


async def charge_daily(user_id: int, key: str, now: Optional[float] = None) -> None:
    """Consume today's attempt at this boss."""
    if key in UNTIMED_BOSSES:
        # Checked here as well as in daily_remaining. Skipping the write means
        # an untimed boss never leaves a stale timestamp behind, so putting it
        # back on the clock later is a one-line change with no data to clean up.
        return
    now = now if now is not None else time.time()
    def record(profile):
        daily = dict(profile.get("boss_daily") or {})
        daily[key] = now
        profile["boss_daily"] = daily
    await mutate_user(user_id, record)


def _fmt_wait(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m = rem // 60
    return f"{h}h {m}m" if h else f"{m}m"

# ── Co-op ─────────────────────────────────────────────────────────────────
# Render the fight as a PNG card. Costs ~0.75s and ~150 KB a turn; set to
# False to fall back to the plain embed, which is instant and free.
USE_CARD           = True

LOBBY_SECONDS      = 45      # window for friends to join
MAX_PARTY          = 4

# Boss HP by party size, as a multiple of the boss's own `hp` (its SOLO value).
#
# Party damage scales roughly linearly with headcount, since the boss acts once
# per ROUND no matter how many people it's facing — so HP has to climb with the
# party or two players trivialise a boss that's impossible solo.
#
# This is an explicit table rather than the old "+100% per extra player, then
# clamp to hp_cap" pair. Two knobs that fight each other is how a solo 10,000 HP
# boss ended up silently clamped to a 4,200 cap set when bosses had 1,250 HP;
# a table can't develop that inconsistency, and you can read the whole curve at
# a glance instead of deriving it.
#
# At the current 3,000 solo base these land on exactly:
#     1p 3,000    2p 5,000    3p 6,000    4p 10,000
# The ratios are exact thirds, so those numbers come out whole.
PARTY_HP_MULT = (1.0, 5 / 3, 2.0, 10 / 3)


def scaled_boss_hp(cfg: dict, extra: int) -> int:
    """Boss HP for a party. `extra` is the count BEYOND the host (0 = solo).

    Both the fight and the lobby preview call this, so the number a party is
    shown before it starts is always the number it actually gets.
    """
    idx = max(0, min(len(PARTY_HP_MULT) - 1, int(extra)))
    return int(round(cfg["hp"] * PARTY_HP_MULT[idx]))


BOSS_ATK_PER_JOIN  = 0.05    # +5% boss attack per extra player

# EXP for a boss win, before the difficulty tier scales it.
#
# Bosses granted ZERO EXP of either kind until now: the hardest content in the
# game advanced no progression at all, which also meant a purchased EXP Surge
# did nothing there. Sized against a PvP win (100 trainer / 300-459 bey) and
# the daily cap of two attempts per boss: a boss is worth about four battles,
# and at Nightmare (x2.5) about ten.
# Every boss fights at bey level 100.
#
# Boss statlines were authored as raw numbers while player blades grew with
# levels, so a levelled collection eventually out-scaled every boss on stats
# alone. Running the boss through the same growth curve the players use keeps
# the two on one ladder instead of two.
#
# Applied at the three places a boss statline is read — the fight itself and the
# two preview embeds — through `boss_stats()`, so the number a player is shown
# before the fight is the number they then face.
BOSS_LEVEL = 100


def boss_stats(cfg: dict) -> tuple[float, float, float]:
    """(attack, defense, stamina) for a boss, scaled to BOSS_LEVEL."""
    prof = _module_for(cfg)
    btype = "balance"
    for attr in ("ARGUS", "DRAKOS", "NEMESIS"):
        p = getattr(prof, attr, None)
        if isinstance(p, dict) and p.get("type"):
            btype = str(p["type"]).lower()
            break
    try:
        from utils import bey_levels as _bl
        out = _bl.stats_at({"type": btype,
                            "stats": {"attack": cfg["attack"],
                                      "defense": cfg["defense"],
                                      "stamina": cfg["stamina"]}},
                           BOSS_LEVEL)
        return (float(out["attack"]), float(out["defense"]),
                float(out["stamina"]))
    except Exception:                                    # noqa: BLE001
        # A boss that cannot be levelled still has to be fightable.
        return (float(cfg["attack"]), float(cfg["defense"]),
                float(cfg["stamina"]))


BOSS_TRAINER_XP = 400
BOSS_BEY_XP     = 1_400


# ── Roster ────────────────────────────────────────────────────────────────────
# Roster trimmed to the two blades with full ability kits. The five generic
# bosses (Iron Sentinel, Emberfang, Tidecaller, Voidmaw, APEX-0) had no
# abilities, no specials and no drop profile — they were stat blocks, and next
# to NEMESIS and Drakos they read as filler.
BOSSES = {
    "drakos": {
        "name":       dk.DRAKOS["name"],
        "emoji":      dk.DRAKOS["emoji"],
        "difficulty": dk.DRAKOS["difficulty"],
        "persona":    dk.DRAKOS["persona"],
        # Solo HP. Party sizes come from PARTY_HP_MULT — there is no separate
        # cap any more, because the table is bounded by MAX_PARTY already.
        "hp":         dk.DRAKOS["hp"],
        "attack":     dk.DRAKOS["attack"],
        "defense":    dk.DRAKOS["defense"],
        "stamina":    dk.DRAKOS["stamina"],
        "colour":     dk.DRAKOS["colour"],
        "reward":     dk.DRAKOS["reward"],
        "blurb":      dk.DRAKOS["blurb"],
        "boss_only":  True,
        "module":     "drakos",
    },
    "argus": {
        "name":       ag.ARGUS["name"],
        "emoji":      ag.ARGUS["emoji"],
        "difficulty": ag.ARGUS["difficulty"],
        "persona":    ag.ARGUS["persona"],
        "hp":         ag.ARGUS["hp"],   # solo HP; see PARTY_HP_MULT
        "attack":     ag.ARGUS["attack"],
        "defense":    ag.ARGUS["defense"],
        "stamina":    ag.ARGUS["stamina"],
        "colour":     ag.ARGUS["colour"],
        "reward":     ag.ARGUS["reward"],
        "blurb":      ag.ARGUS["blurb"],
        "boss_only":  True,
        "module":     "argus",
    },
    "lionheart": {
        "name":       lh.LIONHEART["name"],
        "emoji":      lh.LIONHEART["emoji"],
        "difficulty": lh.LIONHEART["difficulty"],
        "persona":    lh.LIONHEART["persona"],
        "hp":         lh.LIONHEART["hp"],   # solo HP; see PARTY_HP_MULT
        "attack":     lh.LIONHEART["attack"],
        "defense":    lh.LIONHEART["defense"],
        "stamina":    lh.LIONHEART["stamina"],
        "colour":     lh.LIONHEART["colour"],
        "reward":     lh.LIONHEART["reward"],
        "blurb":      lh.LIONHEART["blurb"],
        "boss_only":  True,
        "module":     "lionheart",
    },
    "nemesis": {
        "name":       ab.NEMESIS["name"],
        "emoji":      ab.NEMESIS["emoji"],
        "difficulty": ab.NEMESIS["difficulty"],
        "persona":    ab.NEMESIS["persona"],
        "hp":         ab.NEMESIS["hp"],   # solo HP; see PARTY_HP_MULT
        "attack":     ab.NEMESIS["attack"],
        "defense":    ab.NEMESIS["defense"],
        "stamina":    ab.NEMESIS["stamina"],
        "colour":     ab.NEMESIS["colour"],
        "reward":     ab.NEMESIS["reward"],
        "blurb":      ab.NEMESIS["blurb"],
        "god":        True,
        "boss_only":  True,
        "module":     "nemesis",
    },
}

MOVE_META = {
    ai.MOVE_ATTACK:  ("⚔️", "Attack",  discord.ButtonStyle.danger),
    ai.MOVE_DEFENSE: ("🛡️", "Defend",  discord.ButtonStyle.primary),
    ai.MOVE_STAMINA: ("🔋", "Recover", discord.ButtonStyle.success),
    ai.MOVE_CHARGE:  ("🔌", "Charge",  discord.ButtonStyle.secondary),
    ai.MOVE_SPECIAL: ("🌟", "SPECIAL", discord.ButtonStyle.success),
}


def bcopy_embed(c: dict, prof: dict) -> discord.Embed:
    """Fallback card for a copy when the PNG renderer isn't available."""
    d = bcopy.describe(c, prof)
    e = discord.Embed(
        title=f"{d['emoji']}  {c['name']}",
        description=(f"**{c['grade']}** copy of {prof['name']}\n"
                     f"`#{c['id']}` · {d['pct']:.0f}% of the original"),
        color=d["colour"],
    )
    st = c["stats"]
    e.add_field(name="Stats",
                value=(f"⚔️ {st['attack']}\n🛡️ {st['defense']}\n🔋 {st['stamina']}"),
                inline=True)
    e.add_field(name="Power",
                value=(f"{d['total']}/{d['base_total']}\n"
                       f"−{d['deficit']} vs original"),
                inline=True)
    kit = []
    if d["ultimates"]: kit.append("💀 " + ", ".join(d["ultimates"]))
    if d["specials"]:  kit.append("⚡ " + ", ".join(d["specials"]))
    if d["abilities"]: kit.append("◆ " + ", ".join(d["abilities"]))
    e.add_field(name=f"Kit — {c['loadout']}", value="\n".join(kit) or "—", inline=False)
    if c["awakening"]:
        e.add_field(
            name="✨ Awakening",
            value=(f"**{c['awaken_chance'] * 100:.0f}%** chance each round to "
                   f"return to the original's full power for one exchange."),
            inline=False,
        )
    e.set_footer(text="Boss copy · rolled once, never repeats · not in the Beypedia")
    return e


def boss_theme(key: str) -> tuple[str, str, str, str]:
    """(art_src, accent, glow, tint) for a boss, from its info-registry entry.

    Shared by the battle card and the lobby card so a boss looks like itself on
    both, rather than the lobby inventing its own palette.
    """
    prof = binfo.REGISTRY.get(key) or {}
    theme = prof.get("card_theme") or {}
    art = ""
    try:
        from utils import info_card as _ic
        art = _ic._art_src({"name": BOSSES[key]["name"],
                            "image_url": prof.get("image_url") or ""})
    except Exception:                                # noqa: BLE001
        art = ""
    return (art,
            theme.get("accent", "#c77dff"),
            theme.get("glow", "#6a0dad"),
            theme.get("tint", "#140a1e"))


def lobby_card_state(key: str, party: list = None, footer: str = "",
                     tier: str = None) -> dict:
    """State for boss_card.render_lobby() — the pre-fight card.

    Quotes the boss AT THE PARTY'S SIZE, so the HP and attack shown are the
    numbers the fight will actually use rather than the solo figures. That
    matters more now bosses are 10,000 HP and each extra player adds another
    100% of it.
    """
    cfg = BOSSES[key]
    prof = binfo.REGISTRY.get(key) or {}
    party = list(party or [])
    extra = max(0, len(party) - 1)
    art, accent, glow, tint = boss_theme(key)

    # Quote the card at the CHOSEN tier as well as the party size, so the
    # numbers a party reads before pressing Start are the numbers they get.
    tcfg = btiers.get(tier)
    hp = btiers.scale_hp(scaled_boss_hp(cfg, extra), tcfg["key"])
    base_atk, base_def, base_sta = boss_stats(cfg)
    atk = btiers.scale_attack(
        base_atk * (1 + BOSS_ATK_PER_JOIN * extra), tcfg["key"])
    reward = cfg.get("reward", {})

    stats = [
        ("HP",        f"{hp:,}"),
        ("Attack",    f"{atk:.0f}"),
        ("Defense",   f"{base_def:.0f}"),
        ("Stamina",   f"{base_sta:.0f}"),
        ("Boss AI",    ai.iq_label(_boss_ai_difficulty(cfg))),
        ("Entry",     "free" if not btiers.price_of(tcfg["key"], key)
                      else f"{btiers.price_of(tcfg['key'], key):,} coins each"),
        ("Reward",    (f"{btiers.scale_reward(reward.get('coins', 0), tcfg['key']):,} coins"
                        if reward.get("coins") else "No coin payout")
                       + (" · original Bey" if prof else "")),
    ]
    return {
        "boss_name": cfg["name"],
        "tier":      tcfg["label"],
        "rarity":    prof.get("rarity", cfg.get("difficulty", "boss")),
        "blurb":     cfg.get("blurb", ""),
        "art_src":   art,
        "accent":    accent, "glow": glow, "tint": tint,
        "stats":     stats,
        "party":     [m.display_name for m in party],
        "max_party": MAX_PARTY,
        "footer":    footer,
    }


def _module_for(cfg: dict):
    """Which ability module drives this boss, if any."""
    return {"nemesis": ab, "drakos": dk, "argus": ag,
            "lionheart": lh}.get(cfg.get("module"))


def _make_state(cfg: dict):
    mod = _module_for(cfg)
    if mod is ab:
        return ab.BossState()
    if mod is dk:
        return dk.DrakosState()
    if mod is ag:
        return ag.ArgusState()
    if mod is lh:
        st = lh.LionheartState()
        # Lionheart converts Defence into damage, and a state cannot read its
        # own fighter — `attack_bonus()` is called on the state, not on the
        # Fighter. The LEVELLED defence is handed over once, here, because this
        # is the only place the state and the stat line exist together.
        try:
            st.base_defense = boss_stats(cfg)[1]
        except Exception:                                # noqa: BLE001
            st.base_defense = float(cfg.get("defense", 0) or 0)
        return st
    return None


def _bar(cur: float, mx: float, width: int = 10) -> str:
    filled = max(0, min(width, round(cur / max(1e-6, mx) * width)))
    return "█" * filled + "░" * (width - filled)


async def _player_fighter(user_id: int) -> tuple[ai.Fighter, dict]:
    """Build a fighter from the player's equipped blade — copy or database."""
    profile = await get_user(user_id)
    # equipped_blade() resolves an equipped boss copy to its rolled stats and
    # falls back to the database blade. Reading active_beyblade directly here
    # would look the copy's display name up in beyblades.json, miss, and drop
    # the player to the 90/90/90 default.
    blade, copy = await bcopy.equipped_blade(user_id)
    # Fold in equipped parts and avatar bonuses. Boss fights previously used
    # the raw blade, so equipping either changed nothing here — a player could
    # kit out completely and see no difference against a boss.
    av = None
    # Bound before the branch: the else path below reads _breakdown, so a player
    # with neither an equipped blade nor a copy raised UnboundLocalError here.
    _breakdown: dict = {}
    _bey_level = 1
    if blade:
        from utils.loadout import effective_blade, bey_level_and_stats
        _bey_level, _ = bey_level_and_stats(profile, blade)
        blade, _breakdown, av = await effective_blade(
            user_id, profile, blade,
            # A copy is a fixed roll; parts on top would make a farmed copy
            # stronger than the boss it came from.
            include_parts=(copy is None))
    from utils.mastery_special import resolve as resolve_mastery_special, true_hits
    if blade and copy is None:
        blade = resolve_mastery_special(profile, blade)
    name  = (blade or {}).get("name") or profile.get("active_beyblade")
    stats = (blade or {}).get("stats") or {}

    atk = float(stats.get("attack", 90) or 90)
    dfn = float(stats.get("defense", 90) or 90)
    sta = float(stats.get("stamina", 90) or 90)

    # Trainer level and blade mastery both feed in, so progression matters.
    # A copy has no mastery row of its own — it rides the trainer level only.
    try:
        from utils.database import get_stat_multiplier
        mult = await get_stat_multiplier(user_id, None if copy else name)
    except Exception:
        mult = 1.0

    hp = BASE_PLAYER_HP * mult
    if copy and stats.get("hp"):
        hp = max(hp, float(stats["hp"]) * mult)
    else:
        # Boss fights use a flat HP pool, so a blade's own hp stat has never
        # affected them. That would leave the level system's hp GROWTH purely
        # decorative, so the gain over base is added to the pool — the blade's
        # base hp still doesn't matter, but levelling it does.
        hp_bd = (_breakdown or {}).get("hp") or {}
        from utils.loadout import hp_adjustment
        hp += hp_adjustment(hp_bd) * mult
    if av is not None:
        from utils.loadout import effective_hp
        hp = await effective_hp(user_id, hp, av)

    # Specials scale with the bey's `special` stat — see boss_ai._raw_damage.
    # _breakdown carries both the printed and the levelled value already.
    _spc = (_breakdown or {}).get("special") or {}
    _spc_base, _spc_total = float(_spc.get("base", 0) or 0), float(_spc.get("total", 0) or 0)
    # Avatar Special bonuses affect damage directly in boss_ai, including
    # blades without a printed Special stat. Keep level/parts scaling separate.
    _spc_total -= float(_spc.get("avatar", 0) or 0)
    special_mult = max(1.0, _spc_total / _spc_base) if _spc_base > 0 and _spc_total > 0 else 1.0

    # Stamina bar derived from the stamina stat, matching PvP, instead of a
    # flat 10 for everyone.
    from cogs.battle import stamina_manager as _SM
    from cogs.battle.type_gimmicks import passive_stat_multiplier
    btype = (blade or {}).get("type")
    _eff_sta = sta * mult * passive_stat_multiplier(btype, "stamina")
    _sp_max = _SM.max_stamina_for(_eff_sta)

    f  = ai.Fighter(name or "Unequipped", hp, hp,
                    atk * mult, dfn * mult, sta * mult,
                    sp=_SM.StaminaManager._initial_stamina(int(_eff_sta), _sp_max),
                    sp_max=_sp_max,
                    dmg_mult=ai.type_damage_mult((blade or {}).get("type")),
                    special_mult=special_mult,
                    bey_type=(blade or {}).get("type", ""),
                    level=_bey_level)
    from cogs.avatar.avatar_engine import avatar_engine
    f.avatar_bonuses = av
    f.special_hits = max(1, int(((blade or {}).get('special_move') or {}).get('hits', 1) or 1))
    if true_hits(blade):
        f.special_damage = blade["special_move"]["total_damage"] * special_mult
        f.ability_blade = blade

    f.special_true_damage = bool(((blade or {}).get('special_move') or {}).get('true_damage'))
    f.special_ignores_defense = bool(((blade or {}).get('special_move') or {}).get('ignores_defense'))
    if av is not None:
        f.stability = f.max_stability = max(0, av.apply_stability_bonus(f.max_stability))
    card=avatar_engine.get_avatar(profile.get("equipped_avatar") or "") or {}
    if card:
        from cogs.avatar.avatar_scaling import scaled_card
        card = scaled_card(profile, card)
    f.avatar_card=card
    from cogs.avatar import avatar_skills as AS
    f.avatar_skill_slot = AS.active_slot(profile, card)
    return f, (blade or {})


class BossFight:
    @classmethod
    async def create(cls, player: discord.Member, key: str, party: list = None,
                     tier: str = None) -> "BossFight":
        """Async factory — `_player_fighter` awaits the DB now (BUG-02), and
        `__init__` can't await, so every party member's fighter/kit/blade is
        resolved here first."""
        _party = list(party or [player])
        fighters: dict[int, ai.Fighter] = {}
        kits: dict[int, bk.BladeKit] = {}
        blades: dict[int, dict] = {}
        for m in _party:
            f, blade = await _player_fighter(m.id)
            fighters[m.id] = f
            kits[m.id] = bk.kit_for(blade)
            blades[m.id] = blade
        return cls(player, key, party=_party, tier=tier,
                   _fighters=fighters, _kits=kits, _blades=blades)

    def __init__(self, player: discord.Member, key: str, party: list = None,
                 tier: str = None, _fighters: Optional[dict] = None,
                 _kits: Optional[dict] = None, _blades: Optional[dict] = None):
        cfg = BOSSES[key]
        self.key    = key
        self.cfg    = cfg
        self.player = player                       # host / current turn holder
        self.party  = list(party or [player])
        # The paid difficulty tier. `btiers.get` resolves anything unknown to
        # the free tier, so a stale lobby button or a half-applied deploy
        # gives somebody a standard fight rather than crashing one.
        self.tier     = btiers.get(tier)["key"]
        self.tier_cfg = btiers.get(tier)

        # Every member gets their own fighter built from their own blade, and
        # their own ability kit. Resolved by `create()` — see its docstring.
        self.fighters: dict[int, ai.Fighter] = dict(_fighters or {})
        self.kits: dict[int, bk.BladeKit] = dict(_kits or {})
        _blades = _blades or {}
        self.blade = _blades.get(player.id, {})
        self.foe = self.fighters[player.id]
        self.kit = self.kits[player.id]
        self.blades = dict(_blades)
        from ..type_gimmicks import GIMMICK_OPS
        for uid, fighter in self.fighters.items():
            kit = self.kits[uid]
            fighter.incoming_reduction = kit.reduction
            fighter.incoming_flat_reduction = kit.flat_reduction
            fighter.outgoing_amp = kit.dmg_amp + kit.boss_damage_amp
            fighter.special_outgoing_amp = kit.boss_special_amp * (1 + kit.boss_damage_amp)
            fighter.outgoing_flat = kit.flat_damage
            fighter.reflected_flat = kit.reflect
            fighter.crit_chance = kit.crit_chance
            fighter.crit_mult = getattr(kit, "crit_mult", 1.50)
            fighter.crit_def_ignore = getattr(kit, "crit_def_ignore", 0.0)
            fighter.passive_pierce = kit.ignore_def
            fighter.ability_blade = self.blades.get(uid, {})
            fighter.gimmick_rules = [
                {**rule, '_name': ability.get('name', fighter.name)}
                for ability in fighter.ability_blade.get('abilities', [])
                for rule in ability.get('rules', [])
                if any(op.get('op') in GIMMICK_OPS for op in rule.get('do', []))]
        self.turn_index = 0
        self.round_offset = 0
        self.round_number = 1
        self.target = player

        # Scale the boss to the party. One extra body would otherwise halve the
        # fight, so HP climbs steeply and damage only nudges up — more players
        # means a longer fight, not a trivially safer one.
        extra   = max(0, len(self.party) - 1)
        # Party scaling first, then the tier on top — the two are independent
        # knobs and a four-player Nightmare should be both.
        hp      = btiers.scale_hp(scaled_boss_hp(cfg, extra), self.tier)
        _batk, _bdef, _bsta = boss_stats(cfg)
        attack  = btiers.scale_attack(
            _batk * (1 + BOSS_ATK_PER_JOIN * extra), self.tier)

        self.boss = ai.Fighter(cfg["name"], hp, hp,
                               attack, _bdef, _bsta,
                               sp=BOSS_START_SP, is_boss=True,
                               # 340% + 50% of attack. Set only here, so story
                               # opponents — which are also is_boss=True — keep
                               # the standard Special and their tuned curve.
                               special_atk_pct=ai.BOSS_SPECIAL_TOTAL,
                               state=_make_state(cfg), level=BOSS_LEVEL)
        self.model   = ai.OpponentModel()
        self.turn    = 0
        self.log: list[str] = []
        self.finished = False
        self.result: Optional[str] = None
        self.reward_id = uuid.uuid4().hex
        self.phase_two = False
        self.line = ""
        self.last_special = None
        self.boss_fighter_stacks = {m.id: 0 for m in self.party}

    def foe_habit(self) -> str:
        h = self.model.history[-6:]
        if not h:
            return "nothing obvious"
        top = max(set(h), key=h.count)
        return f"{top} ({h.count(top)}/{len(h)} recent turns)"

    def state(self) -> dict:
        return {
            "boss_hp_pct": self.boss.hp / self.boss.max_hp * 100,
            "foe_hp_pct":  self.foe.hp / self.foe.max_hp * 100,
            "turn":        self.turn,
            "foe_habit":   self.foe_habit(),
        }

    @property
    def alive_party(self) -> list:
        return [m for m in self.party if self.fighters[m.id].alive()]

    @property
    def active(self):
        alive = self.alive_party
        if not alive:
            return self.party[0]
        return alive[(self.round_offset + self.turn_index) % len(alive)]

    def _advance_turn(self) -> None:
        alive = self.alive_party
        if alive:
            self.turn_index += 1
            if self.turn_index >= len(alive):
                self.turn_index = 0
                self.round_number += 1
                # The last actor of a round takes the boss's reply. Rotate
                # that position so the same teammate isn't focused forever.
                self.round_offset = (self.round_offset + 1) % len(alive)
        self.player = self.active
        self.foe = self.fighters[self.player.id]
        self.kit = self.kits[self.player.id]
        self.blade = self.blades.get(self.player.id, {})

    def step(self, player_move: str) -> dict:
        self.turn += 1
        self.model.observe(player_move)

        # The boss acts ONCE per party round, not once per player.
        #
        # With a strict rotation the party's combined damage stayed identical to
        # a solo run (only one member moves per turn) while boss HP climbed with
        # every member — measured at 97% -> 5% win rate going from 1 to 4
        # players against Emberfang. Grouping up was a straight punishment. Now
        # every member gets a swing and the boss replies once at the end of the
        # round, so the extra HP (PARTY_HP_MULT) is a counterweight, not a wall.
        alive = self.alive_party
        is_round_end = (len(alive) <= 1) or (self.turn_index % len(alive) == len(alive) - 1)

        boss_move, _vals = ai.choose_move(
            self.boss, self.foe, self.model,
            difficulty=_boss_ai_difficulty(self.cfg))
        if not is_round_end:
            boss_move = ai.MOVE_CHARGE if self.boss.can(ai.MOVE_CHARGE) else ai.MOVE_STAMINA

        # NEMESIS fires named Specials/Ultimates rather than the generic one.
        god_special = None
        mod = _module_for(self.cfg)
        if is_round_end and self.boss.state and mod and boss_move == ai.MOVE_SPECIAL:
            god_special = mod.pick_special(
                self.boss.state,
                self.boss.gauge >= ai.SPECIAL_GAUGE_MAX,
                self.foe.hp / self.foe.max_hp,
                self.boss.hp / self.boss.max_hp,
            )

        # Resolve the boss's reply against the fighter who chose this move.
        # Redirecting damage after resolve used the actor's guard, defense and
        # gauge, then removed HP from an unrelated teammate. It also paid the
        # actor's defensive abilities for somebody else's hit. The rotating
        # round order above spreads the reply across teammates fairly.
        self.target = self.player
        before = ai.hp_fractions(self.boss, self.foe)

        # Blade abilities: stat multipliers are applied to the fighter for the
        # exchange, then restored, so the modifiers never compound turn on turn.
        kit  = self.kit
        mult = kit.stats_for(self.foe.hp / self.foe.max_hp)
        # Recompute from living allies each exchange; never mutate base stats.
        # Identical support auras use the strongest bonus rather than stacking.
        for stat in ("attack", "defense"):
            bonus = max((other.team_bonus[stat]
                         for uid, other in self.kits.items()
                         if uid != self.player.id and self.fighters[uid].alive()),
                        default=0.0)
            mult[stat] *= 1.0 + bonus
        stacks = self.boss_fighter_stacks.get(self.player.id, 0)
        if stacks and getattr(kit, "boss_attack_win_pct", 0.0):
            mult["attack"] *= 1.0 + stacks * kit.boss_attack_win_pct
        base_atk, base_def, base_sta = self.foe.attack, self.foe.defense, self.foe.stamina_stat
        self.foe.attack       = base_atk * mult["attack"]
        self.foe.defense      = base_def * mult["defense"]
        self.foe.stamina_stat = base_sta * mult["stamina"]
        try:
            if god_special:
                report = self._fire_special(god_special, player_move, mod)
            else:
                report = ai.resolve(self.boss, self.foe, boss_move, player_move)

        finally:
            self.foe.attack, self.foe.defense, self.foe.stamina_stat = (
                base_atk, base_def, base_sta)

        # Boss Fighter bonuses live only in this boss engine.
        dealt_before = float(report.get("dmg_to_a", 0.0) or 0.0)
        if dealt_before > 0 and getattr(kit, "boss_damage_amp", 0.0) and not report.get('mitigation_applied'):
            bonus = dealt_before * kit.boss_damage_amp
            self.boss.hp = max(0.0, self.boss.hp - bonus)
            report["boss_fighter_bonus"] = bonus
            # The Special gets its additional final multiplier on top of the
            # general Boss Breaker bonus.
            if player_move == ai.MOVE_SPECIAL and getattr(kit, "boss_special_amp", 0.0):
                special_bonus = (dealt_before + bonus) * kit.boss_special_amp
                self.boss.hp = max(0.0, self.boss.hp - special_bonus)
                report["boss_fighter_special_bonus"] = special_bonus

        # An Attack win means the player's Attack actually damaged the boss.
        # The new stack affects subsequent exchanges, never retroactively the
        # hit that earned it.
        if (player_move == ai.MOVE_ATTACK and dealt_before > 0
                and getattr(kit, "boss_attack_win_pct", 0.0)):
            uid = self.player.id
            cap = int(getattr(kit, "boss_attack_win_max", 0) or 0)
            self.boss_fighter_stacks[uid] = min(
                cap, self.boss_fighter_stacks.get(uid, 0) + 1)

        report.update(self._apply_kit(kit, report))
        res = ai.outcome(self.boss, self.foe, before)

        if not self.boss.alive():
            self.finished, self.result = True, "win"
        elif not self.alive_party:
            self.finished, self.result = True, "loss"
        elif res == "draw" and len(self.party) == 1:
            self.finished, self.result = True, "draw"

        pm = MOVE_META[player_move][1]
        bm = (f"{mod.SPECIALS[god_special]['emoji']} {mod.SPECIALS[god_special]['name']}"
              if god_special and mod else MOVE_META[boss_move][1])
        bits = [f"**T{self.turn}** you **{pm}** vs **{bm}**"]
        bits.extend(report.get("gimmicks", []))
        if report.get("kinetic_return_a"):
            bits.append(f"↩️ Kinetic Counter returns {report['kinetic_return_a']:.0f} damage")
        if report.get("kinetic_return_b"):
            bits.append(f"↩️ Kinetic Counter returns {report['kinetic_return_b']:.0f} damage")
        if report["dmg_to_a"] > 0:
            bits.append(f"→ 💥 {report['dmg_to_a']:.0f} to boss")
        if report["dmg_to_b"] > 0:
            who = report.get("redirected_to")
            bits.append(f"→ 💢 {report['dmg_to_b']:.0f} to "
                        + (who.display_name if who else "you"))
        if report["heal_a"] > 0:
            bits.append(f"→ boss +{report['heal_a']:.0f}")
        if report["heal_b"] > 0:
            bits.append(f"→ you +{report['heal_b']:.0f}")
        self.log.append(" ".join(bits))
        self.log = self.log[-3:]

        report["boss_move"]   = boss_move
        report["god_special"]  = god_special
        report["actor"]        = self.player
        if not self.finished:
            self._advance_turn()
        return report

    def _apply_kit(self, kit, report: dict) -> dict:
        """Post-exchange ability effects: amp, pierce, reflect, lifesteal."""
        extra = {}
        dealt = report.get("dmg_to_a", 0.0)
        taken = report.get("dmg_to_b", 0.0)

        if dealt > 0 and kit.dmg_amp and not report.get('mitigation_applied'):
            bonus = dealt * kit.dmg_amp
            self.boss.hp = max(0.0, self.boss.hp - bonus)
            extra["ability_bonus"] = bonus

        # Flat channels, added in v1.11 alongside the DSL parser. Kept separate
        # from the percentage ones on purpose: `bonus_damage` is a printed
        # number of points, and folding it into `dmg_amp` would have been wrong
        # units AND would have scaled it by whatever the swing happened to be.
        #
        # Wired here at the same time as the parser that produces them. A kit
        # field nothing reads is exactly the bug this whole change is fixing —
        # Argus's crit sat unread for two versions.
        flat = getattr(kit, "flat_damage", 0.0)
        if dealt > 0 and flat and not report.get('mitigation_applied'):
            self.boss.hp = max(0.0, self.boss.hp - flat)
            extra["ability_bonus"] = extra.get("ability_bonus", 0.0) + flat

        # Live hits resolve offense/mitigation/reflection before HP commit.
        # The refund branches below are compatibility for detached historical
        # report callers; mitigation_applied prevents them running twice.
        # Lifesteal still requires a survivor and uses the resolved hit report.
        alive = self.foe.hp > 0
        if taken > 0 and kit.reduction and alive and not report.get('mitigation_applied'):
            back = taken * kit.reduction
            self.foe.hp = min(self.foe.max_hp, self.foe.hp + back)
            extra["ability_soak"] = back
        flat_red = getattr(kit, "flat_reduction", 0.0)
        if taken > 0 and flat_red and alive and not report.get('mitigation_applied'):
            # Capped at the damage that actually landed: a flat soak larger
            # than the hit would otherwise HEAL the player for the difference,
            # which is a refund turning into a fountain.
            back = min(float(flat_red), taken)
            self.foe.hp = min(self.foe.max_hp, self.foe.hp + back)
            extra["ability_soak"] = extra.get("ability_soak", 0.0) + back
        if taken > 0 and kit.reflect and not report.get('mitigation_applied') and not report.get('kinetic_return_a'):
            self.boss.hp = max(0.0, self.boss.hp - kit.reflect)
            extra["ability_reflect"] = kit.reflect
        if dealt > 0 and kit.heal_pct and alive:
            heal = dealt * kit.heal_pct
            self.foe.hp = min(self.foe.max_hp, self.foe.hp + heal)
            extra["ability_heal"] = heal
        return extra

    def _fire_special(self, key: str, player_move: str, mod) -> dict:
        """Resolve one of NEMESIS's named Specials. Mirrors ai.resolve()'s
        bookkeeping so the two paths can't drift apart."""
        st   = self.boss.state
        spec = mod.SPECIALS[key]

        dmg, effects = mod.special_damage(
            key, self.boss.eff_attack, st,
            self.foe.eff_defense, self.foe.hp / self.foe.max_hp,
            ai.DMG_SCALE,
        )
        # Every boss module is supposed to return (damage, effects_dict), and
        # Argus returned (damage, list_of_strings) instead — so `effects.get`
        # below raised AttributeError on every Argus Special and froze the
        # fight. Argus is fixed at the source; this normalisation is here so the
        # NEXT boss written against the wrong shape loses its side effects for
        # one turn instead of taking the whole battle down with it. A contract
        # this easy to get wrong deserves one line of tolerance at the reader.
        if not isinstance(effects, dict):
            log.warning("[boss] %s.special_damage returned %s, expected dict",
                        getattr(mod, "__name__", mod), type(effects).__name__)
            effects = {}
        previous = (self.boss.special_damage, self.boss.special_true_damage,
                    self.boss.special_ignores_defense)
        self.boss.special_damage = dmg
        self.boss.special_true_damage = bool(spec.get("true_damage"))
        self.boss.special_ignores_defense = bool(spec.get("ignores_defense"))
        try:
            report = ai.resolve(self.boss, self.foe, ai.MOVE_SPECIAL, player_move)
        finally:
            (self.boss.special_damage, self.boss.special_true_damage,
             self.boss.special_ignores_defense) = previous
        back, dmg = report["dmg_to_a"], report["dmg_to_b"]
        heal = min(max(0, self.boss.max_hp - self.boss.hp),
                   max(0, effects.get("drain", 0.0)))
        self.boss.hp = min(self.boss.max_hp, self.boss.hp + heal)

        if effects.get("strip"):
            self.foe.gauge = 0.0
        if effects.get("freeze"):
            from types import SimpleNamespace
            from cogs.battle.avatar_combat import resist_status
            resisted, resistance_logs = resist_status(
                SimpleNamespace(avatar_bonuses={'b': self.foe.avatar_bonuses}),
                'b', 'freeze')
            report.setdefault('gimmicks', []).extend(resistance_logs)
            if not resisted:
                st.freeze_turns = effects["freeze"]

        self.boss.gauge = 0.0
        if spec["ultimate"]:
            if hasattr(st, "ultimates_used"):
                st.ultimates_used.add(key)
            else:
                st.ultimate_used = True
        if key == "zerohour" and hasattr(st, "protocol_fired"):
            # Once only, for the whole fight.
            st.protocol_fired = True

        self.last_special = spec
        return {**report, "dmg_to_a": back, "dmg_to_b": dmg,
                "heal_a": report["heal_a"] + heal,
                "note_a": spec["name"], "note_b": "",
                "debt_spent": effects.get("debt_spent", 0.0)}

    def card_state(self) -> dict:
        """Everything boss_card.render() needs, and nothing it doesn't."""
        cfg = self.cfg
        prof = binfo.REGISTRY.get(self.key) or {}
        theme = prof.get("card_theme") or {}
        art = ""
        try:
            from utils import info_card as _ic
            art = _ic._art_src({"name": cfg["name"],
                                "image_url": prof.get("image_url") or ""})
        except Exception:
            art = ""
        verdict = ""
        if self.finished:
            verdict = {"win": "🏆 VICTORY", "loss": "💀 DEFEATED",
                       "draw": "🤝 DOUBLE KO", "forfeit": "🏳️ FORFEITED"}.get(self.result, "")
        return {
            "boss_name":  cfg["name"],
            "tier":       self.tier_cfg["label"],
            "rarity":     prof.get("rarity", cfg.get("difficulty", "boss")),
            # The AI rung this fight is ACTUALLY running at, not the one
            # printed in the boss profile — otherwise a Nightmare card claims
            # to be an elite fight.
            "difficulty": _boss_ai_difficulty(cfg),
            "boss_hp":    self.boss.hp, "boss_max": self.boss.max_hp,
            "boss_gauge": self.boss.gauge, "boss_sp": self.boss.sp,
            "boss_ready": self.boss.gauge >= ai.SPECIAL_GAUGE_MAX,
            "gauge_max":  ai.SPECIAL_GAUGE_MAX,
            "art_src":    art,
            "accent":     theme.get("accent", "#c77dff"),
            "glow":       theme.get("glow", "#6a0dad"),
            "tint":       theme.get("tint", "#140a1e"),
            "line":       self.line,
            "turn":       self.turn,
            "round":      self.round_number,
            "alive":      len(self.alive_party), "total": len(self.party),
            "active_name": self.active.display_name if not self.finished else "",
            "verdict":    verdict,
            "log":        [re.sub(r"\*\*|`", "", l) for l in self.log[-3:]],
            "party": [
                {
                    "name": m.display_name,
                    "hp": self.fighters[m.id].hp,
                    "max_hp": self.fighters[m.id].max_hp,
                    "gauge": self.fighters[m.id].gauge,
                    "gauge_max": ai.SPECIAL_GAUGE_MAX,
                    "sp": self.fighters[m.id].sp,
                    "alive": self.fighters[m.id].alive(),
                    "active": (not self.finished and m.id == self.active.id),
                    "ready": self.fighters[m.id].gauge >= ai.SPECIAL_GAUGE_MAX,
                }
                for m in self.party
            ],
        }

    def moment(self) -> str:
        if self.finished:
            return "victory" if self.result == "loss" else "defeat"
        bp = self.boss.hp / self.boss.max_hp
        fp = self.foe.hp / self.foe.max_hp
        if bp < 0.5 and not self.phase_two:
            self.phase_two = True
            return "phase"
        return "winning" if bp > fp else "losing"


class BossView(discord.ui.View):
    def __init__(self, cog, fight: BossFight):
        super().__init__(timeout=TURN_SECONDS * 6)
        self.cog     = cog
        self.fight   = fight
        self.message: Optional[discord.Message] = None
        self.busy    = False
        self._build()

    def _build(self):
        self.clear_items()
        f = self.fight
        for i, move in enumerate(ai.ALL_MOVES):
            emoji, label, style = MOVE_META[move]
            btn = discord.ui.Button(
                label=label, emoji=emoji, style=style,
                row=0 if i < 3 else 1,
                disabled=f.finished or not f.foe.can(move, check_stamina=False),
            )
            btn.callback = self._make_cb(move)
            self.add_item(btn)

        if f.foe.avatar_card.get("active_battle_skills") and not f.foe.avatar_card.get("normal_battle_only"):
            btn=discord.ui.Button(label="Avatar Skill",emoji="✨",style=discord.ButtonStyle.primary,row=1,disabled=f.finished)
            btn.callback=self._avatar_skill
            self.add_item(btn)

        btn = discord.ui.Button(label="Forfeit", emoji="🏳️",
                                style=discord.ButtonStyle.danger, row=1,
                                disabled=f.finished)
        btn.callback = self._forfeit
        self.add_item(btn)

    async def _forfeit(self, interaction: discord.Interaction):
        f = self.fight
        # `f.player` rotates each turn; party[0] remains the lobby host.
        if interaction.user.id != f.party[0].id:
            return await interaction.response.send_message(
                "Only the host can forfeit this Boss fight for the party.", ephemeral=True)
        if f.finished:
            return await interaction.response.send_message(
                "This Boss fight has already ended.", ephemeral=True)
        if self.busy:
            return await interaction.response.send_message(
                "A turn is being processed. Try Forfeit again when it finishes.", ephemeral=True)
        self.busy = True
        f.finished, f.result = True, "forfeit"
        f.log.append(f"🏳️ **{interaction.user.display_name}** forfeited the fight. No rewards awarded.")
        # Release before network calls so a failed edit cannot strand a party.
        for member in f.party:
            self.cog._active.discard(member.id)
        self._build()
        self.stop()
        try:
            await interaction.response.defer()
            await self.push(interaction)
            await self.cog.finish(f, interaction.channel)
        finally:
            self.busy = False

    async def _avatar_skill(self, interaction):
        f=self.fight
        if interaction.user.id != f.active.id or self.busy or f.finished:
            return await interaction.response.send_message("Only the active player can select a skill now.",ephemeral=True)
        from .original_generation_adapter import project
        from ..type_gimmicks import TypeGimmickEngine
        owner=f.active.id
        fighter=f.foe
        if fighter.avatar_card.get("normal_battle_only"):
            return await interaction.response.send_message(
                "This card's sealed skills are available in normal PvP and Story battles.", ephemeral=True)
        round_no=fighter.combat_round+1
        bridge=project(f.boss,fighter,TypeGimmickEngine({'a':f.boss.bey_type,'b':fighter.bey_type}),{'a':None,'b':None})
        og=bridge.og
        picker=discord.ui.View(timeout=60)
        for slot,skill in enumerate(fighter.avatar_card['skills'],1):
            cost = og.get_blader_skills('b')[slot - 1]['cost']
            button=discord.ui.Button(label=f"{skill['name']} · {cost}⚡"[:80],row=slot-1)
            button.disabled=og.reason('b',slot) is not None
            async def choose(i,slot=slot,skill=skill):
                if i.user.id != owner or f.active.id != owner or f.foe is not fighter or fighter.combat_round+1 != round_no or self.busy or f.finished:
                    return await i.response.send_message("This skill panel is no longer current.",ephemeral=True)
                error=og.select('b',slot)
                if error:
                    return await i.response.send_message(error,ephemeral=True)
                await i.response.edit_message(content=f"Selected **{skill['name']}**. Now choose your move.\n{skill['description']}",view=None)
            button.callback=choose
            picker.add_item(button)
        await interaction.response.send_message(content=f"Avatar Energy: **{og.states['b'].energy}/100**",view=picker,ephemeral=True)

    def _make_cb(self, move: str):
        async def cb(interaction: discord.Interaction):
            f = self.fight
            if not any(m.id == interaction.user.id for m in f.party):
                return await interaction.response.send_message(
                    "You're not in this fight. Challenge the next random boss spawn.",
                    ephemeral=True)
            if interaction.user.id != f.active.id:
                return await interaction.response.send_message(
                    f"Not your turn — it's **{f.active.display_name}**'s move.",
                    ephemeral=True)
            if f.finished:
                return await interaction.response.defer()
            if self.busy:
                return await interaction.response.defer()
            if not f.foe.can(move, check_stamina=False):
                return await interaction.response.send_message(
                    "That move isn't available right now.", ephemeral=True)

            self.busy = True
            try:
                f.step(move)
                self._build()
                # Defer first: rendering the card takes ~0.75s and Discord
                # discards an interaction that isn't answered inside 3s.
                await interaction.response.defer()
                await self.push(interaction)
                # Dialogue is fetched AFTER the turn is already shown, so a slow
                # or dead API can never delay the fight itself — and only every
                # few turns, because the free tier allows ~10 requests a minute
                # and a 20-turn fight speaking every turn exhausts it.
                if (f.turn % gemini.SPEAK_EVERY_N_TURNS == 0
                        or f.finished
                        or f.moment() == "phase"):
                    self.cog._spawn(self._speak())
                if f.finished:
                    await self.cog.finish(f, interaction.channel)
                    self.stop()
            except Exception:                            # noqa: BLE001
                # The turn is applied to `f` on the very first line of this
                # block, so by the time anything below can fail the fight has
                # already moved. Letting the exception escape into discord.py's
                # default handler logged it and did nothing else: the message
                # kept showing the previous turn, the buttons kept pointing at
                # a state that no longer existed, and the fight sat there until
                # the view timed out six minutes later. That is the "bot
                # suddenly stops responding mid-boss-battle" report.
                #
                # Catch it, redraw from whatever the fight actually is now, and
                # say so. A broken renderer or a failed reward write costs the
                # player a message, not the battle.
                log.exception("[boss] turn failed for %s", interaction.user.id)
                try:
                    # Redraw through self.message rather than the interaction:
                    # if the failure happened before the defer, the interaction
                    # token has nothing to edit, and self.message is the fight
                    # either way.
                    await self.push(None)
                except Exception:                        # noqa: BLE001
                    pass
                note = ("⚠️ Something went wrong drawing that turn — the fight "
                        "is still live, take your next move.")
                try:
                    # f.step() runs BEFORE the defer, so a failure there leaves
                    # the interaction unanswered and followup would 404.
                    if interaction.response.is_done():
                        await interaction.followup.send(note, ephemeral=True)
                    else:
                        await interaction.response.send_message(
                            note, ephemeral=True)
                except Exception:                        # noqa: BLE001
                    pass
                # A fight that finished but failed to pay out must still release
                # the player, or `;boss` answers "you're already in a fight"
                # forever.
                if f.finished:
                    for m in f.party:
                        self.cog._active.discard(m.id)
                    self.stop()
            finally:
                self.busy = False
        return cb

    async def push(self, interaction=None):
        """Redraw the fight — PNG card when it renders, embed when it doesn't."""
        buf = None
        if USE_CARD:
            # A failed render must never end the fight. This ran unguarded, and
            # `push` is awaited from inside the move callback — so one Chromium
            # failure (out of disk, out of memory, browser died) threw straight
            # out of the callback. The turn had already been applied to the
            # fight by then, so the state moved on and the message never did:
            # the buttons stayed on the previous turn and the bot looked like it
            # had stopped responding mid-battle. The card is decoration; the
            # embed below is the fight.
            try:
                buf = await bcard.render(self.fight.card_state())
            except Exception:                            # noqa: BLE001
                log.debug("[boss] battle card failed", exc_info=True)
                buf = None

        if buf is not None:
            fname = getattr(buf, "name", "boss.png")
            file = discord.File(buf, filename=fname)
            e = discord.Embed(color=self.fight.cfg["colour"])
            e.set_image(url=f"attachment://{fname}")
            try:
                if interaction is not None:
                    await interaction.edit_original_response(
                        embed=e, attachments=[file], view=self)
                elif self.message:
                    await self.message.edit(embed=e, attachments=[file], view=self)
                return
            except Exception:
                pass  # fall through to the embed

        try:
            if interaction is not None:
                await interaction.edit_original_response(
                    embed=self.embed(), attachments=[], view=self)
            elif self.message:
                await self.message.edit(embed=self.embed(), view=self)
        except Exception:
            pass

    async def _speak(self):
        await self.refresh_line(self.fight.moment())

    async def refresh_line(self, moment: str):
        """Fetch a line and swap it into the already-posted embed."""
        f = self.fight
        try:
            line = await gemini.say_with_deadline(
                f.cfg["name"], f.cfg["persona"], moment, f.state())
            if not line or line == f.line:
                return
            f.line = line
            if self.message and not f.finished:
                await self.push()
        except Exception:
            pass

    def embed(self) -> discord.Embed:
        f   = self.fight
        cfg = f.cfg
        e = discord.Embed(
            title=f"{cfg['emoji']}  {cfg['name']}",
            color=cfg["colour"],
        )
        if f.line:
            e.description = f"*“{f.line}”*"
        og_state=f.foe.avatar_combat_state.get("states",{}).get("b")
        if og_state:
            e.description=(e.description or "")+f"\n✨ {f.foe.avatar_card['name']} · Avatar Energy **{og_state.energy}/100**"

        e.add_field(
            name=f"{cfg['emoji']} Boss",
            value=(f"`{_bar(f.boss.hp, f.boss.max_hp)}` {f.boss.hp:.0f}\n"
                   f"🌀 {int(f.boss.gauge)}/{ai.SPECIAL_GAUGE_MAX} · "
                   f"💨 {f.boss.sp:.1f}"),
            inline=True,
        )
        if len(f.party) == 1:
            e.add_field(
                name=f"🌀 {f.foe.name}",
                value=(f"`{_bar(f.foe.hp, f.foe.max_hp)}` {f.foe.hp:.0f}\n"
                       f"🌀 {int(f.foe.gauge)}/{ai.SPECIAL_GAUGE_MAX} · "
                       f"💨 {f.foe.sp:.1f}"),
                inline=True,
            )
        else:
            lines = []
            for m in f.party:
                ftr = f.fighters[m.id]
                mark = ("▶️" if (not f.finished and m.id == f.active.id)
                        else ("💀" if not ftr.alive() else "　"))
                ready = "✨" if ftr.gauge >= ai.SPECIAL_GAUGE_MAX else ""
                lines.append(
                    f"{mark} **{m.display_name}**{ready}\n"
                    f"　`{_bar(ftr.hp, ftr.max_hp, 6)}` {ftr.hp:.0f}\n"
                    f"　🌀 {int(ftr.gauge)}/{ai.SPECIAL_GAUGE_MAX} · 💨 {ftr.sp:.1f}")
            e.add_field(name=f"🌀 Party ({len(f.alive_party)}/{len(f.party)})",
                        value="\n".join(lines), inline=False)
        if f.log:
            e.add_field(name="Last exchanges", value="\n".join(f.log), inline=False)

        if f.finished:
            verdict = {"win": "🏆 You won!", "loss": "💀 Defeated.",
                       "draw": "🤝 Double knockout.",
                       "forfeit": "🏳️ Forfeited. No rewards awarded."}[f.result]
            e.add_field(name="Result", value=verdict, inline=False)
        if not f.finished and len(f.party) > 1:
            e.description = ((e.description + "\n") if e.description else "") + \
                f"### ▶️ {f.active.display_name}'s turn"
        _t = btiers.get(f.tier)
        _rung = BOSS_AI_DIFFICULTY
        e.set_footer(text=f"Turn {f.turn} · {_t['emoji']} {_t['label']} · "
                          f"Opponent: {_rung} · {ai.iq_label(_rung)}"
                          + ("" if gemini.available() else " · dialogue offline"))
        return e

    async def on_timeout(self):
        if self.fight.finished:
            return
        # Release the player. Without this an idle fight left them in _active
        # forever and every later ;boss answered "you're already in a fight".
        self.fight.finished = True
        for m in self.fight.party:
            self.cog._active.discard(m.id)
        for c in self.children:
            c.disabled = True
        if self.message:
            try:
                e = self.embed()
                e.set_footer(text="⏰ Timed out — the boss lost interest.")
                await self.message.edit(embed=e, view=self)
            except Exception:
                pass


class BossLobbyView(discord.ui.View):
    """Friends can join before the fight starts.

    Boss HP climbs with the party through PARTY_HP_MULT and attack by
    BOSS_ATK_PER_JOIN, so bringing friends makes the fight bigger rather than
    free.
    """

    def __init__(self, cog, host: discord.Member, key: str):
        super().__init__(timeout=LOBBY_SECONDS)
        self.cog     = cog
        self.host    = host
        self.key     = key
        self.party   = [host]
        self.started = False
        self._launch_lock = asyncio.Lock()
        self._paid: dict[int, int] = {}
        self._daily_charged: set[int] = set()
        self._fight_posted = False
        self.tier    = btiers.DEFAULT_TIER
        self.message: Optional[discord.Message] = None
        self._add_tier_select()

    # ── Difficulty ────────────────────────────────────────────────────────────

    def _add_tier_select(self) -> None:
        """Host-only difficulty picker, defaulting to the free tier.

        Built here rather than declared, because the default has to be marked
        on the option that is actually current — a Select that shows no
        selection reads as "nothing chosen" when in fact Standard is chosen.
        """
        sel = discord.ui.Select(
            placeholder="⚪ Difficulty: Standard (free)",
            row=1,
            options=[
                discord.SelectOption(
                    label=f"{t['label']}"
                          + ("" if not btiers.price_of(t["key"], self.key)
                             else f" — {btiers.price_of(t['key'], self.key):,} coins"),
                    value=t["key"], emoji=t["emoji"],
                    description=t["blurb"][:100],
                    default=(t["key"] == self.tier),
                )
                for t in (btiers.TIERS[k] for k in btiers.ORDERED)
            ],
        )

        async def cb(interaction: discord.Interaction):
            if interaction.user.id != self.host.id:
                return await interaction.response.send_message(
                    "Only the host picks the difficulty.", ephemeral=True)
            if self.started:
                return await interaction.response.defer()
            self.tier = btiers.get(sel.values[0])["key"]
            t = btiers.get(self.tier)
            price = btiers.price_of(self.tier, self.key)
            sel.placeholder = (f"{t['emoji']} Difficulty: {t['label']}"
                               + (" (free)" if not price
                                  else f" ({price:,} coins)"))
            for o in sel.options:
                o.default = (o.value == self.tier)
            await self.refresh(interaction)

        sel.callback = cb
        self.add_item(sel)

    async def card_file(self) -> Optional[discord.File]:
        """The lobby card, or None to fall back to build_embed().

        Never raises: a card is decoration, and a failed render must not stop
        anyone starting a fight.
        """
        if not USE_CARD:
            return None
        try:
            buf = await bcard.render_lobby(lobby_card_state(
                self.key, self.party, tier=self.tier,
                footer=f"Starts in {LOBBY_SECONDS}s  ·  Host can start now  ·  +"
                       f"{int(BOSS_ATK_PER_JOIN * 100)}% ATK per teammate"))
            if buf is None:
                return None
            return discord.File(buf, filename=getattr(buf, "name", "boss.png"))
        except Exception:                            # noqa: BLE001
            log.debug("[boss] lobby card failed", exc_info=True)
            return None

    async def send(self, ctx) -> None:
        """Post the lobby — card when one renders, embed when it doesn't."""
        f = await self.card_file()
        if f is not None:
            self.message = await ctx.send(file=f, view=self)
        else:
            self.message = await ctx.send(embed=self.build_embed(), view=self)

    async def refresh(self, interaction: discord.Interaction) -> None:
        """Redraw after someone joins. Swaps the attachment, not just the embed."""
        f = await self.card_file()
        edit = interaction.edit_original_response if interaction.response.is_done() else interaction.response.edit_message
        if f is not None:
            await edit(embed=None, attachments=[f], view=self)
        else:
            await edit(embed=self.build_embed(), attachments=[], view=self)

    def build_embed(self) -> discord.Embed:
        cfg = BOSSES[self.key]
        extra = len(self.party) - 1
        hp  = btiers.scale_hp(scaled_boss_hp(cfg, extra), self.tier)
        atk = btiers.scale_attack(
            boss_stats(cfg)[0] * (1 + BOSS_ATK_PER_JOIN * extra), self.tier)
        max_party = _max_party_for(cfg)
        e = discord.Embed(
            title=f"{cfg['emoji']}  {cfg['name']}",
            description=(
                f"**{self.host.display_name}** is challenging this boss.\n"
                + ("**1v1 ONLY** — only the host may battle this boss."
                   if max_party == 1 else "Press **⚔️ Join** to fight alongside them.")
            ),
            color=cfg["colour"],
        )
        e.add_field(
            name=f"Party ({len(self.party)}/{max_party})",
            value="\n".join(f"• {m.display_name}" for m in self.party),
            inline=True,
        )
        # Quote the actual figures rather than a percentage. The old text said
        # "+50% HP" while the code applied +100%, and once HP came from a table
        # a single percentage stopped being able to describe the curve at all.
        e.add_field(
            name="Boss scaling",
            value=(f"❤️ {hp:,} HP\n⚔️ {atk:.0f} ATK"
                   + (f"\n*{len(self.party)} players — solo it has "
                      f"{scaled_boss_hp(cfg, 0):,}*" if extra else "")),
            inline=True,
        )
        # Everybody pays their own way in, so the price has to be on the card
        # BEFORE anyone presses Join — not sprung on them at launch.
        t = btiers.get(self.tier)
        price = btiers.price_of(self.tier, self.key)
        e.add_field(
            name="Difficulty",
            value=(btiers.summary_line(self.tier, self.key)
                   + "\n" + ai.iq_label(_boss_ai_difficulty(cfg))
                   + ("\n*Free — this is the standard fight.*" if not price
                      else f"\n*Each player pays 🪙 {price:,} to enter.*")),
            inline=False,
        )
        e.set_footer(text=f"Starts in {LOBBY_SECONDS}s · Host can start early")
        return e

    @discord.ui.button(label="Join", emoji="⚔️", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, _: discord.ui.Button):
        if self.started:
            return await interaction.response.defer()
        if any(m.id == interaction.user.id for m in self.party):
            return await interaction.response.send_message("You're already in.",
                                                           ephemeral=True)
        cfg = BOSSES[self.key]
        max_party = _max_party_for(cfg)
        if max_party == 1:
            return await interaction.response.send_message(
                f"❌ **{cfg['name']}** is a **1v1 only** boss battle.",
                ephemeral=True,
            )
        if len(self.party) >= max_party:
            return await interaction.response.send_message(
                f"Party is full ({max_party}).", ephemeral=True)
        if interaction.user.id in self.cog._active:
            return await interaction.response.send_message(
                "You're already in a boss fight.", ephemeral=True)
        # Joiners go through the SAME gate as the host. Without this a player
        # who had already used today's attempt (or hadn't unlocked the boss)
        # could still join someone else's lobby and take the rewards.
        ok, msg = await self.cog._can_fight(interaction.user.id, self.key)
        if not ok:
            return await interaction.response.send_message(msg, ephemeral=True)
        # Everybody pays their own entry, so refuse the join rather than let
        # someone sit in the lobby and get dropped at launch. This is a quote,
        # not the charge — the balance is re-read under the lock later.
        if not btiers.can_afford(await get_user(interaction.user.id), self.tier,
                                 self.key):
            t = btiers.get(self.tier)
            _p = btiers.price_of(self.tier, self.key)
            return await interaction.response.send_message(
                f"❌ **{t['label']}** costs 🪙 **{_p:,}** per player — "
                f"you can't cover it. Ask the host for an easier tier.",
                ephemeral=True)

        self.party.append(interaction.user)
        self.cog._active.add(interaction.user.id)
        await self.refresh(interaction)

    @discord.ui.button(label="Start", emoji="▶", style=discord.ButtonStyle.primary)
    async def start(self, interaction: discord.Interaction, _: discord.ui.Button):
        if interaction.user.id != self.host.id:
            return await interaction.response.send_message(
                "Only the host can start.", ephemeral=True)
        await self._launch(interaction)

    async def _launch(self, interaction: Optional[discord.Interaction]):
        async with self._launch_lock:
            if self.started:
                return
            try:
                await self._launch_once(interaction)
            except Exception:
                log.exception("[boss] lobby launch failed for %s", self.host.id)
                if not self._fight_posted:
                    # The lobby may have collected fees before Discord refused
                    # the battle message. Put those fees and attempts back.
                    for uid, amount in self._paid.items():
                        try:
                            await mutate_user(uid, lambda p, n=amount: p.__setitem__(
                                "coins", int(p.get("coins", 0) or 0) + n))
                        except Exception:
                            log.exception("[boss] entry refund failed for %s", uid)
                    for uid in self._daily_charged:
                        try:
                            def restore(p):
                                daily = dict(p.get("boss_daily") or {})
                                daily.pop(self.key, None)
                                p["boss_daily"] = daily
                            await mutate_user(uid, restore)
                        except Exception:
                            log.exception("[boss] attempt restore failed for %s", uid)
                    for member in self.party:
                        self.cog._active.discard(member.id)
                    self.stop()
                if self._fight_posted:
                    return
                if interaction is not None and not interaction.response.is_done():
                    await interaction.response.send_message(
                        "❌ The boss fight couldn't start. Please try again.",
                        ephemeral=True)
                elif self.message:
                    await self.message.channel.send(
                        "❌ The boss fight couldn't start. Please try again.")

    async def _launch_once(self, interaction: Optional[discord.Interaction]):
        if self.started:
            return
        self.started = True
        for c in self.children:
            c.disabled = True

        # Resolve equipment and kits before taking an entry fee. A missing or
        # broken blade must never consume coins for a fight that cannot exist.
        fight = await BossFight.create(self.host, self.key,
                                       party=self.party, tier=self.tier)

        # ── Charge the difficulty tier ───────────────────────────────────────
        # Under the user lock, per member, with the balance re-read there — the
        # lobby card can sit on screen for 45 seconds and the number printed on
        # it is a display, not an authority. Raising inside mutate_user
        # abandons the write, so a refused purchase cannot take the coins.
        #
        # Anyone who can no longer pay is DROPPED rather than blocking the
        # launch: this runs from on_timeout too, where nobody is present to fix
        # it. And if the host can't pay, the whole fight falls back to the free
        # tier instead of failing — a lobby that refuses to start is worse than
        # an easier fight.
        tier   = self.tier
        broke: list[discord.Member] = []
        if btiers.price_of(tier, self.key) > 0:
            try:
                self._paid[self.host.id] = await btiers.charge_for(
                    self.host.id, tier, self.key)
            except btiers.TierError:
                tier = btiers.DEFAULT_TIER
            else:
                for member in self.party[1:]:
                    try:
                        self._paid[member.id] = await btiers.charge_for(
                            member.id, tier, self.key)
                    except btiers.TierError:
                        broke.append(member)
                    except Exception as e:           # noqa: BLE001
                        log.warning("tier charge failed for %s: %s", member.id, e)
                        broke.append(member)
        for m in broke:
            self.party.remove(m)
            self.cog._active.discard(m.id)

        if broke or tier != self.tier:
            fight = await BossFight.create(self.host, self.key,
                                           party=self.party, tier=tier)
        # Charge the daily attempt for EVERY member, at launch. Charging only
        # the host would let three friends farm a boss by taking turns hosting,
        # and charging on the result would make a loss free.
        for member in self.party:
            await charge_daily(member.id, self.key)
            if self.key not in UNTIMED_BOSSES:
                self._daily_charged.add(member.id)
        view  = BossView(self.cog, fight)
        fight.line = gemini.canned("intro", fight.cfg["name"])

        buf = None
        if USE_CARD:
            try:
                buf = await bcard.render(fight.card_state())
            except Exception:                            # noqa: BLE001
                log.debug("[boss] opening card failed", exc_info=True)
        if buf is not None:
            fname = getattr(buf, "name", "boss.png")
            e = discord.Embed(color=fight.cfg["colour"])
            e.set_image(url=f"attachment://{fname}")
            payload = {"embed": e, "file": discord.File(buf, filename=fname),
                       "view": view}
        else:
            payload = {"embed": view.embed(), "view": view}

        if interaction is not None:
            await interaction.response.edit_message(view=self)
            view.message = await interaction.followup.send(**payload, wait=True)
        elif self.message:
            await self.message.edit(view=self)
            view.message = await self.message.channel.send(**payload)
        if view.message is None:
            raise RuntimeError("boss fight has no message")
        self._fight_posted = True

        # Say so out loud when the tier didn't land the way the lobby showed —
        # a player silently dropped from a fight, or a party that quietly got
        # an easier boss than the card promised, is worse than the refusal.
        notes = []
        if tier != self.tier:
            notes.append(f"⚠️ {self.host.display_name} couldn't cover "
                         f"**{btiers.get(self.tier)['label']}** — this is a "
                         f"**{btiers.get(tier)['label']}** fight.")
        if broke:
            notes.append("⚠️ Left behind (couldn't pay the entry): "
                         + ", ".join(m.display_name for m in broke))
        if notes and view.message:
            try:
                await view.message.channel.send("\n".join(notes))
            except Exception:                        # noqa: BLE001
                pass

        self.cog._spawn(view.refresh_line("intro"))

    async def on_timeout(self):
        if not self.started:
            await self._launch(None)


class BossEncounterView(discord.ui.View):
    def __init__(self, cog, guild_id, key):
        super().__init__(timeout=BOSS_SPAWN_SECONDS)
        self.cog, self.guild_id, self.key = cog, guild_id, key
        self.message = None
        self.claimed = False
        self._claim_lock = asyncio.Lock()

    def embed(self):
        cfg = BOSSES[self.key]
        embed = discord.Embed(
            title=f"{cfg['emoji']} A boss appeared: {cfg['name']}!",
            description=f"{cfg['blurb']}\n\nPress **Challenge** to open a party lobby. "
                        "Defeat it to earn its **original Bey**.\n"
                        f"🧠 **{ai.iq_label(BOSS_AI_DIFFICULTY)}**",
            colour=cfg["colour"],
        )
        prof = binfo.REGISTRY.get(self.key, {})
        if prof.get("image_url"):
            embed.set_image(url=prof["image_url"])
        if self.key == "nemesis":
            embed.add_field(name="🔒 Unlock requirement", value=NEMESIS_REQUIREMENT, inline=False)
        embed.set_footer(text="First eligible challenger hosts • Expires in 5 minutes")
        return embed

    @discord.ui.button(label="Challenge", emoji="⚔️", style=discord.ButtonStyle.danger)
    async def challenge(self, interaction, _button):
        async with self._claim_lock:
            if (self.claimed or self.is_finished()
                    or self.cog._encounters.get(self.guild_id) is not self):
                return await interaction.response.send_message("This boss encounter is no longer available.", ephemeral=True)
            await interaction.response.defer()
            lobby = await self.cog.launch(interaction, self.key)
            if lobby is not None:
                self.claimed = True
                self.cog._encounters.pop(self.guild_id, None)
                self.stop()

    async def on_timeout(self):
        async with self._claim_lock:
            if self.claimed:
                return
            if self.cog._encounters.get(self.guild_id) is self:
                self.cog._encounters.pop(self.guild_id, None)
            for button in self.children:
                button.disabled = True
            if self.message:
                try:
                    await self.message.edit(content="⏰ The boss left the arena.", view=self)
                except discord.HTTPException:
                    pass


class _SellCopyConfirm(discord.ui.View):
    """Selling destroys a roll that can never be recovered — a 1-in-10,000,000
    Perfect is one mis-tap away from gone — so the sale is confirmed first."""

    def __init__(self, owner, copy: dict, value: int):
        super().__init__(timeout=30)
        self.owner, self.copy, self.value = owner, copy, value
        self.message = None
        self.settling = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message(
                "That isn't your copy.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Sell", emoji="\U0001f4b0",
                       style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _btn):
        if self.settling:
            return await interaction.response.send_message("Sale is processing.", ephemeral=True)
        self.settling = True
        await interaction.response.defer()
        try:
            gone = await bcopy.sell_copy(self.owner.id, self.copy["id"], self.value)
        except ValueError as exc:
            self.stop()
            return await interaction.edit_original_response(content=str(exc), view=None)
        except Exception:
            log.exception("Boss-copy sale settlement failed")
            self.stop()
            return await interaction.edit_original_response(
                content="Couldn't verify the sale. Check your inventory before trying again.", view=None)
        self.stop()
        if gone is None:
            return await interaction.edit_original_response(
                content="❌ That copy is already gone.", view=None)
        receipt = (f"💰 Sold **{gone['name']}** "
                   f"({gone['grade']} · `#{gone['id']}`) for 🪙 **{self.value:,}**.")
        try:
            await interaction.edit_original_response(content=receipt, view=None)
        except discord.HTTPException:
            await interaction.followup.send(receipt, ephemeral=True)

    @discord.ui.button(label="Keep", emoji="\U0001f6e1\ufe0f",
                       style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _btn):
        if self.settling:
            return await interaction.response.send_message("Sale is processing.", ephemeral=True)
        self.stop()
        await interaction.response.edit_message(
            content="\U0001f6e1\ufe0f Kept.", view=None)

    async def on_timeout(self):
        if self.message and not self.settling:
            try:
                await self.message.edit(content="\u23f1\ufe0f Sale expired.", view=None)
            except Exception:
                pass


class BossCog(commands.Cog, name="Boss"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._active: set[int] = set()
        self._cooldowns: dict[tuple[int, str], float] = {}
        # asyncio only holds a weak reference to a running task, so a bare
        # create_task() can be garbage-collected mid-flight and the boss just
        # goes quiet. Keep a strong ref until it finishes.
        self._tasks: set = set()
        self._encounters: dict[int, BossEncounterView] = {}
        self._encounter_lock = asyncio.Lock()
        self._host_lock = asyncio.Lock()

    async def cog_check(self, ctx: commands.Context) -> bool:
        """One gate for the whole cog while the system is locked.

        Checked here rather than decorating each command so a command added
        later is locked by default — the failure mode of forgetting a
        decorator is a command that quietly stays open.

        The bot owner is exempt so the rework can be tested in place.
        """
        if not BOSS_SYSTEM_LOCKED:
            return True
        if ctx.command and ctx.command.name in LOCK_EXEMPT:
            return True
        if ctx.author.id in ADMIN_IDS or ctx.author.id == MASTER_ID:
            return True
        raise BossSystemLocked()

    async def cog_command_error(self, ctx: commands.Context,
                                error: Exception) -> None:
        if isinstance(getattr(error, "original", error), BossSystemLocked) \
                or isinstance(error, (BossSystemLocked, commands.CheckFailure)):
            e = discord.Embed(title=LOCK_TITLE, description=LOCK_MESSAGE,
                              colour=0x4E5058)
            try:
                await ctx.send(embed=e)
            except Exception:                        # noqa: BLE001
                pass
            return
        log.warning("boss command error in %s: %s",
                    getattr(ctx.command, "name", "?"), error)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def cog_unload(self):
        for encounter in self._encounters.values():
            encounter.stop()
        self._encounters.clear()
        for t in list(self._tasks):
            t.cancel()

    @commands.Cog.listener()
    async def on_beycord_spawn_cycle(self, channel):
        if BOSS_SYSTEM_LOCKED:
            return

        # Nemesis is a separate ultra-rare roll. Keep the existing 5% encounter
        # rate for the other bosses instead of making the entire boss system
        # effectively disappear when Nemesis is set to 1 in 10 billion.
        if random.random() < NEMESIS_SPAWN_CHANCE:
            key = "nemesis"
        else:
            if random.random() >= BOSS_SPAWN_CHANCE:
                return
            key = random.choice(tuple(k for k in BOSSES if k != "nemesis"))

        async with self._encounter_lock:
            if channel.guild.id in self._encounters:
                return
            view = BossEncounterView(self, channel.guild.id, key)
            self._encounters[channel.guild.id] = view
            try:
                view.message = await channel.send(embed=view.embed(), view=view)
            except Exception:
                view.stop()
                self._encounters.pop(channel.guild.id, None)
                log.exception("Could not post random boss in guild %s", channel.guild.id)

    @commands.command(name="bossrewards")
    async def bossrewards(self, ctx):
        """Collect original boss rewards held while your inventory was full."""
        granted, remaining = await mutate_user(ctx.author.id, originals.claim_pending)
        message = "🌀 Added: " + ", ".join(granted[:10]) if granted else "No original boss rewards collected."
        if len(granted) > 10:
            message += f" and {len(granted) - 10} more. See `;inventory`."
        if remaining:
            message += f"\n🎒 {remaining} reward(s) still saved. Free inventory slots and use `;bossrewards` again."
        await ctx.send(message)

    # ── Rewards ──────────────────────────────────────────────────────────────
    async def finish(self, fight: BossFight, channel):
        for m in fight.party:
            self._active.discard(m.id)
        cfg = fight.cfg

        if fight.result == "forfeit":
            return await channel.send(embed=discord.Embed(
                title="🏳️ Boss fight forfeited",
                description="The host ended the fight for the party. No rewards awarded.",
                color=0xe74c3c))

        if fight.result != "win":
            line = await gemini.say_with_deadline(
                cfg["name"], cfg["persona"], "victory", fight.state())
            e = discord.Embed(
                title=f"💀  {cfg['name']} stands unbeaten",
                description=f"*“{line}”*\n\nWatch for the next random boss spawn.",
                color=0xe74c3c,
            )
            if fight.result == "draw":
                e.title = f"🤝  Double knockout against {cfg['name']}"
            return await channel.send(f"{fight.player.mention}", embed=e)

        reward = cfg["reward"]

        # Each winner gets the original definition in ordinary inventory.
        # Existing rolled copies remain intact for backwards compatibility.
        prof = binfo.REGISTRY.get(fight.key)
        drops: list[tuple] = []  # (member, original name, queued)
        first_any = False

        xp_gains: list[tuple] = []
        t_coins  = btiers.scale_reward(reward["coins"],  fight.tier)
        t_casino = btiers.scale_reward(reward["casino"], fight.tier)

        for member in fight.party:

            def grant(profile):
                receipts = list(profile.get("boss_reward_receipts") or [])
                if fight.reward_id in receipts:
                    return None
                first = fight.key not in set(profile.get("bosses_cleared") or [])
                profile["coins"] = int(profile.get("coins", 0) or 0) + t_coins * (2 if first else 1)
                cleared = list(profile.get("bosses_cleared") or [])
                if first:
                    cleared.append(fight.key)
                profile["bosses_cleared"] = cleared
                drop_name, queued = originals.grant_original(profile, fight.key) if prof else (None, False)
                w_boxes = int(reward.get("winter_boxes") or 0)
                w_coupons = int(reward.get("winter_coupons") or 0)
                w_title = reward.get("title")
                if w_boxes > 0 or w_coupons > 0:
                    try:
                        from cogs.events import christmas_core as _xmas
                        if w_boxes > 0:
                            _xmas.grant_presents(profile, w_boxes)
                        if w_coupons > 0:
                            _xmas.grant_winter_coupons(profile, w_coupons)
                    except Exception:
                        log.exception("boss winter reward failed for %s", member.id)
                if w_title:
                    titles = list(profile.get("titles") or [])
                    if w_title not in titles:
                        titles.append(w_title)
                    profile["titles"] = titles
                    if not profile.get("equipped_title") and not profile.get("title"):
                        profile["equipped_title"] = w_title
                        profile["title"] = w_title
                bey_gain = None
                blade = profile.get("active_beyblade")
                if blade and not profile.get("active_copy"):
                    try:
                        bey_gain = bcopy_levels.award(
                            profile, blade,
                            btiers.scale_reward(BOSS_BEY_XP, fight.tier))
                    except Exception:
                        log.exception("boss bey XP failed for %s", member.id)
                profile["boss_reward_receipts"] = (receipts + [fight.reward_id])[-50:]
                return first, bey_gain, drop_name, queued

            granted = await mutate_user(member.id, grant)
            if granted is None:
                continue
            first, bey_gain, drop_name, queued = granted
            first_any = first_any or first
            try:
                await asyncio.to_thread(grant_xp, member.id,
                         btiers.scale_reward(BOSS_TRAINER_XP, fight.tier))
            except Exception:                        # noqa: BLE001
                log.warning("boss trainer XP failed for %s", member.id)
            xp_gains.append((member, bey_gain))

            await casino_wallet.credit(
                member.id, t_casino * (2 if first else 1))
            self._cooldowns[(member.id, fight.key)] = time.time()

            drops.append((member, drop_name, queued))

        # Headline numbers reflect a first clear if it was one for anybody.
        coins  = t_coins  * (2 if first_any else 1)
        casino = t_casino * (2 if first_any else 1)

        line = await gemini.say_with_deadline(
            cfg["name"], cfg["persona"], "defeat", fight.state())
        e = discord.Embed(
            title=f"🏆  {cfg['name']} defeated!",
            description=f"*“{line}”*",
            color=0x2ecc71,
        )
        e.add_field(name="🪙 Beycoins", value=f"+{coins:,}", inline=True)
        e.add_field(name="🎰 Casino", value=f"+{casino:,}", inline=True)
        w_boxes = int(reward.get("winter_boxes") or 0)
        w_coupons = int(reward.get("winter_coupons") or 0)
        w_title = reward.get("title")
        if w_boxes > 0 or w_coupons > 0 or w_title:
            parts = []
            if w_boxes > 0:
                parts.append(f"🎁 **+{w_boxes}× Winter Box**")
            if w_coupons > 0:
                parts.append(f"🎟️ **+{w_coupons}× Winter Coupon**")
            if w_title:
                parts.append(f"🏅 **Title: {w_title}**")
            e.add_field(name="❄️ Winter Rewards", value=" • ".join(parts), inline=False)
        if cfg.get("image_url"):
            e.set_thumbnail(url=cfg["image_url"])
        # Report what was actually GRANTED, not the constant — an EXP Surge
        # multiplies inside grant_xp/award, so printing the constant would say
        # "+400" while ten times that landed.
        xp_lines = [f"⭐ +{btiers.scale_reward(BOSS_TRAINER_XP, fight.tier):,}"
                    f" Trainer EXP"]
        for member, gain in xp_gains:
            if not gain:
                continue
            who = "" if len(xp_gains) == 1 else f" ({member.display_name})"
            xp_lines.append(
                f"🌀 **{gain['blade']}**{who} +{gain['gained']:,} EXP"
                + (f" — **Lv {gain['level']}!**" if gain["leveled"] else ""))
        e.add_field(name="📈 Experience", value="\n".join(xp_lines), inline=False)
        for member, name, queued in drops:
            if not name:
                continue
            who = "" if len(drops) == 1 else f" — {member.display_name}"
            e.add_field(
                name=f"🌀 Original Bey earned!{who}",
                value=f"**{name}** — full base stats and abilities.\n"
                      + ("Inventory full: saved safely. Free a slot, then use `;bossrewards`."
                         if queued else "Added to your inventory. Use `;equip <name>` to equip it."),
                inline=False,
            )
        if first_any:
            e.add_field(name="✨ First clear", value="Rewards doubled!", inline=False)
        e.set_footer(text=f"Cleared in {fight.turn} turns"
                          + ("  •  ;inventory to view your Beys" if drops else ""))
        mentions = " ".join(m.mention for m in fight.party)
        await channel.send(mentions, embed=e)

    # ── Launch ───────────────────────────────────────────────────────────────
    async def launch(self, interaction: discord.Interaction, key: str):
        # One player cannot claim two encounters concurrently across servers.
        async with self._host_lock:
            return await self._launch_encounter(interaction, key)

    async def _launch_encounter(self, interaction: discord.Interaction, key: str):
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        # A picker posted BEFORE the lock still has live buttons until its view
        # times out, so the command gate alone doesn't close every door.
        if BOSS_SYSTEM_LOCKED and interaction.user.id not in ADMIN_IDS and interaction.user.id != MASTER_ID:
            await send(embed=discord.Embed(title=LOCK_TITLE, description=LOCK_MESSAGE,
                                          colour=0x4E5058), ephemeral=True)
            return None
        if key not in BOSSES:
            return await send("This boss encounter is no longer available.", ephemeral=True)
        player = interaction.user
        ok, msg = await self._can_fight(player.id, key)
        if not ok:
            await send(msg, ephemeral=True)
            return None

        self._active.add(player.id)
        lobby = BossLobbyView(self, player, key)
        try:
            await lobby.refresh(interaction)
            lobby.message = await interaction.original_response()
        except Exception:
            lobby.stop()
            self._active.discard(player.id)
            raise
        return lobby

    async def _can_fight(self, user_id: int, key: str) -> tuple[bool, str]:
        if user_id in self._active:
            return False, "❌ You're already in a boss fight!"
        profile = await get_user(user_id)
        if not await bcopy.has_equipped_blade(user_id):
            return False, "❌ Equip a blade first — `;equip <name>` (or `;start`)."

        # Progression lock.
        if key == "nemesis" and not nemesis_unlocked(profile):
            return False, f"🔒 **{BOSSES[key]['name']}** is locked.\n{NEMESIS_REQUIREMENT}"

        # Daily limit, persisted so a restart doesn't hand out a free attempt.
        left = daily_remaining(profile, key)
        if left > 0:
            return False, (f"🌙 You've faced that boss recently.\n"
                           f"Next attempt in **{_fmt_wait(left)}**.")

        if key not in UNTIMED_BOSSES:
            last = self._cooldowns.get((user_id, key), 0)
            left = COOLDOWN_MIN * 60 - (time.time() - last)
            if left > 0:
                return False, (f"⏳ You've just beaten that one. "
                               f"Try again in {int(left // 60) + 1}m.")
        return True, ""

    # ── Commands ─────────────────────────────────────────────────────────────
    @commands.command(name="bossinfo", aliases=["bossbey", "bossblade"])
    async def bossinfo(self, ctx: commands.Context, *, name: str = None):
        """📖 Info card for a boss-only blade."""
        if not name:
            return await ctx.send(
                "📖 Usage: `;bossinfo <name>`\nAvailable: "
                + " · ".join(f"**{n}**" for n in binfo.names()))
        prof = binfo.find(name)
        if prof is None:
            return await ctx.send(
                f"❌ No boss blade called **{name}**.\nTry: "
                + " · ".join(f"`{n}`" for n in binfo.names()))
        await binfo.send_info(ctx, prof, as_copy=binfo.wants_copy(name))

    @commands.command(name="copies", aliases=["bosscopies", "mycopies"])
    async def copies(self, ctx: commands.Context):
        """🧬 The boss copies you've collected."""
        rows = await bcopy.all_copies(ctx.author.id)
        if not rows:
            return await ctx.send(
                "🧬 You have no legacy boss copies. Random boss wins now award original Beys in `;inventory`.")

        # all_copies() already returns best-first, and find_copy() indexes the
        # same order — re-sorting here is what broke ";copy <number>".
        def render(c, idx):
            prof = binfo.REGISTRY.get(c["source"])
            d = bcopy.describe(c, prof) if prof else {"emoji": "🧬", "pct": 0}
            awk = " ✨" if c["awakening"] else ""
            return (f"{d['emoji']} **{idx + 1}. {c['name']}**{awk}\n"
                    f"　{c['grade']} · {d.get('pct', 0):.0f}% power · "
                    f"`#{c['id']}`")

        def option_of(c):
            return (f"{c['grade']} — {c['name']}"[:96],
                    f"#{c['id']}" + (" · awakening" if c["awakening"] else ""),
                    bcopy.grade_meta(c.get("grade"))[0])

        async def detail(interaction, c):
            prof = binfo.REGISTRY.get(c["source"])
            if prof is None:
                return await interaction.response.defer()
            await interaction.response.send_message(
                embed=bcopy_embed(c, prof), ephemeral=True)

        view = MobileListView(
            owner=ctx.author, title="🧬  Your Boss Copies", items=rows,
            render=render, option_of=option_of, detail=detail,
            detail_placeholder="🔍 Open a copy…", colour=0x9b59b6,
            footer="best grade first  •  ;copy <number|id> for the card",
        )
        view.message = await ctx.send(embed=view.embed(), view=view)

    @commands.command(name="equipcopy", aliases=["ecopy", "copyequip"])
    async def equipcopy_cmd(self, ctx: commands.Context, ref: str = None):
        """🧬 Equip one of your boss copies. Usage: ;equipcopy <number|id>"""
        if not ref:
            return await ctx.send(
                "🧬 Usage: `;equipcopy <number|id>` — `;copies` to list them.")
        c = await bcopy.find_copy(ctx.author.id, ref)
        if c is None:
            return await ctx.send(f"❌ No copy matching **{ref}**. Try `;copies`.")
        await bcopy.equip(ctx.author.id, c["id"])
        src = binfo.REGISTRY.get(c["source"])
        d   = bcopy.describe(c, src) if src else {"emoji": "🧬", "pct": 0}
        await ctx.send(
            f"{d['emoji']} Equipped **{c['name']}** — {c['grade']} copy "
            f"`#{c['id']}` ({d.get('pct', 0):.0f}% power).\n"
            f"Use `;equip <blade>` to switch back to a normal Beyblade.")

    @commands.command(name="sellcopy", aliases=["scopy", "copysell"])
    async def sellcopy_cmd(self, ctx: commands.Context, ref: str = None):
        """💰 Sell a boss copy for coins. Usage: ;sellcopy <number|id>"""
        if not ref:
            return await ctx.send(
                "💰 Usage: `;sellcopy <number|id>` — `;copies` to list them.")
        c = await bcopy.find_copy(ctx.author.id, ref)
        if c is None:
            return await ctx.send(f"❌ No copy matching **{ref}**. Try `;copies`.")
        src   = binfo.REGISTRY.get(c["source"])
        value = bcopy.sell_value(c, src)

        view = _SellCopyConfirm(ctx.author, c, value)
        view.message = await ctx.send(
            f"🧬 Sell **{c['name']}** ({c['grade']} · `#{c['id']}`) "
            f"for 🪙 **{value:,}**?\nThis cannot be undone.", view=view)

    @commands.command(name="copy", aliases=["copybey", "bosscopy"])
    async def copy_cmd(self, ctx: commands.Context, ref: str = None):
        """🧬 Card for one of your copies. Usage: ;copy <number|id>"""
        if not ref:
            return await ctx.send("🧬 Usage: `;copy <number|id>` — `;copies` to list them.")
        c = await bcopy.find_copy(ctx.author.id, ref)
        if c is None:
            return await ctx.send(f"❌ No copy matching **{ref}**. Try `;copies`.")
        prof = binfo.REGISTRY.get(c["source"])
        if prof is None:
            return await ctx.send("❌ That copy's source boss no longer exists.")

        async with ctx.typing():
            buf, ext = None, "png"
            try:
                from utils import info_card
                b = await info_card.render_info_card(bcopy.to_blade(c, prof))
                if b is not None:
                    import io as _io
                    data, ext = info_card.compress(b.getvalue())
                    buf = _io.BytesIO(data)
            except Exception:
                buf = None
        if buf is not None:
            return await ctx.send(
                file=discord.File(buf, filename=f"copy_{c['id']}.{ext}"))
        await ctx.send(embed=bcopy_embed(c, prof))

    @commands.command(name="bosstiers", aliases=["bossdifficulty", "btiers"])
    async def bosstiers(self, ctx: commands.Context):
        """⚔️ The five boss difficulties, what they cost and what they pay."""
        coins = int((await get_user(ctx.author.id)).get("coins", 0) or 0)
        e = discord.Embed(
            title="⚔️  Boss difficulty",
            description=(
                "The host picks a tier in the lobby and **every player pays "
                "their own entry**. Higher tiers increase boss HP, attack and coin/EXP rewards. "
                "Every tier uses **IQ 2** and awards the **original Bey** on victory."),
            colour=0x8E44AD,
        )
        for k in btiers.ORDERED:
            t = btiers.TIERS[k]
            afford = "" if coins >= t["price"] else "  ⚠️ *can't afford*"
            e.add_field(
                name=f"{t['emoji']} {t['label']} — "
                     + ("free" if not t["price"] else f"🪙 {t['price']:,}")
                     + afford,
                value=(f"{t['blurb']}\n"
                       f"❤️ ×{t['hp_mult']:g} HP · ⚔️ ×{t['atk_mult']:g} ATK · "
                       f"💰 ×{t['reward_mult']:g} rewards\n"
                       "🧠 IQ 2 · 🌀 Original Bey reward"),
                inline=False,
            )
        e.set_footer(text=f"You have 🪙 {coins:,}  ·  Challenge a random boss spawn")
        await ctx.send(embed=e)

    @commands.command(name="bosses", aliases=["bosslist"])
    async def bosses(self, ctx: commands.Context):
        """👹 The boss roster and your clears."""
        profile = await get_user(ctx.author.id)
        cleared = set(profile.get("bosses_cleared") or [])
        e = discord.Embed(
            title="👹  Boss Roster",
            description=f"Cleared **{len(cleared)}/{len(BOSSES)}**",
            color=0x9b59b6,
        )
        for key, cfg in BOSSES.items():
            locked = key == "nemesis" and not nemesis_unlocked(profile)
            requirement = f"\n🔒 {NEMESIS_REQUIREMENT}" if locked else ""
            bey_type = binfo.REGISTRY.get(key, {}).get("type", "Balance")
            e.add_field(
                name=f"{'🔒 ' if locked else ''}{cfg['emoji']} {cfg['name']}{' ✅' if key in cleared else ''}",
                value=(f"*{cfg['blurb']}*\n"
                       f"{bey_type} · IQ 2 · {cfg['hp']:,} HP · "
                       f"🪙 {cfg['reward']['coins']:,} + 🎰 {cfg['reward']['casino']:,}{requirement}"),
                inline=False,
            )
        e.set_footer(text="Challenge a random boss spawn  •  IQ 2  •  first clear pays double")
        await ctx.send(embed=e)


async def setup(bot: commands.Bot):
    await bot.add_cog(BossCog(bot))
