"""
cogs/abilities/ability_engine.py  —  Generic Rules Engine (v2)
==============================================================
A fully data-driven ability engine.  ZERO blade names appear in this file.
Every ability is expressed as *rules* in beyblades.json:

    "abilities": [
      {
        "name": "Infernal Armor",
        "description": "…",
        "rules": [
          {
            "when":   "on_take_damage",            # trigger (see TRIGGERS)
            "if":     [{"cond": "hp_below_pct", "value": 0.5}],   # optional AND-list
            "chance": 0.3,                          # optional proc chance 0–1
            "once":   "battle",                     # optional: fire once per battle
            "do":     [                             # effect ops (see OPS)
              {"op": "reflect_pct",  "value": 25},
              {"op": "shield",       "value": 40}
            ]
          }
        ]
      }
    ]

Legacy abilities (flat effect fields, no "rules" key) are auto-converted at
setup time by `legacy_convert()` — a pure *pattern* mapper with no per-blade
logic — so the whole existing roster keeps working without JSON migration.
New abilities should be written directly in rules form; ANY combination of
triggers, conditions and ops is supported without touching code.

Public API (unchanged — session.py / attack_manager.py need no edits):
  AbilityEngine(session)
  .setup(key, blade) -> list[str]
  .apply(mover_key, other_key, mover_blade, other_blade, move, matchup,
         dmg_dealt, dmg_taken, is_first_hit=True, cumulative_dmg=0,
         is_last_hit=True) -> (dmg_dealt, dmg_taken, logs)
  ._get_abilities(blade, key="") -> list[dict]
  .process_hit_proc(key, blade, okey, hit_dmg) -> (int, list[str])
  .consume_solar_flare(key, blade) -> (int, list[str])   # generic primed bonus
  .apply_stamina_regen(key) -> list[str]
  .apply_dot_tick_extras(key, blade) -> list[str]
  .needs_pre_battle_choice(key) / .resolve_pre_battle_choice(key, mode)
  attrs: guaranteed_crit_turns, special_boost_flat, post_rebirth_reflect,
         demon_mode_atk_stacks, ability_2_disabled  (shared with StatusManager)
"""
from __future__ import annotations

import math
import hashlib
import random
from typing import Any

from cogs.battle.constants import (
    MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_SPECIAL, MOVE_CHARGE,
    SPECIAL_GAUGE_MAX,
)
from cogs.battle.damage_filter import DamageFilter
from cogs.battle import corruption, purification
from .legacy_convert import legacy_convert
from .extended_effects import ExtendedEffects, OPS as EXTENDED_OPS
from .genetic_engine import GeneticEngine
from .tactical_effects import TacticalEffects, OPS as TACTICAL_OPS

# ── Vocabulary ────────────────────────────────────────────────────────────────

TRIGGERS = frozenset({
    "passive",          # every round the owner acts (offensive side)
    "on_defend",        # every incoming attack attempt (defensive side)
    "on_take_damage",   # owner actually received damage this round
    # full move × result matrix
    "on_attack_win",  "on_attack_loss",  "on_attack_mirror",
    "on_defense_win", "on_defense_loss", "on_defense_mirror",
    "on_stamina_win", "on_stamina_loss", "on_stamina_mirror",
    "on_any_win", "on_any_loss",
    "on_attack_hit",    # owner's Attack landed (once per move unless per_hit)
    "on_attack_land",   # alias for on_attack_hit
    "on_hit",           # per-hit proc (each hit of Attack / multi-hit Special)
    "on_any_hit",       # unified per-hit trigger for Attacks & Specials
    "on_damage_dealt",  # post-commit hook with actual HP damage dealt
    "on_damage_received",  # post-commit hook with actual incoming move HP damage
    "on_special",       # owner fired their Special (once, on first hit)
    "on_special_last_hit",  # final hit of multi-hit Special
    "on_mirror",        # both picked the same move (any move)
    # threshold triggers (fire while the condition holds, once per move)
    "on_low_hp", "on_high_hp", "on_low_stamina", "on_high_stamina",
    "on_low_stability",  # stability's sibling of on_low_hp — the bar had no
                         # threshold hook at all, so nothing could react to
                         # wobbling, only to the ring-out that ends the fight
    "turn_start", "turn_end", "on_round_end",  # after both actions resolve
    "setup",
    # ── Button-rework hooks ──────────────────────────────────────────────
    # The move x result matrix technically spells on_charge_win/_loss, but
    # calc_damage returns "mirror" for EVERY charge, so those two can never
    # fire and only on_charge_mirror is reachable. A plain on_charge is the
    # honest hook, and its absence is a large part of why zero blades in the
    # roster react to Charge at all.
    "on_charge",
    "on_stability_break",  # last chance before a ring-out is applied
    "on_gauge_full",       # the Special just became available
    "on_would_burst",      # fired before a lethal burst resolves
})

_TRIGGER_ALIASES = {
    "on_attack_land": "on_attack_hit",
}

# default thresholds for threshold-triggers when the rule carries no own `if`
_THRESHOLD_DEFAULTS = {
    "on_low_hp":       ("hp",      "below", 0.50),
    "on_high_hp":      ("hp",      "above", 0.50),
    "on_low_stamina":  ("stamina", "below", 0.35),
    "on_high_stamina": ("stamina", "above", 0.65),
}

_MOVE_NAME = {
    MOVE_ATTACK: "attack", MOVE_DEFENSE: "defense",
    MOVE_STAMINA: "stamina", MOVE_SPECIAL: "special", MOVE_CHARGE: "charge",
}



def _avatar_resist(session, key: str, label: str):
    """Ask the defender's avatar to shrug off a status. Safe if unavailable."""
    try:
        from cogs.battle.avatar_combat import resist_status
        return resist_status(session, key, label)
    except Exception:
        return False, []


class AbilityEngine:
    """Generic, data-driven ability interpreter. One instance per BattleSession."""

    # =========================================================================
    #  Construction / state
    # =========================================================================

    def __init__(self, session: Any):
        self.session = session
        self.st      = session.status                 # StatusManager
        self.damage_filter = DamageFilter(session)
        self.extended = ExtendedEffects(self)
        self.genetic = GeneticEngine(self)
        self.tactical = TacticalEffects(self)
        from .burst_mechanics import BurstMechanics
        self.burst = BurstMechanics(self)
        from cogs.battle.draciel import DracielRuntime
        self.draciel = DracielRuntime(session)
        from cogs.battle.dranzer import DranzerRuntime
        self.dranzer = DranzerRuntime(session)

        # ── Generic rule state (the ONLY ability memory that exists) ─────────
        self.counters:   dict[tuple[str, str], int] = {}   # (key, name) -> value
        self.once_fired: set[tuple[str, int]]       = set()  # (key, rule_id)
        self.modes:      dict[str, str]             = {}   # key -> mode name
        self.primed_bonus: dict[str, int]           = {}   # one-shot dmg bonus
        self.primed_hit_bonus: dict[str, int]       = {}   # next Attack or Special
        self.primed_crit: dict[str, int]            = {}   # crit armed for a later Attack
        self.revive_pool:  dict[str, int]           = {}   # key -> revive HP
        self.revive_pool_pct: dict[str, float]      = {}   # key -> % of max HP
        self.special_pierce_pct: dict[str, float]   = {}   # key -> one-shot % DEF pierce for the next Special hit
        self.special_guaranteed_crit: dict[str, bool] = {}  # key -> guaranteed crit armed for current Special
        self.attack_guaranteed_crit: dict[str, bool] = {}   # key -> guaranteed crit armed for current Attack hit
        self.recoil_flat_mod: dict[str, int]        = {}   # key -> flat adjustment to self-recoil damage
        self.lifesteal_pct: dict[str, float]        = {}   # key -> pct of dmg healed
        self.regen_per_turn: dict[str, int]         = {}   # key -> stamina/turn
        self.hp_regen_per_turn: dict[str, int]      = {}   # key -> hp/turn
        self.stamina_regen_applied_this_round: dict[str, float] = {}
        self.stamina_gained_by_op_this_round: dict[str, list[tuple[str, float]]] = {}
        self.pending_critical_rewards: dict[str, bool] = {}
        self.pending_lifesteal_hits: dict[str, list] = {}
        self.pending_landed_hits: dict[str, list] = {}
        self.partial_true_attack: dict[str, int] = {}
        self.staged_landed_ops: dict[str, list] = {}
        self.pending_hit_once: set[tuple] = set()
        self.projected_hit_counters: dict[str, dict] = {}
        self.hit_counter_before: dict[str, dict] = {}
        self.staged_reflections: dict[str, list] = {}
        self.pending_reflection_hits: dict[str, list] = {}
        self.heal_per_drain: dict[str, int]         = {}   # key -> HP healed per stamina drained
        self.crit_chance_bonus: dict[str, float]    = {}   # key -> engine-side crit prob
        self.crit_damage_mult:  dict[str, float]    = {}   # key -> crit multiplier (default 1.5)
        # Did the hit currently being resolved crit? Set by `apply`, read by the
        # defender's `stacking_resist`. Initialised here as well so a harness
        # that calls `_fire` directly, without going through `apply`, reads
        # False instead of raising.
        self.last_hit_was_crit: bool = False
        self.extra_special_hits: dict[str, int]     = {}   # key -> bonus hits on MOVE_SPECIAL
        self.debuff_immune: dict[str, bool]         = {}   # key -> ignores enemy debuffs
        self.eclipse_phase: dict[str, bool]         = {}   # key -> active eclipse phase
        self.eclipse_sealed: dict[str, bool]        = {}   # (key, name) or key -> sealed
        self.chain_crit_active: dict[str, bool]     = {}   # key -> chain crit triggered in multi-hit special
        self.obsession_stacks: dict[str, int]       = {}   # key -> Obsession stacks (+10% Crit Chance each)
        self.obsession_timer: dict[str, int]        = {}   # key -> rounds remaining before stacks decay
        self.unleash_hound_active: dict[str, bool]  = {}   # key -> Unleash the Hound active
        self.clone_duration: dict[str, int]         = {}   # key -> clone duration in rounds

        # ── The debuff ward ──────────────────────────────────────────────────
        # `debuff_immune` is a permanent on/off flag: once set, that side
        # ignores debuffs for the rest of the battle. Kirindael's Horn of
        # Purity is the opposite shape — it lies dormant, wakes on the FIRST
        # debuff aimed at it, protects for a couple of rounds, pays out a
        # resource for having done so, and then goes dormant again. A boolean
        # cannot hold "dormant / active for N more rounds", and the payout has
        # nowhere to hang off, so the ward gets its own two dicts.
        self.ward_cfg:   dict[str, dict] = {}   # key -> how its ward behaves
        self.ward_turns: dict[str, int]  = {}   # key -> rounds of cover left

        # ── Zones ────────────────────────────────────────────────────────────
        # A field that persists for N rounds and discharges a fixed number of
        # times across that window. `timed_dmg_amps` is the closest existing
        # thing and it only scales OTHER damage; `burn` ticks every round for
        # its whole duration and belongs to StatusManager. Neither can express
        # "stand for N rounds and land M strikes in that time". Kept for
        # authored periodic zones; Lightning Purifier now uses a Domain.
        self.zones: list[dict] = []

        # ── Compiled rules cache: blade name -> list[(rule_id, rule)] ────────
        self._compiled: dict[str, list[tuple[int, dict]]] = {}

        # ── External-compat attrs — SHARE StatusManager's dicts so snapshots,
        #    embeds and attack_manager all see one source of truth ────────────
        self.guaranteed_crit_turns = self.st.guaranteed_crit_turns
        self.special_boost_flat    = self.st.special_boost_flat
        # Cumulative percentage Special amp, grown by the `special_amp_stack`
        # op and read by AttackManager._resolve_special. Lives on the engine
        # rather than StatusManager because it is not a timed buff — it holds
        # for the whole battle and never ticks down.
        self.special_amp_stack: dict[str, float] = {}
        # [key, amount, rounds_left] for dmg_amp grants that expire. Swept by
        # tick_dmg_amps() at end of round.
        self.timed_dmg_amps: list[list] = []
        # [key, pct, rounds_left, ab_name] for temporary stamina_cost_increase grants.
        self.timed_stamina_cost_increases: list[list] = []
        # key -> rounds during which this attacker's hits cannot be dodged.
        # Ticked down alongside the other durations at end of round.
        self.undodgeable_turns: dict[str, int] = {}
        # key -> [multiplier, rounds_left] while an `ability_amp` window is
        # open. It scales ONLY ops and passives that opt in with
        # `"ampable": true`, so a blade's Special can amplify its own kit
        # without silently amplifying anything else the player happens to
        # carry. Swept by tick_dmg_amps() with the rest.
        self.ability_amp: dict[str, list] = {}
        # key -> [percent, rounds_left]. Opened by `reflect_pct_turns` and
        # consumed in _fire_defensive on whatever hit actually lands.
        self.reflect_windows: dict[str, list] = {}
        # [pct, turns] — a timed MITIGATION window, the defensive twin of
        # reflect_windows above. Swept by tick_dmg_amps() with the rest.
        self.resist_windows: dict[str, list] = {}
        # Timed `set_mode` grants — a transform that reverts itself. Each entry
        # is {key, mode, turns, revert_to, on_expire, ab_name}. Swept by
        # tick_extras() at end of round; `on_expire` is a normal `do` list run
        # through _run_ops when the timer reaches 0, so "what happens when the
        # transform ends" uses the exact same ops as any other rule instead of
        # needing its own vocabulary.
        self.timed_modes: list[dict] = []
        # (key, name) -> rounds remaining. A generic "fires on an event, but
        # not more than once every N turns" gate for abilities that describe
        # themselves as having a cooldown — beys have no player-activated
        # ability slot the way the Special move is, so a "cooldown" can only
        # ever mean "this automatic trigger skips itself while on cooldown".
        # Ticked down alongside timed_modes.
        self.cooldowns: dict[tuple[str, str], int] = {}
        self.post_rebirth_reflect  = self.st.post_rebirth_reflect
        self.demon_mode_atk_stacks = self.st.demon_mode_atk_stacks
        self.ability_2_disabled    = self.st.ability_2_disabled
        # HUD-tag compat (session.py battle panel reads these off the engine)
        self.rage_stacks           = self.st.rage_stacks
        self.solar_flare_ready     = self.st.solar_flare_ready
        self.revival_used          = self.st.revival_used
        self.dead_armor_triggered  = self.st.dead_armor_triggered
        self.attack_streak         = self.st.attack_streak
        self.limit_break_bonus     = self.st.limit_break_bonus
        self.stamina_steal_bonus   = self.st.stamina_steal_bonus
        self.deflect_active        = self.st.deflect_active
        self.shatter_stacks        = self.st.shatter_stacks
        self.demon_mode_active     = self.st.demon_mode_active
        self.soul_hunt_streak      = self.st.soul_hunt_streak

    def _ensure_state(self) -> None:
        """Ensure all internal collections and caches exist.

        Sim harnesses and test stubs frequently construct AbilityEngine via
        __new__ without calling __init__. This lazy initialization prevents
        AttributeErrors across every dispatch path.
        """
        for attr, default_factory in (
            ("counters", dict),
            ("once_fired", set),
            ("modes", dict),
            ("primed_bonus", dict),
            ("primed_hit_bonus", dict),
            ("primed_crit", dict),
            ("revive_pool", dict),
            ("revive_pool_pct", dict),
            ("special_pierce_pct", dict),
            ("special_guaranteed_crit", dict),
            ("attack_guaranteed_crit", dict),
            ("recoil_flat_mod", dict),
            ("lifesteal_pct", dict),
            ("regen_per_turn", dict),
            ("hp_regen_per_turn", dict),
            ("pending_critical_rewards", dict),
            ("pending_lifesteal_hits", dict),
            ("pending_landed_hits", dict),
            ("partial_true_attack", dict),
            ("staged_landed_ops", dict),
            ("pending_hit_once", set),
            ("projected_hit_counters", dict),
            ("hit_counter_before", dict),
            ("staged_reflections", dict),
            ("pending_reflection_hits", dict),
            ("heal_per_drain", dict),
            ("crit_chance_bonus", dict),
            ("crit_damage_mult", dict),
            ("extra_special_hits", dict),
            ("debuff_immune", dict),
            ("ward_cfg", dict),
            ("ward_turns", dict),
            ("zones", list),
            ("_compiled", dict),
            ("special_amp_stack", dict),
            ("timed_dmg_amps", list),
            ("timed_stamina_cost_increases", list),
            ("undodgeable_turns", dict),
            ("ability_amp", dict),
            ("reflect_windows", dict),
            ("resist_windows", dict),
            ("timed_modes", list),
            ("cooldowns", dict),
            ("ability_2_disabled", dict),
            ("eclipse_phase", dict),
            ("eclipse_sealed", dict),
            ("chain_crit_active", dict),
            ("obsession_stacks", dict),
            ("obsession_timer", dict),
            ("unleash_hound_active", dict),
            ("clone_duration", dict),
        ):
            if not hasattr(self, attr):
                setattr(self, attr, default_factory())
        if not hasattr(self, "session"):
            self.session = None
        if not hasattr(self, "st"):
            self.st = getattr(self.session, "status", None) if self.session else None
        if not hasattr(self, "dranzer"):
            from cogs.battle.dranzer import DranzerRuntime
            self.dranzer = DranzerRuntime(self.session)
        if not hasattr(self, "draciel"):
            from cogs.battle.draciel import DracielRuntime
            self.draciel = DracielRuntime(self.session)
        if not hasattr(self, "genetic"):
            self.genetic = GeneticEngine(self)
        self.genetic.ensure_state()

    # =========================================================================
    #  Rule compilation
    # =========================================================================

    def _get_abilities(self, blade: dict, key: str = "") -> list[dict]:
        """All ability dicts of a blade (respecting disabled flags)."""
        self._ensure_state()
        if blade.get("custom"):
            from utils.custom_bey import balanced_definition
            blade = balanced_definition(blade)
        abs_ = blade.get("abilities") or []
        if key and self.ability_2_disabled.get(key) and len(abs_) > 1:
            return [abs_[0]] + list(abs_[2:])
        return list(abs_)

    def _rules_for(self, blade: dict, key: str = "") -> list[tuple[int, dict]]:
        """Compiled (rule_id, rule) list for a blade — cached per blade form.

        The cache key carries the active mode, not just the name. A two-form
        blade whose modes have DIFFERENT ability lists is one blade with one
        name, so a name-only key would let whichever form compiled first serve
        both — and both players in a mirror match can be holding the same
        blade in opposite forms.
        """
        self._ensure_state()
        name = blade.get("name", "?")
        if blade.get("custom"):
            # Same-named player designs must compile their own preset rules.
            signature = repr((blade.get("abilities"), blade.get("custom_meta")))
            name += "#custom:" + hashlib.sha256(signature.encode()).hexdigest()
        mode = blade.get("active_spin_mode")
        if mode:
            name = f"{name}#{mode}"
        if name not in self._compiled:
            if blade.get("custom"):
                from utils.custom_bey import balanced_definition
                blade = balanced_definition(blade)
            rules: list[dict] = []
            # `_ab_index` was never written by either path, so the
            # ability_2_disabled filter below matched nothing and the whole
            # "disable the enemy's 2nd ability" mechanic was inert. Tag each
            # rule with the index of the ability it came from, and give
            # rules-form abilities the `_name` that legacy_convert already
            # supplies so their log lines name the ability, not the blade.
            for _i, ab in enumerate(blade.get("abilities") or []):
                if not isinstance(ab, dict):
                    continue
                if isinstance(ab.get("rules"), list):
                    _src = [dict(r) for r in ab["rules"] if isinstance(r, dict)]
                    for _r in _src:
                        _r.setdefault("_name", ab.get("name", name))
                else:                       # legacy flat-field ability
                    _src = legacy_convert(ab)
                for _r in _src:
                    _r["_ab_index"] = _i
                rules.extend(_src)
            for rid, rule in enumerate(rules):
                if rule.get('cooldown'):
                    rule['_cooldown_name'] = f'rule:{name}:{rid}'
            self._compiled[name] = list(enumerate(rules))
        out = self._compiled[name]
        if key and (corruption.is_legacy(self.session, key) and corruption.is_corrupted(self.session, key)):
            out = [(i, r) for i, r in out if r.get("_name") != "Spriggan Layer"]
        # honour ability_2 disable for rule sets too (rules tagged with _ab_index)
        if key and self.ability_2_disabled.get(key):
            # These opt-in on_special operations author the Special itself;
            # their storage inside ability 2 does not make them that ability.
            out = [(i, r) for i, r in out if r.get("_ab_index") != 1 or (
                r.get("when") == "on_special" and r.get("do") and
                all(op.get("op") == "burst_finisher" for op in r["do"]))]
        if key:
            out = out + self._avatar_rules_for(key)
        return out

    # Avatar rule ids start here so they can never collide with a blade's.
    # `rid` keys per-rule battle state — `once_fired`, and the counters an
    # ability builds — so two rules sharing an id would let one consume the
    # other's stacks. No blade has anything near this many rules.
    AVATAR_RID_BASE = 10_000

    def _avatar_rules_for(self, key: str) -> list[tuple[int, dict]]:
        """Compiled rules from the avatar this side is wearing.

        Avatar SKILLS are written in the same DSL blades use, so they reach the
        battle through the same triggers rather than through a second engine.
        Which skills are live is not decided here:

          * a player spends energy on ONE slot, and `session.skill_commit`
            records which — only that slot's rules compile;
          * a League opponent has no energy pool, so all three of its skills
            are live at once.

        Cached per (avatar id, slot) exactly as blade rules cache per form.
        Swallows everything: a malformed card must not stop a battle.
        """
        session = getattr(self, "session", None)
        if not session:
            return []
        og = getattr(session, "original_generation", None)
        if og and og.debuffs.get((key, "skill_seal"), 0) >= getattr(session, "round", 1):
            return []
        try:
            card = (getattr(session, "avatar_cards", None) or {}).get(key)
            if not card:
                return []
            skills = card.get("skills") or []
            if not skills:
                return []
            slot = (getattr(session, "avatar_skill_slots", None)
                    or {}).get(key)
            cache_key = f"@avatar:{card.get('id', '?')}#{slot}#{card.get('_skill_levels', [])}"
            if cache_key not in self._compiled:
                live = skills if slot is None else [
                    skills[slot - 1]] if 1 <= slot <= len(skills) else []
                rules: list[dict] = []
                for _i, sk in enumerate(live):
                    for _r in (sk.get("rules") or []):
                        if not isinstance(_r, dict):
                            continue
                        _r = dict(_r)
                        _r.setdefault("_name", sk.get("name", card.get("name")))
                        # Deliberately NOT `_ab_index`: "disable the enemy's
                        # 2nd ability" is about the blade's abilities, and an
                        # avatar skill is not one of them.
                        _r["_avatar"] = True
                        rules.append(_r)
                self._compiled[cache_key] = [
                    (self.AVATAR_RID_BASE + i, r) for i, r in enumerate(rules)]
            return self._compiled[cache_key]
        except Exception:                                # noqa: BLE001
            return []

    # =========================================================================
    #  Condition evaluation
    # =========================================================================

    def _debuff_blocked(self, key: str, ab_name: str,
                        logs: list[str]) -> bool:
        """Does a debuff aimed at `key` land, or is it turned away?

        One answer for both mechanisms, because there were three separate
        `if self.debuff_immune.get(okey)` checks and a fourth kind of
        protection would otherwise have had to be added to each of them —
        which is exactly how one debuff path ends up honouring a ward the
        other two ignore.
        """
        from cogs.battle.unknown_org import active as divine_immune
        if divine_immune(self.session, key):
            logs.append("🌑 **Divine Immunity** — effect rejected!")
            return True
        if purification.active(self.session, key):
            return False  # Domain replaces Horn immunity with half-strength debuffs.
        if self.debuff_immune.get(key):
            logs.append(f"🛡️ **{ab_name}** — enemy is immune to debuffs!")
            return True

        # getattr, not attribute access: several sim harnesses build the engine
        # with __new__ and set only the attributes they know about, and this
        # runs on EVERY debuff in the game. tick_extras already reads
        # `cooldowns` and `timed_modes` this way for the same reason.
        cfg = getattr(self, "ward_cfg", {}).get(key)
        if not cfg:
            return False

        left = int(getattr(self, "ward_turns", {}).get(key, 0))
        if left > 0:
            # Already under cover. Blocked, but NOT a fresh activation — the
            # payout is per activation, so a wall of debuffs inside one window
            # cannot farm the resource it charges.
            logs.append(f"✨ **{cfg['name']}** — purified! "
                        f"(protected for {left} more round"
                        f"{'s' if left != 1 else ''})")
            return True

        # Dormant, so this debuff is the one that wakes it.
        self.ward_turns[key] = int(cfg.get("turns", 2))
        logs.append(f"✨ **{cfg['name']}** — the debuff is purified! "
                    f"Protection for {self.ward_turns[key]} rounds.")
        counter = cfg.get("counter")
        if counter:
            amount = int(cfg.get("amount", 0))
            cap = cfg.get("max")
            cur = int(self.counters.get((key, counter), 0))
            new_c = cur + amount
            if cap is not None:
                new_c = min(int(cap), new_c)
            self.counters[(key, counter)] = new_c
            if new_c != cur:
                suffix = f"/{int(cap)}" if cap is not None else ""
                logs.append(f"{cfg.get('emoji', '⚡')} **{cfg['name']}** — "
                            f"{cfg.get('label', counter)} +{new_c - cur} "
                            f"({new_c}{suffix})!")
        return True

    def _hp_pct(self, key: str) -> float:
        try:
            max_hp = (getattr(self.session, "max_hp_per_player", None) or {}).get(key) or getattr(self.session, "max_hp", None) or 1
            cur = (getattr(self.session, "hp", None) or {}).get(key, 0)
            return max(0.0, min(1.0, cur / max_hp))
        except Exception:
            return 1.0

    def _stamina_pct(self, key: str) -> float:
        try:
            sm  = self.session.stamina_manager
            cur = sm.stamina.get(key, 0)
            mx  = getattr(sm, "max_stamina", {}).get(key, 100) or 100
            return max(0.0, min(1.0, cur / mx))
        except Exception:
            return 1.0

    def _stability_pct(self, key: str) -> float:
        """Stability as a fraction of this blade's own starting bar.

        Defence types start at 150 and everyone else at 100, so an absolute
        threshold would mean two different things depending on who is holding
        it. Missing manager reads as full, which fails an `above` gate closed
        only if the caller asked for more than 1.0.
        """
        try:
            sm = self.session.stability_manager
            # Delegate: StabilityManager.pct is the one definition of this
            # fraction, so the engine's conditions and the damage gradient
            # cannot disagree about what "below 30% stability" means. The
            # fallback keeps older/stub managers working.
            pct = getattr(sm, "pct", None)
            if callable(pct):
                return max(0.0, min(1.0, float(pct(key))))
            cur = sm.stability.get(key, 0)
            mx = (getattr(sm, "max", {}) or {}).get(key) or 100
            return max(0.0, min(1.0, cur / mx))
        except Exception:                                # noqa: BLE001
            return 1.0

    def _gauge(self, key: str) -> float:
        try:
            return float(self.session.stamina_manager.gauge.get(key, 0.0))
        except Exception:                                # noqa: BLE001
            return 0.0

    def _move_tally(self, key: str) -> dict:
        """How many times this side has played each move so far.

        `BattleSession` records it — see `move_counts` there. Absent (an older
        session, a harness) it reads empty, which fails every gate built on it
        closed rather than making one fire for free.
        """
        return (getattr(self.session, "move_counts", None) or {}).get(key, {})

    def _check(self, cond: dict, key: str, okey: str, move: str, matchup: str) -> bool:
        c = cond.get("cond")
        v = cond.get("value")
        # `_hp_pct` returns a FRACTION (0.0-1.0) despite these names, and the
        # roster authors them as fractions (0.5, 0.4286). Writing the obvious
        # `40` for "below 40%" therefore asked "is my HP below 4000%" — always
        # true, so the ability fired at full health and read as simply broken.
        # Nothing errored and nothing logged. Values above 1 are meaningless as
        # a fraction, so they can only have been meant as a percentage.
        if c in ("hp_below_pct", "hp_above_pct",
                 "enemy_hp_below_pct", "enemy_hp_above_pct"):
            cut = float(v)
            if cut > 1:
                cut /= 100.0
            pct = self._hp_pct(key if c.startswith("hp_") else okey)
            return pct < cut if "below" in c else pct >= cut
        if c == "move_is":             return move == v
        if c == "my_move_is":
            # THIS side's own choice this round, not the phase's move.
            #
            # `move_is` reads whatever move the current phase is resolving,
            # and `_fire_defensive` passes the ATTACKER's move — so a defender
            # rule guarded by `move_is: defense` asks "did my opponent press
            # Defense", which is not a question any defensive ability wants
            # answered. "I chose Defense, so soften what lands on me" had no
            # way to be expressed at all: the reduction has to happen during
            # the attacker's phase, which is exactly the phase where `move`
            # stops meaning ours.
            #
            # Falls back to the phase move when the session has no `moves`
            # table, so the older harnesses keep working.
            mine = getattr(self.session, "moves", None)
            if not isinstance(mine, dict):
                return move == v
            return mine.get(key) == v
        if c == "incoming_move_is":
            # The same read as `move_is`, named for the defender's phase.
            #
            # `_fire_defensive` passes the ATTACKER'S move as `move`, so a rule
            # under `on_take_damage` guarded by `move_is: attack` is correct
            # and reads like it means the opposite. A counter gated on the
            # wrong one of those does not fail loudly — it fires on every hit
            # of a sixteen-hit Special instead of once, which is a very
            # different ability from the one written down.
            return move == v
        if c == "move_in":
            return move in [str(x) for x in (v if isinstance(v, list) else [v])]
        if c == "enemy_move_is":
            # Fails CLOSED when the enemy's move is unknown. The old fallback
            # returned True, which made the condition inert — an ability gated
            # on "the enemy is defending" fired against every move — and it was
            # invisible because BattleSession never set last_moves at all, so
            # the guard was hit on every single evaluation.
            return getattr(self.session, "last_moves", {}).get(okey) == v
        if c in ("bey_level_at_least", "bey_level_below"):
            # The wielder's BEY level, so an ability can awaken at level 100.
            # session.bey_levels is written by BattleSession from the same
            # utils.bey_levels lookup effective_blade uses. Absent (an older
            # session, a harness) it reads as level 1, which means an
            # "at_least" gate fails closed and a "below" gate passes — the
            # un-awakened form, which is the safe default.
            try:
                lvl = int((getattr(self.session, "bey_levels", {}) or {})
                          .get(key, 1) or 1)
            except (TypeError, ValueError):
                lvl = 1
            try:
                threshold = int(v)
            except (TypeError, ValueError):
                return False
            return lvl >= threshold if c == "bey_level_at_least" else lvl < threshold
        if c == "round_at_least":
            # How far into the fight we are. There was no way to express "after
            # five rounds" at all — every existing gate reads HP, stamina, a
            # counter or a move, none of which is time. Reads the session's own
            # round counter and fails CLOSED (round 0) when it is absent, so a
            # harness without one cannot accidentally satisfy the condition.
            try:
                return int(getattr(self.session, "round", 0) or 0) >= int(v)
            except (TypeError, ValueError):
                return False
        if c == "round_below":
            try:
                return int(getattr(self.session, "round", 0) or 0) < int(v)
            except (TypeError, ValueError):
                return False
        if c == "round_multiple_of":
            try:
                r = int(getattr(self.session, "round", 0) or 0)
                return r > 0 and (r % int(v) == 0)
            except (TypeError, ValueError):
                return False
        if c == "not_sealed":
            sname = str(v or cond.get("name", "eclipse_flight"))
            return not self.eclipse_sealed.get(sname, False) and not self.eclipse_sealed.get((key, sname), False)
        if c == "is_eclipse_phase":
            return bool(self.eclipse_phase.get(key, False))
        if c == "matchup_is":          return matchup == v
        if c == "mode_is":             return self.modes.get(key) == v
        if c == "mode_is_not":         return self.modes.get(key) != v
        if c == "state_active":
            sname = str(v or cond.get("name", "")).strip().lower()
            if sname == "unleash_hound":
                return bool(self.unleash_hound_active.get(key, False))
            if sname == "eclipse_phase":
                return bool(self.eclipse_phase.get(key, False))
            return self.modes.get(key) == sname
        if c == "counter_at_least":
            return self.counters.get((key, cond.get("name", "")), 0) >= int(v)
        if c == "counter_below":
            return self.counters.get((key, cond.get("name", "")), 0) < int(v)
        if c == "enemy_debuffed_stat":
            # Is the ENEMY currently carrying an active negative buff on this
            # stat? Reuses StatusManager's own buff ledger rather than a new
            # tracked flag, so "is my bind still up" reads the same state the
            # bind itself actually wrote — a separate flag could drift from
            # whether the debuff was cleansed, resisted, or simply expired.
            stat = cond.get("stat", "attack")
            return self.st.get_buff_bonus(okey, stat) < 0
        if c in ("not_on_cooldown", "on_cooldown"):
            active = self.cooldowns.get((key, cond.get("name", "")), 0) > 0
            return active if c == "on_cooldown" else not active
        if c in ("stamina_below_pct", "stamina_above_pct",
                 "enemy_stamina_below_pct", "enemy_stamina_above_pct"):
            try:
                cut = float(v)
                if cut > 1:
                    cut /= 100.0
                target_key = okey if c.startswith("enemy_") else key
                pct = self._stamina_pct(target_key)
                return pct < cut if "below" in c else pct >= cut
            except Exception:
                return False
        if c in ("stamina_below", "enemy_stamina_below",
                 "stamina_at_least", "enemy_stamina_at_least"):
            # Absolute stamina threshold
            try:
                sm = self.session.stamina_manager
                target_key = okey if c.startswith("enemy_") else key
                cur = sm.stamina.get(target_key, 0)
                val = float(v)
                return cur < val if "below" in c else cur >= val
            except Exception:
                return False
        blades = getattr(self.session, "blades", {}) or {}
        if c == "enemy_spin_is":
            # spin_direction was display-only until now. Same-spin contact
            # behaves nothing like opposite-spin contact, so abilities built
            # around rotation need to read it.
            _sp = str((blades.get(okey) or {}).get(
                "spin_direction", "Right")).strip().lower()
            return _sp == str(v).strip().lower()
        if c == "my_spin_is":
            _sp = str((blades.get(key) or {}).get(
                "spin_direction", "Right")).strip().lower()
            return _sp == str(v).strip().lower()
        if c in ("opposite_spin", "same_spin"):
            # "Are we turning against each other?" cannot be written with
            # my_spin_is + enemy_spin_is, because the `if` list is ANDed and
            # this needs an OR — right-vs-left OR left-vs-right. Written as
            # rule pairs it is four rules per ability and easy to get half
            # right, so it is one condition instead.
            #
            # A Dual blade counts as neither: it has no fixed rotation until a
            # spin mode is chosen, and `utils.spin_mode` resolves it to a real
            # direction before the session ever sees it.
            mine = str((blades.get(key) or {}).get(
                "spin_direction", "Right")).strip().lower()
            theirs = str((blades.get(okey) or {}).get(
                "spin_direction", "Right")).strip().lower()
            if mine not in ("left", "right") or theirs not in ("left", "right"):
                return False
            return (mine != theirs) if c == "opposite_spin" else (mine == theirs)
        if c == "enemy_type_not_in":
            _et = str((blades.get(okey) or {}).get("type", "")).lower()
            return _et not in [str(x).lower()
                               for x in (v if isinstance(v, list) else [v])]
        if c == "enemy_type_is":
            return (blades.get(okey, {}).get("type", "")).lower() == str(v).lower()
        if c == "my_type_is":
            return (blades.get(key, {}).get("type", "")).lower() == str(v).lower()
        if c == "is_boss":
            foe = (getattr(self.session, "blades", {}) or {}).get(okey, {})
            return bool(
                getattr(self.session, "is_boss", False)
                or foe.get("is_boss", False)
                or foe.get("boss_only", False)
                or bool(foe.get("boss_source"))
                or foe.get("rarity") == "Boss"
                or "boss" in foe.get("name", "").lower()
            )
        if c in ("stability_above_pct", "stability_below_pct",
                 "enemy_stability_below_pct", "enemy_stability_above_pct"):
            # Normalize percentage values (> 1 becomes fraction)
            try:
                cut = float(v)
                if cut > 1:
                    cut /= 100.0
                target_key = okey if c.startswith("enemy_") else key
                pct = self._stability_pct(target_key)
                return pct < cut if "below" in c else pct >= cut
            except Exception:
                return False
        if c in ("gauge_at_least", "gauge_below"):
            # The Special gauge, absolute. `SPECIAL_GAUGE_MAX` is the charged
            # value, so "when Special is charged" is written as that number
            # rather than a fraction nobody would recognise.
            try:
                cur = self._gauge(key)
                val = float(v)
                return cur >= val if c == "gauge_at_least" else cur < val
            except (TypeError, ValueError):
                return False
        if c == "move_variety_at_least":
            # How many DISTINCT moves this side has played. "Winning different
            # action types" is a breadth condition, not a count of wins, and
            # there was no way to express breadth at all.
            try:
                return len([m for m, n in self._move_tally(key).items() if n]) \
                    >= int(v)
            except (TypeError, ValueError):
                return False
        if c == "enemy_most_used_move_is":
            # Reads the opponent's habit, for abilities that adapt to it. Ties
            # and an empty tally both fail closed — adapting to nothing is not
            # adapting.
            tally = self._move_tally(okey)
            if not tally:
                return False
            top = max(tally.values())
            leaders = [m for m, n in tally.items() if n == top]
            return len(leaders) == 1 and leaders[0] == v
        if c == "behind_on_points":
            # Story Mode only. `BattleSession.victory_points` is (mine, theirs)
            # for the side this session belongs to, set by the League match and
            # None in every PvP battle — so a rule built on this is simply
            # inert outside the League rather than wrong inside it.
            vp = getattr(self.session, "victory_points", None) or {}
            try:
                mine, theirs = int(vp.get(key, 0)), int(vp.get(okey, 0))
            except (AttributeError, TypeError, ValueError):
                return False
            return mine < theirs
        return False  # unknown condition blocks (fail-closed: a typo'd cond
                      # should never make an ability fire unconditionally)

    def _rule_fires(self, rid: int, rule: dict, when: str, key: str, okey: str,
                    move: str, matchup: str) -> bool:
        rule_when = _TRIGGER_ALIASES.get(rule.get("when"), rule.get("when"))
        want_when = _TRIGGER_ALIASES.get(when, when)
        if rule_when != want_when:
            return False
        # Direct dispatch (round boundaries, Charge and defender reactions)
        # bypasses apply()'s offensive silence gate. Check the rule owner here
        # before rolling chance or consuming once-per-battle state. Setup must
        # still initialize the kit; existing buffs/windows keep their duration.
        silenced = getattr(getattr(self, "st", None), "is_silenced", None)
        if when != "setup" and callable(silenced) and silenced(key):
            return False
        if rule.get("once") == "battle" and ((key, rid) in self.once_fired or (key, rid) in self.pending_hit_once):
            return False
        cooldown_name = rule.get('_cooldown_name')
        if cooldown_name and self.cooldowns.get((key, cooldown_name), 0) > 0:
            return False
        # threshold triggers: if the rule has no own conditions, enforce defaults
        thr = _THRESHOLD_DEFAULTS.get(when)
        if thr and not rule.get("if"):
            res, side, cut = thr
            pct = self._hp_pct(key) if res == "hp" else self._stamina_pct(key)
            if side == "below" and not pct < cut:
                return False
            if side == "above" and not pct >= cut:
                return False
        for cond in rule.get("if") or []:
            if not isinstance(cond, dict) or not self._check(cond, key, okey, move, matchup):
                return False
        ch = rule.get("chance")
        if ch is not None and random.random() >= float(ch):
            return False
        if rule.get("once") == "battle":
            self.once_fired.add((key, rid))
        if cooldown_name:
            self.cooldowns[(key, cooldown_name)] = int(rule['cooldown'])
        return True

    # =========================================================================
    #  Effect ops  —  each op mutates state and/or adjusts (dmg_dealt, dmg_taken)
    # =========================================================================

    def _heal(self, key: str, amount: int, logs: list[str], label: str) -> None:
        amount = purification.heal_amount(self.session, key, amount)
        if amount <= 0:
            return
        max_hp = self.session.max_hp_per_player.get(key) or self.session.max_hp
        before = self.session.hp.get(key, 0)
        from cogs.battle.combat_rules import recover_hp
        self.session.hp[key], gained = recover_hp(before, max_hp, amount)
        if gained > 0:
            logs.append(f"💚 **{label}** — healed **{gained}** HP!")

    def commit_lifesteal(self, key: str, actual: float, logs: list[str]) -> None:
        """Heal from committed hit damage, bounded by actual HP removed."""
        remaining = max(0, actual)
        healing = 0.0
        for damage, pct in self.pending_lifesteal_hits.pop(key, []):
            landed = min(remaining, damage)
            healing += landed * pct / 100
            remaining -= landed
        if healing > 0:
            self._heal(key, math.ceil(healing), logs, 'Lifesteal')

    def commit_landed_effects(self, key: str, actual: float, logs: list[str]) -> None:
        """Successful-hit rewards follow shields, dodge and overkill bounds."""
        remaining = max(0, actual)
        for damage, jobs in self.pending_landed_hits.pop(key, []):
            landed = min(remaining, damage)
            remaining -= landed
            if landed <= 0:
                continue
            if (getattr(self.session, 'defer_landed_hit_effects', False)
                    and (getattr(self.session, 'moves', {}) or {}).get(key) in (MOVE_ATTACK, MOVE_SPECIAL)):
                self.session.stamina_manager.add_gauge(self._other_key(key), 'dmg_taken')
            for rule, name, other, blade, move, matchup in jobs:
                if '_landed_once' in rule:
                    self.once_fired.add((key, rule['_landed_once']))
                if rule.get('_avatar'):
                    purification.mark(self.session, key, ('skill', name), logs)
                self._run_ops(rule, name, key, other, move, landed, 0, logs, matchup)
        self.pending_hit_once = {token for token in self.pending_hit_once if token[0] != key}
        self.projected_hit_counters.pop(key, None)
        self.hit_counter_before.pop(key, None)

    def commit_damage_dealt(self, key: str, other: str, blade: dict, move: str,
                            matchup: str, actual: int, logs: list[str]) -> None:
        """Fire post-commit damage-dealt rules using actual HP damage dealt."""
        if actual <= 0 or (getattr(self.session, "hp", None) or {}).get(key, 0) <= 0:
            return
        self._fire("on_damage_dealt", key, other, blade, move, matchup, actual, 0, logs)

    def commit_damage_received(self, key: str, other: str, blade: dict, move: str,
                               matchup: str, actual: int, logs: list[str]) -> None:
        """Fire defender rules once per committed enemy move, not per projection.

        Amount has passed evasion, shields, resistance and the actual HP cap.
        Existing rule gates still enforce ability disable and silence.
        """
        if actual <= 0 or (getattr(self.session, "hp", None) or {}).get(key, 0) <= 0:
            return
        self._fire("on_damage_received", key, other, blade, move, matchup, actual, 0, logs)

    def _apply_self_recoil(self, key: str, raw_amount: int) -> int:
        """Apply flat recoil adjustments and deduct bounded self-recoil HP."""
        if raw_amount <= 0 or (getattr(self.session, "hp", None) or {}).get(key, 0) <= 0:
            return 0
        adj = int((getattr(self, "recoil_flat_mod", None) or {}).get(key, 0))
        amt = max(0, int(raw_amount) + adj)
        if amt <= 0:
            return 0
        from cogs.battle.combat_rules import commit_hp_damage
        return commit_hp_damage(self.session, key, amt)

    def commit_reflections(self, key, actual, logs):
        hits = self.pending_reflection_hits.pop(key, [])
        engine = getattr(self.session, 'type_gimmicks', None)
        if engine and engine.returns_damage(key, self._other_key(key),
                                           (getattr(self.session, 'moves', {}) or {}).get(key)):
            return  # Exact Kinetic return replaces other returned damage.
        remaining = max(0, actual)
        for damage, entries in hits:
            landed = min(remaining, damage)
            remaining -= landed
            if landed <= 0:
                continue
            for kind, value, label in entries:
                amount = math.ceil(landed * value / 100) if kind == 'reflect_pct' else int(value)
                from cogs.battle import unknown_rules
                amount = unknown_rules.outgoing(self.session, self._other_key(key), amount)
                reflected = self.dranzer.terminal(key, amount, logs)
                if reflected > 0:
                    logs.append(f'🪞 **{label}** — reflected **{reflected} actual HP damage**!')

    def amp_mult(self, key: str) -> float:
        """The live `ability_amp` multiplier for this player, or 1.0.

        Read by `_run_ops` for opt-in ops and by the two passive readers
        (partial pierce, counter bonus) so one window scales the whole kit
        rather than only the parts that happen to run through an op.

        **Dormant on the round it is granted.** A Special that grants an amp
        fires its `on_special` rule on the FIRST hit, so without this the
        remaining hits of that same Special are already amplified — the move
        pays its own reward, and "+X for the next N turns" quietly becomes
        "+X right now as well". The granting round is recorded and skipped.
        """
        entry = (getattr(self, "ability_amp", None) or {}).get(key)
        try:
            if not entry or entry[1] <= 0:
                return 1.0
            if len(entry) > 2 and entry[2] == int(
                    getattr(self.session, "round", 0) or 0):
                return 1.0
            return float(entry[0])
        except (TypeError, ValueError, IndexError):      # noqa: BLE001
            return 1.0

    def _amped(self, key: str, op: dict, val):
        """Scale an op's value if it opted in AND a window is open.

        Opt-in rather than a name whitelist: the blade that grants the amp is
        the blade that decides what doubles, so an amp can never reach across
        into an unrelated ability the same player is carrying.
        """
        if not op.get("ampable"):
            return val
        mult = self.amp_mult(key)
        if mult == 1.0:
            return val
        try:
            return type(val)(val * mult) if isinstance(val, int) else val * mult
        except (TypeError, ValueError):                  # noqa: BLE001
            return val

    def _special_true_damage(self, rule, move, key, damage, logs):
        from cogs.battle import unknown_rules
        damage = unknown_rules.outgoing(self.session, key, damage)
        # Only damage authored on the owner's Special is amplified here.
        # Counters/DoTs remain independent; flat and full-ATK riders belong to
        # the returned Special hit and must not be paid again per direct op.
        if move == MOVE_SPECIAL and rule.get('when') == 'on_special':
            avatar = (getattr(self.session, 'avatar_bonuses', {}) or {}).get(key)
            percent = float(getattr(avatar, 'special_move_percent', 0))
            boosted = int(round(damage * (1 + percent)))
            if boosted != damage:
                logs.append(f"🌟 **Avatar** — Special true damage {damage} → {boosted}!")
            return boosted
        return damage

    def _bounded_shield(self, key: str, amount: int, op: dict) -> int:
        """Optional authored cap; existing shield operations remain unchanged."""
        if "cap_max_hp_pct" not in op:
            return amount
        maximum = self.session.max_hp_per_player.get(key) or self.session.max_hp or 0
        cap = math.floor(maximum * float(op["cap_max_hp_pct"]) / 100)
        return max(0, min(amount, cap - self.st.get_shield(key)))

    def _run_ops(self, rule: dict, ab_name: str, key: str, okey: str,
                 move: str, dmg_dealt: int, dmg_taken: int,
                 logs: list[str], matchup: str = "") -> tuple[int, int]:
        from cogs.battle import unknown_rules
        for op_index, op in enumerate(rule.get("do") or []):
            if not isinstance(op, dict):
                continue
            kind = op.get("op")
            # Per-OP gate, as distinct from the rule-level `if`. One rule often
            # needs half its ops gated and half not — "every hit builds a stack,
            # and the third one knocks the enemy off balance" is one ability,
            # not two — and splitting that across rules puts the gate on the
            # wrong side of a counter that the same rule resets.
            #
            # `legacy_convert` has emitted `_if` on ops since it was written and
            # this loop never read it, so the gate was decorative: the effect
            # fired unconditionally. No blade in the roster relied on it, which
            # is why nothing looked wrong — but the next one to use it would
            # have shipped an ability that ignores its own condition.
            gate = op.get("_if")
            if gate and not all(isinstance(c, dict) and self._check(c, key, okey, move, matchup)
                                for c in gate):
                continue
            if kind == 'burst_mechanic':
                self.burst.register(key, op['effect'], rule.get('_ab_index'))
                continue
            if kind == 'burst_finisher':
                dmg_dealt = self.burst.special(key, okey, op['effect'], dmg_dealt, logs)
                continue
            from cogs.battle.type_gimmicks import GIMMICK_OPS
            if kind in GIMMICK_OPS:
                engine = getattr(self.session, 'type_gimmicks', None)
                if engine is not None:
                    engine.register_op(op, key, okey, f'{ab_name}:{op_index}', logs)
                continue
            if kind in EXTENDED_OPS:
                if not hasattr(self, "extended"):
                    self.extended = ExtendedEffects(self)
                dmg_dealt, dmg_taken = self.extended.execute(
                    op, ab_name, key, okey, move, dmg_dealt, dmg_taken, logs, matchup)
                continue
            if kind in TACTICAL_OPS:
                self.tactical.register(op, key, logs)
                continue
            val  = self._amped(key, op, op.get("value", 0))

            # ── outgoing damage ──────────────────────────────────────────────
            if kind == "bonus_damage":
                dmg_dealt += int(val)
                logs.append(f"⚡ **{ab_name}** — +{int(val)} bonus damage!")
            elif kind == "bonus_damage_pct":
                add = math.ceil(dmg_dealt * float(val) / 100)
                if add > 0:
                    dmg_dealt += add
                    logs.append(f"⚡ **{ab_name}** — +{add} damage ({val}%)!")
            elif kind == "bonus_damage_enemy_hp_pct":
                # Unconditional sibling of `consume_stack_burst_enemy_hp_pct` —
                # the same percent-of-opponent's-CURRENT-hp math, minus the
                # stack-gating that op needs and a plain finisher rider doesn't.
                pct = max(0.0, min(100.0, float(val)))
                add = math.ceil(self.session.hp.get(okey, 0) * pct / 100)
                if add > 0:
                    dmg_dealt += add
                    logs.append(f"☄️ **{ab_name}** — +{add} damage "
                                f"({pct:g}% of enemy's current HP)!")
            elif kind == "damage_boost":
                # Dynamic scaling:  bonus_mult = scale × ratio(based_on)
                based = op.get("based_on", "missing_hp")
                scale = float(op.get("scale", val or 0.5))
                if   based == "missing_hp":      ratio = 1 - self._hp_pct(key)
                elif based == "hp":              ratio = self._hp_pct(key)
                elif based == "enemy_missing_hp": ratio = 1 - self._hp_pct(okey)
                elif based == "missing_stamina": ratio = 1 - self._stamina_pct(key)
                elif based == "stamina":         ratio = self._stamina_pct(key)
                else:                            ratio = 1.0
                add = math.ceil(dmg_dealt * scale * max(0.0, min(1.0, ratio)))
                if add > 0:
                    dmg_dealt += add
                    logs.append(f"📊 **{ab_name}** — +{add} damage "
                                f"(scales with {based.replace('_',' ')})!")
            elif kind == "crit_chance":
                from cogs.battle.azeroth import CONQUEST_NAME, is_veyrath_bey
                if ab_name == CONQUEST_NAME and is_veyrath_bey(self.session, key):
                    # Azeroth now uses dedicated Strike/Hit chances rather
                    # than an additional generic ability critical roll.
                    continue
                p = float(val)
                p = p if p <= 1 else p / 100
                self.crit_chance_bonus[key] = max(self.crit_chance_bonus.get(key, 0.0), p)
            elif kind == "crit_damage":
                m = float(val)
                self.crit_damage_mult[key] = m if m > 1 else 1.5 + m
            elif kind == "true_damage":
                amount = self._special_true_damage(rule, move, key, int(val), logs)
                dranzer = getattr(self, "dranzer", None)
                if dranzer:
                    dranzer.terminal(okey, amount, logs)
                logs.append(f"💥 **{ab_name}** — {amount} TRUE damage!")
            elif kind == "true_damage_stat_pct":
                # Like true_damage, but scaled off the WIELDER'S OWN stat
                # instead of a flat printed number — and, like true_damage,
                # writes session.hp directly rather than returning through
                # dmg_dealt. That directness is the point: a rule that must
                # pay off on a Stamina/Charge round (a delayed proc reacting
                # to the enemy's move, not this side's own) has its dmg_dealt
                # silently discarded for those moves — see
                # attack_manager.py's MOVE_STAMINA/MOVE_CHARGE short-circuit —
                # so a stat-scaled counter that has to land regardless of what
                # this blade played needs a direct write, the same way
                # true_damage already does for a flat number. Stat lookup
                # mirrors bonus_damage_stat above: the effective, levelled
                # stat, not the buffed one.
                try:
                    stat  = op.get("stat", "attack")
                    scale = float(op.get("scale", val if val is not None else 1.0))
                    scale = scale if scale <= 10 else scale / 100
                    eff   = (getattr(self.session, "battle_stats", {}) or {}).get(key)
                    base  = (eff or {}).get(stat)
                    if base is None:
                        base = ((self.session.blades.get(key) or {})
                                .get("stats") or {}).get(stat, 0)
                    amt = max(0, int(round(float(base) * scale)))
                    amt = self._special_true_damage(rule, move, key, amt, logs)
                    if amt > 0:
                        self.dranzer.terminal(okey, amt, logs)
                        logs.append(f"💥 **{ab_name}** — {amt} TRUE damage "
                                    f"({int(scale * 100)}% of {stat.title()})!")
                except Exception:
                    pass
            elif kind == "bonus_special_hits":
                # Extra hit(s) on the next Special. attack_manager reads this
                # off the engine when it resolves MOVE_SPECIAL.
                n = int(op.get("hits", val or 1))
                if n > 0 and self.extra_special_hits.get(key, 0) < n:
                    self.extra_special_hits[key] = n
                    logs.append(f"⚔️ **{ab_name}** — MAX STACKS! "
                                f"Special Move gains {n} extra hit"
                                f"{'s' if n > 1 else ''}!")
            elif kind == "counter_burst":
                # Fire a burst once a counter reaches `at`, then reset the
                # counter so it can charge again. Any permanent buffs already
                # granted by those stacks are deliberately kept.
                cname = op.get("name", "stacks")
                at    = int(op.get("at", 3))
                cur   = self.counters.get((key, cname), 0)
                if at > 0 and cur >= at:
                    dmg = unknown_rules.outgoing(self.session, key, int(op.get("damage", val or 0)))
                    if dmg > 0:
                        self.dranzer.terminal(okey, dmg, logs)
                        logs.append(f"🐉 **{ab_name}** — BURST! {dmg} TRUE damage!")
                    heal = int(op.get("heal", 0))
                    if heal > 0:
                        self._heal(key, heal, logs, ab_name)
                    if op.get("reset", True):
                        self.counters[(key, cname)] = 0
                        logs.append(f"♻️ **{ab_name}** — stacks reset.")
            elif kind == "execute":
                thr = float(op.get("enemy_hp_below_pct", 0.25))
                if self._hp_pct(okey) < thr:
                    damage = unknown_rules.outgoing(self.session, key, int(val))
                    self.dranzer.terminal(okey, damage, logs)
                    logs.append(f"☠️ **{ab_name}** — execute! {damage} TRUE damage!")
            elif kind == "recoil":
                amt = self._apply_self_recoil(key, int(val))
                if amt > 0:
                    logs.append(f"🩸 **{ab_name}** — {amt} recoil damage.")
            elif kind in ("recoil_percent_of_damage", "recoil_pct"):
                pct = float(op.get("percent", op.get("pct", val)) or 0)
                if dmg_dealt > 0 and pct > 0:
                    amt = self._apply_self_recoil(key, math.ceil(dmg_dealt * pct / 100.0))
                    if amt > 0:
                        logs.append(
                            f"🩸 **{ab_name}** — {amt} recoil damage "
                            f"({pct:g}% of {dmg_dealt} dealt)!"
                        )
            elif kind == "modify_recoil_flat":
                delta = int(op.get("value", op.get("amount", 0)) or 0)
                self.recoil_flat_mod[key] = self.recoil_flat_mod.get(key, 0) + delta
                if delta != 0:
                    logs.append(f"🛡️ **{ab_name}** — self-recoil adjusted by {delta:+d}!")
            elif kind == "prime_bonus":
                total = self.primed_bonus.get(key, 0) + int(val)
                self.primed_bonus[key] = min(total, int(op["cap"])) if "cap" in op else total
                logs.append(f"🔆 **{ab_name}** — next Special primed (+{int(val)})!")
            elif kind == "prime_hit_bonus":
                total = self.primed_hit_bonus.get(key, 0) + int(val)
                self.primed_hit_bonus[key] = min(total, int(op["cap"])) if "cap" in op else total
                logs.append(f"🔆 **{ab_name}** — next Attack or Special primed (+{int(val)})!")

            # ── incoming damage / defense ────────────────────────────────────
            elif kind == "reduce_damage_pct":
                cut = math.ceil(dmg_dealt * float(val) / 100)
                dmg_dealt = max(0, dmg_dealt - cut)
                logs.append(f"🛡️ **{ab_name}** — damage reduced by {int(val)}%!")
            elif kind == "reduce_damage_pct_turns":
                # "Take 15% less for 2 turns" — which `reduce_damage_pct`
                # cannot say. That op only touches the hit its own rule is
                # already resolving, so a defensive window would have to be
                # re-declared by a rule that fires on every incoming attack,
                # and a blade cannot know in advance it is about to be hit.
                #
                # Deliberately the mirror of `reflect_pct_turns`: same
                # [pct, turns] shape, same refresh-never-stack rule, same
                # sweep. Two timed windows on one side of the exchange should
                # not be two different mechanisms.
                pct   = float(val or 0)
                turns = int(op.get("turns", 1) or 1)
                if pct > 0 and turns > 0:
                    pct  = min(90.0, pct)      # never total immunity
                    prev = self.resist_windows.get(key)
                    # Refresh, never stack: two overlapping 15% windows
                    # multiplying to 28% is not what "15%" means, and it is
                    # what a player would try first.
                    if prev and prev[0] >= pct:
                        prev[1] = max(int(prev[1]), turns)
                    else:
                        self.resist_windows[key] = [pct, turns]
                    logs.append(f"🛡️ **{ab_name}** — braced: {int(pct)}% less "
                                f"damage for {turns} turn(s)!")
            elif kind == "stacking_resist":
                # Resistance that BUILDS as the blade is hit: "7% per stack, up
                # to 5". `reduce_damage_pct` is a fixed number and
                # `stacking_buff` grants a flat stat, so neither could express
                # this — a stacking resistance had no representation at all.
                #
                # The stack is taken BEFORE the reduction is applied, so the
                # very first impact already resists. An ability that reads
                # "gain resistance on impact" and then does nothing to the
                # impact that granted it is the kind of thing nobody notices
                # for four versions.
                cname = op.get("name", f"{ab_name}_resist")
                mx    = int(op.get("max", 5))
                cur   = min(mx, self.counters.get((key, cname), 0) + 1)
                self.counters[(key, cname)] = cur
                pct   = cur * float(op.get("per_stack", val or 0))
                # A critical is resisted twice: once by the ordinary stack
                # percentage, then again by `crit_per_stack` — which is why the
                # crit flag has to survive as far as the defender's ops.
                if self.last_hit_was_crit and op.get("crit_per_stack"):
                    pct += cur * float(op["crit_per_stack"])
                pct = max(0.0, min(90.0, pct))       # never immunity by stacking
                if pct > 0 and dmg_dealt > 0:
                    cut = math.ceil(dmg_dealt * pct / 100)
                    dmg_dealt = max(0, dmg_dealt - cut)
                    logs.append(f"🛡️ **{ab_name}** — stack {cur}/{mx}, "
                                f"{pct:g}% absorbed ({cut} damage)!")
                else:
                    logs.append(f"🛡️ **{ab_name}** — stack {cur}/{mx}.")
            elif kind == "reduce_damage_flat":
                dmg_dealt = max(0, dmg_dealt - int(val))
                logs.append(f"🛡️ **{ab_name}** — damage reduced by {int(val)}!")
            elif kind == "negate_damage":
                if dmg_dealt > 0:
                    logs.append(f"💨 **{ab_name}** — attack EVADED!")
                dmg_dealt = 0
            elif kind == "reflect_pct":
                eff_val = float(val) * corruption.special_effect_multiplier(self.session, key)
                eff_label = (
                    corruption.CORRUPTED_MOVES[MOVE_SPECIAL]
                    if (corruption.is_legacy(self.session, key) and corruption.is_corrupted(self.session, key)) and ab_name == "Counter Break"
                    else ab_name
                )
                if (getattr(self.session, 'defer_landed_hit_effects', False)
                        and rule.get('when') == 'on_take_damage'):
                    self.staged_reflections.setdefault(okey, []).append((kind, eff_val, eff_label))
                    continue
                ref = math.ceil(dmg_dealt * eff_val / 100)
                if ref > 0:
                    dmg_taken += ref
                    logs.append(f"🪞 **{eff_label}** — reflected {ref} damage!")
            elif kind == "reflect_flat":
                eff_val = int(round(float(val) * corruption.special_effect_multiplier(self.session, key)))
                eff_label = (
                    corruption.CORRUPTED_MOVES[MOVE_SPECIAL]
                    if (corruption.is_legacy(self.session, key) and corruption.is_corrupted(self.session, key)) and ab_name == "Counter Break"
                    else ab_name
                )
                if (getattr(self.session, 'defer_landed_hit_effects', False)
                        and rule.get('when') == 'on_take_damage'):
                    self.staged_reflections.setdefault(okey, []).append((kind, float(eff_val), eff_label))
                    continue
                if dmg_dealt > 0 and eff_val > 0:
                    dmg_taken += eff_val
                    logs.append(f"🪞 **{eff_label}** — reflected {eff_val} damage!")
            elif kind == "shield":
                amount = self._bounded_shield(key, int(val), op)
                self.st.add_shield(key, amount)
                logs.append(f"🛡️ **{ab_name}** — gained a {amount} HP shield!")
            elif kind == "shield_pct":
                # A shield worth a PERCENTAGE rather than a flat number. `shield`
                # takes an int, so a blade asking for "10% of current HP" had to
                # hard-code a number that is right at exactly one HP total — and
                # HP here runs from ~112 at level 1 into four figures at 100.
                base = (self.session.hp.get(key, 0)
                        if op.get("of", "current_hp") == "current_hp"
                        else (self.session.max_hp_per_player.get(key)
                              or self.session.max_hp or 0))
                amount = math.ceil(max(0, base) * float(val) / 100)
                amount = self._bounded_shield(key, amount, op)
                if amount > 0:
                    self.st.add_shield(key, amount)
                    logs.append(f"🛡️ **{ab_name}** — gained a {amount} HP shield "
                                f"({int(float(val))}% of "
                                f"{'current' if op.get('of', 'current_hp') == 'current_hp' else 'max'} HP)!")

            # ── sustain ──────────────────────────────────────────────────────
            elif kind in ("heal", "heal_pct"):
                stamina_trigger = move == MOVE_STAMINA and str(rule.get("when", "")).startswith("on_stamina")
                if stamina_trigger and unknown_rules.stamina_heal_blocked(self.session, key):
                    logs.append(f"🌑 **{unknown_rules.stamina_heal_block_reason(self.session, key)}** prevents Stamina ability healing!")
                    continue
                if kind == "heal_pct":
                    max_hp = self.session.max_hp_per_player.get(key) or self.session.max_hp
                    amount = math.ceil(max_hp * float(val) / 100)
                else:
                    amount = int(val)
                self._heal(key, amount, logs, ab_name)
            elif kind in ("lifesteal_pct", "lifesteal"):
                ls_val = float(op.get("value") or op.get("percent") or op.get("pct") or val)
                self.lifesteal_pct[key] = max(self.lifesteal_pct.get(key, 0.0), ls_val)
            elif kind == "revive":
                self.revive_pool[key] = max(self.revive_pool.get(key, 0), int(val))
            elif kind == "revive_pct":
                # Percentage-of-max-HP sibling of `revive` — same max-merge
                # semantics, resolved against max HP at the moment revival
                # actually fires (not now), so leveling mid-battle can't skew it.
                self.revive_pool_pct[key] = max(
                    self.revive_pool_pct.get(key, 0.0), float(val))
            elif kind == "hp_regen":
                self.hp_regen_per_turn[key] = int(val)
            elif kind == "lose_stability":
                # Wobble. Used by same-spin matchups where the blade can't bite
                # into the opponent and loses its footing instead.
                try:
                    stm = getattr(self.session, "stability_manager", None)
                    amt = int(val)
                    if stm is not None and amt > 0:
                        logs.extend(stm._apply(key, -amt) or [])
                except Exception:
                    pass
            elif kind == "gain_stability":
                # The mirror of `lose_stability`. That op guards on `amt > 0`
                # and negates, so it cannot express a heal at all — a blade
                # that steadies itself as it lands hits had no way to say so.
                try:
                    stm = getattr(self.session, "stability_manager", None)
                    amt = float(val)
                    if stm is not None and amt > 0:
                        logs.extend(stm._apply(key, amt) or [])
                except Exception:                        # noqa: BLE001
                    pass
            elif kind == "reflect_pct_turns":
                pct   = float(val or 0)
                turns = int(op.get("turns", 1) or 1)
                if pct > 0 and turns > 0:
                    prev = self.reflect_windows.get(key)
                    # Refresh, never stack — see ability_amp for the same call.
                    if prev and prev[0] >= pct:
                        prev[1] = max(int(prev[1]), turns)
                    else:
                        self.reflect_windows[key] = [pct, turns]
                    logs.append(f"🪞 **{ab_name}** — counter stance up: "
                                f"{int(pct)}% returned for {turns} turn(s)!")
            elif kind == "ability_amp":
                # Amplify this blade's OWN opted-in ability numbers for N
                # turns. `turns` is required in spirit: an amp with no expiry
                # is a permanent stat line wearing a Special's clothes.
                mult  = float(val or 2.0)
                turns = int(op.get("turns", 0) or 0)
                if turns > 0 and mult > 1.0:
                    now = int(getattr(self.session, "round", 0) or 0)
                    # `turns + 1`, because the granting round is dormant (see
                    # amp_mult) and is then decremented by this round's own
                    # tick — so "5 turns" is five LIVE turns, not four.
                    prev = self.ability_amp.get(key)
                    # Re-firing refreshes rather than stacks. Two overlapping
                    # windows multiplying to 4x is not what "double" means,
                    # and it is what a player would try first.
                    if prev and prev[0] >= mult:
                        # Extend, but KEEP the original grant round. Stamping
                        # `now` here would re-arm the dormancy on an already
                        # live window, so casting the Special a second time
                        # would switch your own amp off for that round.
                        prev[1] = max(int(prev[1]), turns + 1)
                    else:
                        self.ability_amp[key] = [mult, turns + 1, now]
                    logs.append(f"⚜️ **{ab_name}** — its kit is AMPLIFIED "
                                f"×{mult:g} for {turns} turn(s)!")
            elif kind == "buff_all_pct":
                # +X% to every stat, resolved against the blade's own base
                # stats. The flat `buff` op can't express this: the legacy
                # field holds a fraction (0.08) and int() flattened it to 0,
                # so the bonus silently did nothing.
                try:
                    pct   = float(val)
                    pct   = pct if pct <= 1 else pct / 100
                    base  = (self.session.blades.get(key) or {}).get("stats") or {}
                    turns = int(op.get("turns", 2))
                    parts = []
                    for stat in ("attack", "defense", "stamina"):
                        amt = int(round(float(base.get(stat, 0)) * pct))
                        if amt > 0:
                            self.st.add_buff(key, stat, amt, turns)
                            parts.append(f"{stat[:3].upper()} +{amt}")
                    if parts:
                        logs.append(f"⚖️ **{ab_name}** — {', '.join(parts)} "
                                    f"({int(pct * 100)}% all stats)!")
                except Exception:
                    pass
            elif kind == "buff_all":
                # Flat +N to every stat. `buff_all_pct` could not express this:
                # it treats its value as a fraction, so a mode granting a flat
                # "+10 all stats" (Belial's DEMON MODE, Kerbeus' TRIPLE FURY)
                # had no op to map onto and was dropped entirely.
                amt   = int(val)
                turns = int(op.get("turns", 2))
                if amt:
                    for stat in ("attack", "defense", "stamina"):
                        self.st.add_buff(key, stat, amt, turns)
                    logs.append(f"⚖️ **{ab_name}** — all stats {amt:+d}"
                                + (" (permanent)!" if turns >= 99
                                   else f" for {turns} turns!"))
            elif kind == "debuff_immune":
                self.debuff_immune[key] = True
                logs.append(f"🛡️ **{ab_name}** — immune to debuffs!")
            elif kind in ("stat_transfer", "transfer_stat"):
                # Transfer points from one stat to another (e.g. glass-cannon collapse).
                # Lowers from_stat (zeroes it if zero_source is true) and adds to to_stat.
                try:
                    from_stat = op.get("from_stat", "defense")
                    to_stat   = op.get("to_stat", "attack")
                    turns     = int(op.get("turns", 99))
                    eff       = (getattr(self.session, "battle_stats", {}) or {}).get(key)
                    cur_from  = (eff or {}).get(from_stat)
                    if cur_from is None:
                        cur_from = ((self.session.blades.get(key) or {})
                                    .get("stats") or {}).get(from_stat, 88)
                    cur_from = max(0, int(cur_from))
                    amt = int(op.get("amount", val if val is not None else cur_from))
                    zero_source = op.get("zero_source", True)
                    deduct = cur_from if zero_source else amt
                    if deduct > 0:
                        self.st.add_buff(key, from_stat, -deduct, turns, hostile=False)
                    if amt > 0:
                        self.st.add_buff(key, to_stat, amt, turns, hostile=False)
                    label = op.get("label", ab_name)
                    logs.append(
                        f"🌌 **{label}** — {from_stat.title()} drops to 0, "
                        f"+{amt} transferred to {to_stat.title()}"
                        + (" (permanent)!" if turns >= 99 else f" for {turns} turns!")
                    )
                except Exception:
                    pass
            elif kind == "stamina_regen":
                # float, not int — the stamina economy runs on a 0–15 scale
                # where a 0.5/turn trickle is a meaningful value and int()
                # would silently round it away to nothing.
                # ACCUMULATE: a blade can have two abilities that each grant
                # regen (Garuda: 2/turn from one, more from another). A plain
                # assignment let whichever ran last erase the other.
                self.regen_per_turn[key] = (
                    self.regen_per_turn.get(key, 0.0) + float(val))

            # ── buffs / debuffs (via StatusManager => visible in embeds) ─────
            elif kind == "buff":
                _stat = op.get("stat", "attack")
                # A buff can be a PERCENTAGE of the blade's own base stat
                # ("+20% Attack"), the same way `stacking_buff` already takes
                # `per_stack_pct`. Without this, `{"op": "buff", "pct": 20}`
                # fell through to `op.get("amount", val)` — val defaults to 0 —
                # and granted +0 silently: no error, no log worth reading, an
                # ability that simply did nothing. Percentages are how these
                # kits are written, so the op has to speak them.
                _pct = op.get("pct")
                if _pct is not None:
                    _p = float(_pct)
                    # `<= 1` alone treats any negative value as "already a
                    # fraction" (-15 <= 1 is True), so a debuff spelled as the
                    # obvious `"pct": -15` read as -1500% instead of -15%.
                    # Astral Shift's -15% Defense was the first blade in the
                    # roster to write a negative `pct` at all — magnitude is
                    # what decides "already a fraction", not sign.
                    _p = _p if abs(_p) <= 1 else _p / 100
                    _base = (self.session.blades.get(key) or {}).get("stats") or {}
                    _amt = int(round(float(_base.get(_stat, 0)) * _p))
                else:
                    _amt = int(op.get("amount", val))
                _t = int(op.get("turns", 2))
                # Opt-in for a duration explicitly counted from the next round
                # (the present round's stat snapshot has already been taken).
                stored_turns = _t + int(bool(op.get("starts_next_round")) and 0 < _t < 99)
                source = str(op.get("refresh_source") or "")
                if source and _t > 0 and hasattr(self.st, "clear_source"):
                    self.st.clear_source(key, source)
                try:
                    if source:
                        self.st.add_buff(key, _stat, _amt, stored_turns, source=source, hostile=False)
                    else:
                        self.st.add_buff(key, _stat, _amt, stored_turns, hostile=False)
                except TypeError:
                    self.st.add_buff(key, _stat, _amt, stored_turns)
                # Debuffs are real (Penta Sword Mode trades DEF and STA for
                # ATK), so sign the number instead of always prefixing "+" —
                # that printed "Defense +-20".
                logs.append(f"{'📈' if _amt >= 0 else '📉'} **{ab_name}** — "
                            f"{_stat.title()} {_amt:+d} "
                            + ("(permanent)!" if _t >= 99 else f"for {_t} turns!"))
            elif kind == "enemy_debuff":
                from cogs.battle.fallen_empire_rules import blocks_defense_debuff
                if blocks_defense_debuff(self.session, okey, op.get("stat", "attack")):
                    logs.append("🛡️ **Imperial Armor** — DEF reduction rejected!")
                elif self._debuff_blocked(okey, ab_name, logs):
                    pass
                else:
                    stat = op.get("stat", "attack")
                    amt = abs(int(op.get("amount", val)))
                    if rule.get("_avatar") and stat == "defense":
                        self.st.add_buff(okey, stat, -amt, int(op.get("turns", 2)), avatar_skill=True)
                    else:
                        self.st.add_buff(okey, stat, -amt, int(op.get("turns", 2)))
                    logs.append(f"📉 **{ab_name}** — enemy {stat} -{amt}!")
            elif kind == "enemy_lose_stability":
                # Stability damage dealt TO the opponent — the burst pressure a
                # blade applies rather than the wobble it suffers.
                #
                # `lose_stability` is self-inflicted by design (same-spin
                # matchups where the blade cannot bite and loses its own
                # footing), so there was no way to express "this hit knocks 5
                # stability off the enemy" at all. Routed through the same
                # StabilityManager._apply, so burst resistance, the ring-out
                # check and the log line all behave exactly as they do for any
                # other stability change.
                try:
                    stm = getattr(self.session, "stability_manager", None)
                    amt = int(op.get("amount", val))
                    if stm is not None and amt > 0:
                        logs.extend(stm._apply(okey, -amt) or [])
                except Exception:
                    pass
            elif kind in ("enemy_debuff_pct", "shatter"):
                # Enemy loses X% of one stat, resolved against THEIR base stat.
                # `shatter` is a permanent (or timed) defense/stat shred debuff that also tracks shatter stacks.
                from cogs.battle.fallen_empire_rules import blocks_defense_debuff
                if blocks_defense_debuff(self.session, okey, op.get("stat", "defense")):
                    logs.append("🛡️ **Imperial Armor** — DEF reduction rejected!")
                elif self._debuff_blocked(okey, ab_name, logs):
                    pass
                else:
                    try:
                        pct = float(op.get("pct", val if val is not None else 20))
                        pct = pct if pct <= 1 else pct / 100
                        stat = op.get("stat", "defense")
                        base = (self.session.blades.get(okey) or {}).get("stats") or {}
                        amt = int(round(float(base.get(stat, 0)) * pct))
                        if amt > 0:
                            turns = int(op.get("turns", 2 if kind == "enemy_debuff_pct" else 99))
                            stored_turns = turns + int(bool(op.get("starts_next_round")) and 0 < turns < 99)
                            if rule.get("_avatar") and stat == "defense":
                                self.st.add_buff(okey, stat, -amt, stored_turns, avatar_skill=True)
                            else:
                                self.st.add_buff(okey, stat, -amt, stored_turns)
                            if kind == "shatter":
                                self.st.shatter_stacks[okey] = self.st.shatter_stacks.get(okey, 0) + 1
                            label = op.get("label", ab_name)
                            emoji = op.get("emoji", "💔" if kind == "shatter" else "📉")
                            dur_str = " (permanent)!" if turns >= 99 else f" for {turns} turns!" if turns > 2 else "!"
                            if turns >= 99:
                                logs.append(f"{emoji} **{label}** — enemy {stat} "
                                            f"-{amt} ({int(round(pct * 100))}%) (permanent)!")
                            else:
                                logs.append(f"{emoji} **{label}** — enemy {stat} "
                                            f"-{amt} ({int(round(pct * 100))}%)!")
                    except Exception:
                        pass
            elif kind == "stacking_buff":
                cname = op.get("name", f"{ab_name}_stacks")
                from cogs.battle.azeroth import conquest_limit, CONQUEST_COUNTER, is_veyrath_bey
                mx    = conquest_limit(self.session, key, cname, int(op.get("max", 99)))
                cur   = self.counters.get((key, cname), 0)
                if cur < mx:
                    stats = op.get("stats") or [op.get("stat", "attack")]
                    pct = op.get("per_stack_pct")
                    base = (self.session.blades.get(key) or {}).get("stats") or {}
                    self.counters[(key, cname)] = cur + 1
                    parts = []
                    if op.get("crit_per_stack") and not (
                            cname == CONQUEST_COUNTER and is_veyrath_bey(self.session, key)):
                        self.crit_chance_bonus[key] = max(self.crit_chance_bonus.get(key, 0.0),
                                                         (cur + 1) * float(op["crit_per_stack"]))
                    # One shared stack can grant several stats. All grants use
                    # the same source so spending it removes the whole bonus.
                    for stat in dict.fromkeys(stats):
                        if pct is not None:
                            fraction = float(pct)
                            fraction = fraction if fraction <= 1 else fraction / 100
                            per = int(round(float(base.get(stat, 0)) * fraction))
                        else:
                            per = int(op.get("per_stack", val))
                        if per:
                            self.st.add_buff(key, stat, per, 99, source=f"stack:{cname}")
                        parts.append(f"+{per} {stat}")
                    logs.append(f"🔺 **{ab_name}** — stack {cur+1}/{mx} "
                                f"({', '.join(parts)})!")
            elif kind == "stack_scaled_lifesteal_pct":
                # Lifesteal that TRACKS a counter exactly, rather than the
                # plain `lifesteal_pct` op's "highest value ever granted, for
                # the rest of the battle". A stack-based heal is meant to
                # shrink when the stacks are spent — Artemis Roze consumes
                # her own Petal Layers for burst damage — so this OVERWRITES
                # self.lifesteal_pct instead of taking a max with it.
                #
                # `bonus_in_mode`/`mode_bonus` add a flat extra percentage
                # while a named mode is active (e.g. a transform that makes
                # ALL damage lifesteal, on top of whatever the stacks alone
                # are worth) — generic enough for any future blade with the
                # same "stronger sustain while transformed" shape.
                cname = op.get("name", f"{ab_name}_stacks")
                cur   = self.counters.get((key, cname), 0)
                per   = float(op.get("per_stack", val or 0))
                pct   = per * cur
                mode  = op.get("bonus_in_mode")
                if mode and self.modes.get(key) == mode:
                    pct += float(op.get("mode_bonus", 0))
                if pct > 0:
                    self.lifesteal_pct[key] = pct
                    logs.append(f"🌸 **{ab_name}** — lifesteal now {pct:g}% "
                                f"({cur} layer(s))!")
                else:
                    self.lifesteal_pct[key] = 0.0
            elif kind == "consume_stack_damage_pct":
                # Spends a counter for a ONE-MOVE damage bonus proportional to
                # how much was banked — "each stack adds 15%, then they're
                # gone", which `stacking_buff`'s permanent per-stack grant
                # cannot express (nothing there ever gets spent).
                cname = op.get("name", f"{ab_name}_stacks")
                cur   = self.counters.get((key, cname), 0)
                if cur > 0:
                    per = float(op.get("per_stack", val or 0))
                    pct = per * cur
                    add = math.ceil(dmg_dealt * pct / 100)
                    if add > 0:
                        dmg_dealt += add
                    consume = op.get("consume", True)
                    if consume:
                        self.counters[(key, cname)] = 0
                    action = "consumed" if consume else "used"
                    logs.append(f"🌸 **{ab_name}** — {action} {cur} stack(s) "
                                f"for +{add} damage ({pct:g}%)!")
            elif kind == "consume_stack_burst_enemy_hp_pct":
                # A finisher scaled to a percentage of the ENEMY's CURRENT hp
                # per stack consumed — deliberately swingier than every other
                # burst in the roster (which scale off the attacker's own
                # stats): at a full bank of stacks this can end a fight
                # outright, which is the point of banking them.
                cname = op.get("name", f"{ab_name}_stacks")
                cur   = self.counters.get((key, cname), 0)
                if cur > 0:
                    per = float(op.get("per_stack", val or 0))
                    pct = min(100.0, per * cur)
                    enemy_hp = max(0, self.session.hp.get(okey, 0))
                    dmg = unknown_rules.outgoing(self.session, key, math.ceil(enemy_hp * pct / 100))
                    if dmg > 0:
                        self.dranzer.terminal(okey, dmg, logs)
                        logs.append(f"🌸💥 **{ab_name}** — {cur} layer(s) burst "
                                    f"for {dmg} damage ({pct:g}% of current HP)!")
                    self.counters[(key, cname)] = 0
            elif kind == "purification_domain":
                pass  # Applied at cast start, before silence and hit filtering.
            elif kind == "cleanse":
                for _ in range(int(op.get("count", val or 1))):
                    cleared = self.st.cleanse_one(key)
                    if cleared:
                        logs.append(f"🧼 **{ab_name}** — cleansed {cleared}!")
                        self.tactical.cleansed(key, cleared)
                    else:
                        break
            elif kind == "start_cooldown":
                self.cooldowns[(key, op.get("name", ""))] = int(op.get("turns", val or 1))
            elif kind in ("dmg_amp", "damage_amp"):
                # `turns` makes the amp TEMPORARY. add_dmg_amp is a permanent
                # accumulator with no expiry, so "+25% for 5 turns" could only
                # be written as "+25% forever" — an Overdrive that never ends
                # is not an Overdrive. The expiry is tracked here and swept by
                # tick_dmg_amps() at end of round.
                amt = float(val)
                if amt > 1:
                    amt /= 100.0
                self.st.add_dmg_amp(key, amt)
                turns = int(op.get("turns", 0) or 0)
                if turns > 0:
                    self.timed_dmg_amps.append([key, amt, turns])
                    logs.append(f"🔥 **{ab_name}** — damage amplified "
                                f"{int(amt * 100)}% for {turns} turn(s)!")
                else:
                    logs.append(f"🔥 **{ab_name}** — damage amplified {int(amt*100)}%!")
            elif kind == "special_boost":
                self.special_boost_flat[key] = self.special_boost_flat.get(key, 0) + int(val)
                logs.append(f"✨ **{ab_name}** — Special +{int(val)} damage!")
            elif kind == "special_amp_stack":
                # A PERCENTAGE Special amp that accumulates across the battle.
                #
                # `special_boost` is flat and `bonus_damage_pct` is per-move, so
                # "the Special hits 50% harder every time it is used" had no
                # home: a flat bonus does not compound and a per-move one is
                # gone by the next Special. Stored on the engine and read by
                # attack_manager when it resolves a Special.
                try:
                    pct = float(val)
                    pct = pct if pct <= 1 else pct / 100
                except (TypeError, ValueError):
                    pct = 0.0
                cap = float(op.get("max", 4.0))          # +400% ceiling
                cur = self.special_amp_stack.get(key, 0.0)
                new = min(cap, cur + pct)
                if new > cur:
                    self.special_amp_stack[key] = new
                    logs.append(f"💀 **{ab_name}** — Special damage "
                                f"+{int(new * 100)}% (stacking)!")
            elif kind == "guaranteed_crit":
                if op.get("special") or op.get("on_special"):
                    if move == MOVE_SPECIAL:
                        self.special_guaranteed_crit[key] = True
                        logs.append(f"🎯 **{ab_name}** — guaranteed Special CRIT!")
                else:
                    self.guaranteed_crit_turns[key] = max(
                        self.guaranteed_crit_turns.get(key, 0), int(op.get("turns", val or 1)))
                    logs.append(f"🎯 **{ab_name}** — guaranteed CRIT!")
            elif kind == "prime_crit":
                self.primed_crit[key] = max(self.primed_crit.get(key, 0), int(val or 1))
                logs.append(f"🎯 **{ab_name}** — next Attack armed for a CRIT!")

            # ── control ──────────────────────────────────────────────────────
            elif kind == "silence":
                _resisted, _rl = _avatar_resist(self.session, okey, "silence")
                logs.extend(_rl)
                if not _resisted:
                    self.st.silence(okey, int(op.get("turns", val or 1)))
                    logs.append(f"🤐 **{ab_name}** — enemy silenced "
                                f"{int(op.get('turns', val or 1))} turn(s)!")
            elif kind == "ignore_defense":
                from cogs.battle import azeroth
                if ab_name == azeroth.KNIGHT_AUTHORITY and azeroth.is_veyrath_bey(self.session, key):
                    # Its source data says partial 50% pierce, not the legacy
                    # full-pierce window. Resolve the real fraction per hit.
                    continue
                self.st.set_duration("ignore_defense_turns", key, int(op.get("turns", val or 1)))
                # Re-arming pierce on the attack that already used it should
                # not repeat AttackManager's applied-effect announcement.
                applied = move == MOVE_ATTACK and getattr(self.session, "_damage_bypass", {}).get(key, False)
                if not applied:
                    logs.append(f"🗡️ **{ab_name}** — Defense Pierce granted!")
            elif kind == "undodgeable":
                # An attack that simply cannot be avoided. Dodge is the one
                # defensive layer that zeroes a hit outright, so an ability
                # that "cannot be interrupted" has to be able to say so —
                # ignore_defense only gets past mitigation, not past a dodge.
                turns = int(op.get("turns", val or 1))
                self.undodgeable_turns[key] = max(
                    self.undodgeable_turns.get(key, 0), turns)
                logs.append(f"🚫 **{ab_name}** — attacks cannot be dodged "
                            f"for {turns} turn(s)!")
            elif kind == "true_damage_turns":
                self.st.set_duration("true_damage_turns", key, int(op.get("turns", val or 1)))
                logs.append(f"💢 **{ab_name}** — attacks deal TRUE damage!")
            elif kind == "invulnerable":
                self.st.set_invulnerable(key, int(op.get("turns", val or 1)))
                logs.append(f"🌟 **{ab_name}** — INVULNERABLE "
                            f"{int(op.get('turns', val or 1))} turn(s)!")

            # ── DoT ──────────────────────────────────────────────────────────
            elif kind == "burn":
                _resisted, _rl = _avatar_resist(self.session, okey, "burn")
                logs.extend(_rl)
                if _resisted:
                    continue
                b_logs = self.st.apply_burn(okey, {
                    "name":                 ab_name,
                    "burn_damage_per_turn": unknown_rules.outgoing(self.session, key, int(op.get("dmg", val))),
                    "burn_duration":        int(op.get("turns", 2)),
                    "max_burn_stacks":      int(op.get("max_stacks", 3)),
                })
                logs.extend(b_logs)

            # ── resources ────────────────────────────────────────────────────
            elif kind == "drain_stamina":
                from cogs.battle.unknown_org import active as divine_immune
                if divine_immune(self.session, okey):
                    continue
                try:
                    sm   = self.session.stamina_manager
                    # Target's stamina-drain resistance softens the steal.
                    red  = getattr(sm, "drain_reduction", {}).get(okey, 0.0)
                    want = round(float(val) * (1.0 - min(0.9, max(0.0, red))), 2)
                    take = round(min(want, sm.stamina.get(okey, 0)), 2)
                    cap  = getattr(sm, "max_stamina", {}).get(key, 15) or 15
                    sm.stamina[okey] = round(max(0.0, sm.stamina.get(okey, 0) - take), 2)
                    # `steal: false` — the enemy loses it and nobody gains it.
                    # A counter that knocks stamina loose is not the same
                    # ability as one that feeds on it, and handing the drained
                    # points to a low-stamina blade is a quiet buff nobody
                    # asked for.
                    if op.get("steal", True):
                        sm.stamina[key] = round(
                            min(float(cap), sm.stamina.get(key, 0) + take), 2)
                    if take > 0:
                        logs.append(f"🌀 **{ab_name}** — drained {take:g} stamina!")
                        hpd = self.heal_per_drain.get(key, 0)
                        if hpd > 0:
                            heal   = purification.heal_amount(self.session, key, math.ceil(take * hpd))
                            mx_hp  = self.session.max_hp_per_player.get(
                                key, getattr(self.session, "max_hp", 600))
                            before = self.session.hp.get(key, 0)
                            self.session.hp[key] = min(mx_hp, before + heal)
                            gained = self.session.hp[key] - before
                            if gained > 0:
                                logs.append(f"☀️ **Solar Siphon** — absorbed "
                                            f"**+{gained} HP** from the drain!")
                except Exception:
                    pass
            elif kind == "stamina_cost_reduction":
                # Aerodynamic / low-friction blades: every stamina cost they pay
                # and every drain they suffer is cut by <value> (0–1 fraction).
                try:
                    pct = float(val)
                    pct = pct if pct <= 1 else pct / 100
                    pct = min(0.9, max(0.0, pct))
                    sm  = self.session.stamina_manager
                    if not hasattr(sm, "drain_reduction"):
                        sm.drain_reduction = {}
                    sm.drain_reduction[key] = max(sm.drain_reduction.get(key, 0.0), pct)
                    if pct > 0:
                        logs.append(f"🍃 **{ab_name}** — stamina loss reduced "
                                    f"by {int(pct * 100)}%!")
                except Exception:
                    pass
            elif kind == "stability_cost_increase":
                # Stackable self-stability surcharge for selected moves.
                # Stored on StabilityManager so the move-resolution layer can
                # charge it exactly once per selected action.
                try:
                    stm = self.session.stability_manager
                    if not hasattr(stm, "cost_increase_flat"):
                        stm.cost_increase_flat = {}
                    if not hasattr(stm, "cost_increase_moves"):
                        stm.cost_increase_moves = {}

                    moves = op.get("moves")
                    if moves:
                        stm.cost_increase_moves[key] = tuple(
                            str(m).lower() for m in moves)
                    elif key not in stm.cost_increase_moves:
                        stm.cost_increase_moves[key] = (
                            "attack", "defense", "charge", "special")

                    per = float(op.get("flat_per_stack", val or 0))
                    cname = op.get("name", f"{ab_name}_stability_cost")
                    mx = int(op.get("max", 99))
                    cur = self.counters.get((key, cname), 0)
                    if per > 0 and cur < mx:
                        cur += 1
                        self.counters[(key, cname)] = cur
                        stm.cost_increase_flat[key] = cur * per
                        logs.append(
                            f"💢 **{ab_name}** — stack {cur}/{mx}: "
                            f"selected moves now use "
                            f"+{stm.cost_increase_flat[key]:g} Stability!")
                except Exception:
                    pass
            elif kind == "stamina_cost_increase":
                # The drawback half of a power ability: this blade's OWN moves
                # cost more stamina. `stamina_cost_reduction` clamps to 0–0.9
                # and cannot express this — a negative value there reads as
                # zero and the drawback silently does not exist.
                #
                # `moves` names which actions pay the surcharge (default
                # attack + special). The Stamina recovery move costs nothing
                # to begin with, so it is never affected either way.
                try:
                    sm = self.session.stamina_manager
                    for _attr in ("cost_increase", "cost_increase_flat",
                                  "cost_increase_moves"):
                        if not hasattr(sm, _attr):
                            setattr(sm, _attr, {})
                    moves = op.get("moves")
                    if moves:
                        sm.cost_increase_moves[key] = tuple(
                            str(m).lower() for m in moves)
                    elif key not in sm.cost_increase_moves:
                        sm.cost_increase_moves[key] = ("attack", "special")

                    # `flat_per_stack` is the STACKING form: each firing adds
                    # another flat point of cost, up to `max` stacks. It keeps
                    # its own counter rather than reading the one a
                    # `stacking_buff` in the same rule keeps, so neither op can
                    # be reordered, renamed or removed without the other still
                    # being correct on its own.
                    per = op.get("flat_per_stack")
                    if per is not None:
                        cname = op.get("name", f"{ab_name}_cost")
                        mx    = int(op.get("max", 99))
                        cur   = self.counters.get((key, cname), 0)
                        if cur < mx:
                            self.counters[(key, cname)] = cur + 1
                            sm.cost_increase_flat[key] = round(
                                (cur + 1) * float(per), 2)
                            logs.append(
                                f"🩸 **{ab_name}** — stack {cur+1}/{mx}: "
                                f"attacks now cost "
                                f"+{sm.cost_increase_flat[key]:g} stamina!")
                    else:
                        pct = float(val)
                        pct = pct if pct <= 1 else pct / 100
                        pct = min(3.0, max(0.0, pct))
                        turns = int(op.get("turns", 0) or 0)
                        if turns > 0 and pct > 0:
                            sm.cost_increase[key] = round(
                                sm.cost_increase.get(key, 0.0) + pct, 4)
                            self.timed_stamina_cost_increases.append(
                                [key, pct, turns, ab_name])
                            logs.append(
                                f"🩸 **{ab_name}** — actions cost "
                                f"+{int(round(pct * 100))}% stamina for {turns} turn(s)!"
                            )
                        else:
                            sm.cost_increase[key] = max(
                                sm.cost_increase.get(key, 0.0), pct)
                            if pct > 0:
                                logs.append(f"🩸 **{ab_name}** — attacks cost "
                                            f"{int(pct * 100)}% more stamina!")
                except Exception:
                    pass
            elif kind == "bonus_damage_stat":
                # Damage equal to a share of one of the MOVER'S OWN stats.
                #
                # Nothing else could express "this Special also deals your full
                # Attack": `bonus_damage` is a printed constant that stops
                # meaning anything by level 100, `bonus_damage_pct` scales off
                # the damage already dealt, and `damage_boost` scales off an
                # hp/stamina ratio. This reads the effective stat — levels,
                # parts and avatar folded in — from session.battle_stats.
                #
                # Deliberately NOT the buffed stat. Temporary buffs already
                # raise ordinary damage, so counting them here would pay the
                # same stacks out twice on one move.
                try:
                    stat  = op.get("stat", "attack")
                    scale = float(op.get("scale", val if val is not None else 1.0))
                    scale = scale if scale <= 10 else scale / 100
                    eff   = (getattr(self.session, "battle_stats", {}) or {}).get(key)
                    base  = (eff or {}).get(stat)
                    if base is None:
                        base = ((self.session.blades.get(key) or {})
                                .get("stats") or {}).get(stat, 0)
                    add = int(round(float(base) * scale))
                    if add > 0:
                        dmg_dealt += add
                        label = op.get("label", ab_name)
                        if scale >= 1.0:
                            logs.append(f"🩸 **{label}** — +{add} damage from "
                                        f"its full {stat.title()}!")
                        else:
                            logs.append(f"💫 **{label}** — +{add} damage "
                                        f"({int(round(scale * 100))}% of {stat.title()})!")
                except Exception:
                    pass
            elif kind == "heal_per_drain":
                # Register: every stamina point drained by this player also
                # heals them <val> HP (applied inside drain_stamina).
                self.heal_per_drain[key] = int(val)
                logs.append(f"☀️ **{ab_name}** — drained stamina now restores "
                            f"{int(val)} HP per point!")
            elif kind in ("gain_stamina", "lose_stamina", "consume_stamina"):
                try:
                    sm  = self.session.stamina_manager
                    cap = getattr(sm, "max_stamina", {}).get(key, 15) or 15
                    cur = sm.stamina.get(key, 0)
                    current_pct = op.get("pct_current") if kind == "consume_stamina" else None
                    if current_pct is not None:
                        # An authored percent of the CURRENT bar, never the
                        # maximum; do not clamp away an existing over-cap reserve.
                        amt = -max(0.0, cur) * max(0.0, min(100.0, float(current_pct))) / 100
                        new = max(0.0, cur + amt)
                    else:
                        if kind in ("lose_stamina", "consume_stamina"):
                            amt = -abs(float(val if val is not None else op.get("amount", 1.0)))
                        else:
                            amt = float(val)
                        new = max(0.0, min(float(cap), cur + amt))
                    sm.stamina[key] = round(new, 2)
                    label = op.get("label", ab_name)
                    if amt >= 0:
                        gained = round(new - cur, 2)
                        if gained > 0:
                            logs.append(f"🔋 **{label}** — +{gained:g} stamina!")
                            self.stamina_gained_by_op_this_round.setdefault(key, []).append((label, gained))
                    else:
                        lost = round(cur - new, 2)
                        logs.append(f"🪫 **{label}** — -{lost:g} stamina!")
                except Exception:
                    pass
            elif kind == "gain_gauge":
                # Special-gauge charge, the resource the Charge move builds.
                # Every other resource on the board — HP, stamina, stability —
                # already had an op and this one did not, so an ability could
                # never hand back progress toward a Special.
                try:
                    sm = self.session.stamina_manager
                    cap = float(SPECIAL_GAUGE_MAX)
                    cur = float(sm.gauge.get(key, 0.0))
                    new_g = max(0.0, min(cap, cur + float(val)))
                    gained = round(new_g - cur, 2)
                    sm.gauge[key] = round(new_g, 2)
                    if gained > 0:
                        logs.append(f"🌟 **{ab_name}** — +{gained:g} Special gauge!")
                except Exception:                        # noqa: BLE001
                    pass
            elif kind == "create_zone":
                # A field that stands for `turns` rounds and lands `hits`
                # strikes spread evenly across them. Deals nothing on the
                # round it is cast — the Special that opens it is a
                # declaration, and the damage is what the field does while it
                # stands.
                turns = max(1, int(op.get("turns", 8)))
                hits = max(1, int(op.get("hits", 4)))
                if not hasattr(self, "zones"):
                    self.zones = []
                self.zones.append({
                    "key":    key,
                    "target": okey,
                    "name":   op.get("label", ab_name),
                    "turns":  turns,
                    "left":   turns,
                    "hits":   hits,
                    "fired":  0,
                    # The TOTAL is authoritative and the strikes are carved out
                    # of it, rather than each strike being rounded on its own
                    # and the total being whatever falls out. 4 x 45 x 1.25 is
                    # 225; rounding 56.25 per hit and multiplying gives 224,
                    # so the card would promise a number the zone never deals.
                    "total":  unknown_rules.outgoing(self.session, key, int(round(float(op.get("dmg", 45)) * hits
                                        * float(op.get("mult", 1.0))))),
                    "emoji":  op.get("emoji", "🌩️"),
                })
                logs.append(f"{op.get('emoji', '🌩️')} **{ab_name}** — the zone "
                            f"opens for {turns} rounds!")
            elif kind == "debuff_ward":
                # Arm the ward. Fired from a `setup` rule, so it is standing
                # before the first debuff can arrive rather than needing the
                # blade to have already been hit once to start working.
                if not hasattr(self, "ward_cfg"):
                    self.ward_cfg, self.ward_turns = {}, {}
                self.ward_cfg[key] = {
                    "name":    op.get("label", ab_name),
                    "turns":   int(op.get("turns", 2)),
                    "counter": op.get("counter"),
                    "amount":  int(op.get("amount", 0) or 0),
                    "max":     op.get("max"),
                    "label":   op.get("counter_label", "Charge"),
                    "emoji":   op.get("emoji", "⚡"),
                }
                logs.append(f"✨ **{ab_name}** — the horn stands ready.")
            elif kind == "gain_counter":
                # A plain numeric counter, unlike `stacking_buff` which always
                # steps by one and grants a stat with it. Kirindael's Purifier
                # Charge moves in twenties and grants nothing directly — it is
                # a second Special resource — so neither existing op could
                # express it. Capped, because a resource with no ceiling is a
                # resource that overflows into meaninglessness.
                cname = str(op.get("name", "counter"))
                if "damage_pct" in op:
                    # Only a post-commit damage trigger may earn a percentage
                    # of real HP loss. Projection cannot mint a damage bank.
                    amount = (math.floor(max(0, dmg_dealt) *
                                         max(0.0, min(100.0, float(op["damage_pct"]))) / 100)
                              if rule.get("when") == "on_damage_received" else 0)
                else:
                    amount = int(op.get("amount", val) or 0)
                cap = op.get("max")
                cur = int(self.counters.get((key, cname), 0))
                new_c = cur + amount
                if cap is not None:
                    new_c = min(int(cap), new_c)
                new_c = max(0, new_c)
                self.counters[(key, cname)] = new_c
                if new_c != cur:
                    label = op.get("label", cname.replace("_", " ").title())
                    suffix = f"/{int(cap)}" if cap is not None else ""
                    logs.append(f"{op.get('emoji', '✨')} **{ab_name}** — "
                                f"{label} {new_c - cur:+d} ({new_c}{suffix})!")
            elif kind == "steal_hp":
                take = min(unknown_rules.outgoing(self.session, key, int(val)),
                           max(0, self.session.hp.get(okey, 0)))
                take = self.dranzer.terminal(okey, take, logs)
                self._heal(key, take, logs, ab_name)

            # ── counters / modes / chains ────────────────────────────────────
            elif kind in ("add_counter", "stack_gain"):
                cname = op.get("name", "stacks")
                mx    = int(op.get("max", 999))
                self.counters[(key, cname)] = min(mx, self.counters.get((key, cname), 0)
                                                  + int(op.get("amount", 1)))
            elif kind in ("consume_counter", "stack_consume"):
                cname = op.get("name", "stacks")
                need  = op.get("amount")          # None = consume all
                cur   = self.counters.get((key, cname), 0)
                take  = cur if need is None else min(cur, int(need))
                self.counters[(key, cname)] = cur - take
                per   = int(op.get("damage_per_stack", 0))
                if per and take:
                    dmg_dealt += per * take
                    logs.append(f"💠 **{ab_name}** — consumed {take} stacks "
                                f"(+{per*take} damage)!")
            elif kind == "reset_counter":
                cname = op.get("name", "stacks")
                self.counters[(key, cname)] = 0
                if hasattr(self, "st") and hasattr(self.st, "clear_source"):
                    self.st.clear_source(key, f"stack:{cname}")
            elif kind == "counter_damage_pct":
                pass  # Passive op queried via AbilityEngine.counter_damage_pct()
            elif kind == 'ignore_defense_pct' and move == MOVE_SPECIAL:
                # Triggered pierce belongs to this Special, rather than being
                # read as an unconditional permanent passive by pierce_pct().
                self.special_pierce_pct[key] = self.special_pierce_pct.get(key, 0) + float(val)
            elif kind == "special_pierce_pct":
                # A CONDITIONAL sibling of `special_move.pierce_defense_pct`
                # (the static, always-on field Phoenix Nova uses). That field
                # is read once before a Special's hit loop even starts, so it
                # cannot express "pierce 25% of DEF, but only when the enemy
                # is below 40% HP" — an `_if` gate on an authored field has no
                # engine to evaluate it. This op runs through the normal
                # `_run_ops`/`_if` pipeline during `on_special`, banks a
                # one-shot percentage, and attack_manager's hit loop adds it
                # to the static field's value for that hit, then consumes it.
                self.special_pierce_pct[key] = (
                    self.special_pierce_pct.get(key, 0.0) + float(val))
            elif kind == "spend_stacks":
                # Cash in a `stacking_buff` counter: zero it AND take back the
                # stat it was granting.
                #
                # `reset_counter` alone is not enough and the difference is
                # invisible in the data file. `stacking_buff` grants its
                # per-stack bonus as a permanent buff (99 rounds), so a blade
                # that "consumes its stacks" for a bigger Special would keep
                # every point of the stat those stacks were worth — the stacks
                # read as spent while costing nothing at all. Aegis Valorian's
                # Guard Stacks are the first kit where banking or burning is
                # meant to be a real decision, and it only is if burning hurts.
                cname = op.get("name", "stacks")
                spent = self.counters.get((key, cname), 0)
                self.counters[(key, cname)] = 0
                self.st.clear_source(key, f"stack:{cname}")
                if spent:
                    logs.append(f"💥 **{ab_name}** — spent {spent} "
                                f"{op.get('label', 'stack')}"
                                f"{'s' if spent != 1 else ''}!")
            elif kind == "status_apply":            # doc alias: routes to burn/buff
                stype = op.get("status", "burn")
                if stype == "burn":
                    logs.extend(self.st.apply_burn(okey, {
                        "name": ab_name,
                        "burn_damage_per_turn": int(op.get("dmg", val)),
                        "burn_duration": int(op.get("turns", 2)),
                        "max_burn_stacks": int(op.get("max_stacks", 3)),
                    }))
                elif not self._debuff_blocked(okey, ab_name, logs):
                    self.st.add_buff(okey, stype, -abs(int(op.get("amount", val))),
                                     int(op.get("turns", 2)))
            elif kind == "set_mode":
                self.modes[key] = str(op.get("name", val))
                logs.append(f"🔁 **{ab_name}** — switched to {self.modes[key]}!")
                # `turns` makes the mode a TRANSFORM rather than a permanent
                # switch — reverted, and optionally followed by an `on_expire`
                # payoff, by tick_extras() at end of round. Without this every
                # "for N turns" transform would need its own bespoke
                # revert-and-finale code instead of reusing set_mode/_run_ops.
                turns = int(op.get("turns", 0) or 0)
                if turns > 0:
                    self.timed_modes.append({
                        "key": key, "mode": self.modes[key],
                        "turns": turns, "revert_to": str(op.get("revert_to", "")),
                        "on_expire": op.get("on_expire") or [],
                        "ab_name": ab_name,
                    })
            elif kind == "evolve_form":
                # A LIVE, permanent identity change — not `set_mode`, which is
                # only a lightweight tag for `_if: mode_is` conditions and
                # touches nothing else. `TypeModifiers` (type_system.py) computes
                # atk/def/sta multipliers ONCE, at construction, and session.py
                # builds one instance per player at battle start and never
                # rebuilds it — so mutating `blade["type"]` alone changes a
                # string nobody reads for damage math. This mutates the blade
                # dict every other op already reads/writes through `key`, and
                # when `type` is part of the transform, rebuilds the cached
                # TypeModifiers so the new multipliers are actually live from
                # this point on.
                bl = self.session.blades.get(key)
                if bl is not None:
                    new_type = op.get("type")
                    new_name = op.get("name")
                    new_img  = op.get("image_url")
                    # Unknown may copy the gameplay of an awakening, but
                    # cannot become the source Bey or lose its phase artwork.
                    preserve_identity = unknown_rules.is_unknown(self.session, key)
                    if new_name and not preserve_identity:
                        bl["name"] = str(new_name)
                        bl["active_display_name"] = str(new_name)
                    if new_img and not preserve_identity:
                        bl["image_url"] = str(new_img)
                        bl["active_image_url"] = str(new_img)
                    if "asset_name" in op and not preserve_identity:
                        bl["active_asset_name"] = str(op["asset_name"])
                    if "is_awakened" in op:
                        bl["is_awakened"] = bool(op["is_awakened"])
                    if new_type:
                        bl["type"] = str(new_type)
                        gimmicks = getattr(self.session, "type_gimmicks", None)
                        if gimmicks is not None:
                            gimmicks.set_type(key, new_type)
                        try:
                            from cogs.abilities.type_system import TypeModifiers
                            type_mods = getattr(self.session, "type_mods", None)
                            if type_mods is not None:
                                stats = (getattr(self.session, "battle_stats", None) or {}).get(key)
                                type_mods[key] = TypeModifiers(bl, stats=stats)
                        except Exception:                # noqa: BLE001
                            pass
                    if not op.get("quiet"):
                        logs.append(f"🌌 **{ab_name}** — {bl.get('name', '?')} "
                                    f"awakens in a new form!")
            elif kind == "enter_eclipse_phase":
                self.eclipse_phase[key] = True
                logs.append(f"🌑 **{ab_name}** — Eclipse Thunderbird enters the Eclipse Phase! (+10% Attack, Ω Special unlocked!)")
            elif kind == "seal_eclipse_flight":
                sname = str(op.get("name") or "eclipse_flight")
                self.eclipse_sealed[key] = True
                self.eclipse_sealed[(key, sname)] = True
                self.eclipse_phase[key] = False
                logs.append(f"🔒 **{ab_name}** — Eclipse Flight has been permanently sealed for the remainder of the battle.")
            elif kind == "gain_obsession_stack":
                cur = self.obsession_stacks.get(key, 0)
                max_s = int(op.get("max_stacks", 5))
                if cur < max_s:
                    cur += 1
                    self.obsession_stacks[key] = cur
                dur = int(op.get("duration", 3))
                self.obsession_timer[key] = dur
                crit_pct = cur * float(op.get("crit_per_stack", 0.10))
                self.crit_chance_bonus[key] = crit_pct
                logs.append(
                    f"🩸 **{ab_name}** — Cerberus gains an Obsession stack! "
                    f"({cur}/{max_s} stacks, +{int(crit_pct * 100)}% Crit Chance, duration refreshed to {dur} rounds!)"
                )
            elif kind in ("critical_hit", "multi_hit_attack", "unleash_hound"):
                self.genetic.execute(kind, op, ab_name, key, logs)
            elif kind in ("reduce_enemy_crit_chance", "reduce_crit_damage_pct",
                          "attack_defense_pierce_pct"):
                pass  # Read dynamically via _passive_pct while the rule's conditions hold.
            elif kind == "queue_chain":
                self.session.chain_handler.queue(key, op.get("steps", []))
            elif kind == "disable_ability_2":
                from cogs.battle.unknown_org import active as divine_immune
                if divine_immune(self.session, okey):
                    continue
                self.ability_2_disabled[okey] = True
                logs.append(f"🚫 **{ab_name}** — enemy's 2nd ability disabled!")
            elif kind == "log":
                txt = str(op.get("text", ""))
                if (corruption.is_legacy(self.session, key) and corruption.is_corrupted(self.session, key)) and "Counter Break" in txt:
                    txt = txt.replace("Counter Break", corruption.CORRUPTED_MOVES[MOVE_SPECIAL])
                logs.append(txt)
            # unknown op: skip silently (forward-compat for new ops)

        return dmg_dealt, dmg_taken

    # =========================================================================
    #  Trigger dispatch
    # =========================================================================

    def _project_landed_rule(self, rid, rule, name, key, other, blade, move,
                             matchup, damage, counter, logs):
        """Project hit damage with local counters; defer rewards to HP commit."""
        delayed = []
        modifiers = {'bonus_damage', 'bonus_damage_pct', 'bonus_damage_stat',
                     'bonus_damage_enemy_hp_pct', 'damage_boost'}
        for original in rule.get('do', []):
            if not all(self._check(c, key, other, move, matchup)
                       for c in original.get('_if', [])):
                continue
            op = dict(original)
            op.pop('_if', None)
            kind = op.get('op')
            if kind in modifiers or kind == 'consume_stack_damage_pct':
                damage, counter = self._run_ops(dict(rule, do=[op]), name,
                    key, other, move, damage, counter, logs, matchup)
                if kind == 'consume_stack_damage_pct' and op.get('consume', True):
                    delayed.append({'op': 'reset_counter', 'name': op.get('name', f'{name}_stacks')})
                continue
            if kind == 'guaranteed_crit' and move == MOVE_ATTACK and not (op.get('special') or op.get('on_special')):
                turns = int(op.get('turns', op.get('value', 1)) or 1)
                self.attack_guaranteed_crit[key] = True
                delayed.append({'op': 'log', 'text': f"🎯 **{name}** — guaranteed CRIT!"})
                if turns > 1:
                    delayed.append({**op, 'turns': turns - 1})
                continue
            delayed.append(op)
            # Counter-dependent riders must see this candidate hit's counters
            # in authored order, without awarding them for a dodged hit.
            if kind == 'stacking_buff':
                token = (key, op.get('name', f'{name}_stacks'))
                from cogs.battle.azeroth import conquest_limit
                limit = conquest_limit(self.session, key, token[1], int(op.get('max', 99)))
                self.counters[token] = min(limit, self.counters.get(token, 0) + 1)
            elif kind in ('gain_counter', 'add_counter', 'stack_gain', 'reset_counter'):
                self._run_ops(dict(rule, do=[op]), name, key, other, move, 0, 0, [], matchup)
            elif kind == 'counter_burst' and op.get('reset', True):
                token = (key, op.get('name', 'stacks'))
                if self.counters.get(token, 0) >= int(op.get('at', 3)):
                    self.counters[token] = 0
        queued = dict(rule, do=delayed)
        if rule.get('once') == 'battle':
            self.once_fired.discard((key, rid))
            self.pending_hit_once.add((key, rid))
            queued['_landed_once'] = rid
        if rule.get('_cooldown_name'):
            token = rule['_cooldown_name']
            self.cooldowns.pop((key, token), None)
            queued['do'].append({'op': 'start_cooldown', 'name': token, 'turns': rule['cooldown']})
        self.staged_landed_ops.setdefault(key, []).append((
            queued, name, other, blade, move, matchup))
        return damage, counter

    def _fire(self, when: str, key: str, okey: str, blade: dict, move: str,
              matchup: str, dmg_dealt: int, dmg_taken: int,
              logs: list[str], *, repeat_hit: bool = False) -> tuple[int, int]:
        self._ensure_state()
        rules = self._rules_for(blade, key)
        canon_when = _TRIGGER_ALIASES.get(when, when)
        deferred = (canon_when in ('on_attack_hit', 'on_hit', 'on_any_hit') and
                    getattr(self.session, 'defer_landed_hit_effects', False) and
                    not any(rule.get('_chain') and _TRIGGER_ALIASES.get(rule.get('when'), rule.get('when')) == canon_when for _, rule in rules))
        real_counters = self.counters
        if deferred:
            self.counters = self.projected_hit_counters.setdefault(key, dict(real_counters))
            self.hit_counter_before.setdefault(key, dict(self.counters))
        try:
            for rid, rule in rules:
                if repeat_hit:
                    per_hit = bool(rule.get('per_hit', False))
                    if rule.get('once'):
                        continue
                    if canon_when == 'on_any_hit':
                        pass
                    elif per_hit and canon_when in ('passive', 'on_attack_hit', 'on_hit'):
                        pass
                    elif when == 'passive':
                        # Periodic state runs once per move; passive damage riders
                        # still apply to every authored Special/Attack hit.
                        rule = dict(rule, do=[op for op in rule.get('do', []) if
                            op.get('op') in ('bonus_damage', 'bonus_damage_pct',
                                             'bonus_damage_stat', 'damage_boost')])
                        if not rule['do']:
                            continue
                    else:
                        continue
                if not self._rule_fires(rid, rule, when, key, okey, move, matchup):
                    continue
                ab_name = rule.get('_name', blade.get('name', 'Ability'))
                if deferred and not rule.get('_chain'):
                    dmg_dealt, dmg_taken = self._project_landed_rule(rid, rule,
                        ab_name, key, okey, blade, move, matchup, dmg_dealt, dmg_taken, logs)
                else:
                    if rule.get('_avatar') and when not in ('setup', 'passive'):
                        purification.mark(self.session, key, ('skill', rule.get('_name')), logs)
                    dmg_dealt, dmg_taken = self._run_ops(rule, ab_name, key, okey,
                        move, dmg_dealt, dmg_taken, logs, matchup)
                    if rule.get('_chain'):
                        self.session.chain_handler.queue(key, rule['_chain'])
        finally:
            if deferred:
                self.counters = real_counters
        return dmg_dealt, dmg_taken

    # =========================================================================
    #  Public entry points (same contract as the old engine)
    # =========================================================================

    def setup(self, key: str, blade: dict) -> list[str]:
        """Battle-start: compile rules and fire the 'setup' trigger."""
        logs: list[str] = []
        for rid, rule in self._rules_for(blade, key):
            if rule.get("when") == "setup" and self._rule_fires(
                    rid, rule, "setup", key, self._other_key(key), "", ""):
                _, _ = self._run_ops(rule, rule.get("_name", "Ability"),
                                     key, self._other_key(key), "", 0, 0, logs)
        return logs

    def apply(
        self,
        mover_key:   str,
        other_key:   str,
        mover_blade: dict,
        other_blade: dict,
        move:        str,
        matchup:     str,
        dmg_dealt:   int,
        dmg_taken:   int,
        is_first_hit: bool = True,
        cumulative_dmg: int = 0,
        is_last_hit: bool = True,
        avatar_special_pending: bool = False,
        minimum_hit_damage: int = 0,
    ) -> tuple[int, int, list[str]]:
        """Route one move through the full generic trigger pipeline."""
        self._ensure_state()
        logs: list[str] = []
        from cogs.battle import requiem
        hit_move = requiem.damage_move(self.session, mover_key, move)
        partial_true = 0
        if is_first_hit:
            self.partial_true_attack.pop(mover_key, None)
            self.pending_critical_rewards.pop(mover_key, None)
            self.pending_lifesteal_hits[mover_key] = []
            self.pending_landed_hits[mover_key] = []
            self.pending_reflection_hits[mover_key] = []
            self.special_guaranteed_crit.pop(mover_key, None)
            self.attack_guaranteed_crit.pop(mover_key, None)
        if move == MOVE_SPECIAL and is_first_hit:
            generated = getattr(self, 'generated_special_damage', None)
            if generated is None:
                generated = self.generated_special_damage = {}
            generated[mover_key] = 0
        # Standard Specials defer their avatar bonus until all offensive
        # damage additions have completed. Direct zero-base DSL callers also
        # retain the generated-Special path introduced for Xeno.
        avatar_generated_special = (move == MOVE_SPECIAL and (
            avatar_special_pending or
            bool((mover_blade.get('special_move') or {}).get('non_damage'))))

        if move == MOVE_SPECIAL and is_first_hit:
            for _, rule in self._rules_for(mover_blade, mover_key):
                if rule.get("when") == "on_special":
                    for op in rule.get("do", []):
                        if op.get("op") == "purification_domain":
                            logs.extend(purification.open_domain(
                                self.session, mover_key, other_key, int(op.get("turns", 4))))
                            self.counters[(mover_key, "purifier_charge")] = 0

        # Cleared per hit. The defender's ops run AFTER the mover's crit has
        # already been multiplied into `dmg_dealt`, so "resist critical damage"
        # has no way to know a crit happened unless the crit says so. Reset
        # here rather than in __init__ so a crit on one hit cannot leak into
        # the next.
        self.last_hit_was_crit = False
        engine = getattr(self.session, "type_gimmicks", None)

        extended = getattr(self, "extended", None)
        if extended is not None:
            dmg_dealt = extended.before_hit(mover_key, dmg_dealt, is_first_hit)

        # Steps 1–4: buffs tick, ATK buffs & amp, invuln, shields (unchanged)
        dmg_dealt, dmg_taken, f_logs, mover_silenced = self.damage_filter.run(
            mover_key, other_key, mover_blade, other_blade,
            move, dmg_dealt, dmg_taken, is_first_hit=is_first_hit,
            matchup=matchup, is_last_hit=is_last_hit,
        )
        logs.extend(f_logs)

        evaded = dmg_dealt == 0 and any("EVADED" in l or "vanished" in l for l in f_logs)

        if not mover_silenced and not evaded:
            if is_first_hit and move == MOVE_ATTACK and dmg_dealt > 0:
                armed = self.primed_crit.pop(mover_key, 0)
                if armed:
                    self.guaranteed_crit_turns[mover_key] = max(
                        self.guaranteed_crit_turns.get(mover_key, 0), armed)
            if is_first_hit and move in (MOVE_ATTACK, MOVE_SPECIAL) and dmg_dealt > 0:
                primed_hit = self.primed_hit_bonus.pop(mover_key, 0)
                if primed_hit:
                    dmg_dealt += primed_hit
                    logs.append(f"🔆 Primed response released — +{primed_hit} damage!")
            # Mover offensive triggers
            dmg_dealt, dmg_taken = self._fire("passive", mover_key, other_key,
                                              mover_blade, move, matchup,
                                              dmg_dealt, dmg_taken, logs,
                                              repeat_hit=not is_first_hit)
            # threshold triggers (fire while condition holds)
            # `on_low_stability` and `on_gauge_full` join the threshold family
            # rather than getting dispatch sites of their own. Both read state
            # the engine can already see (`stability_below_pct`,
            # `gauge_at_least` are existing conditions), and both want "fire
            # while the condition holds", which is exactly what this loop
            # means. Firing on_gauge_full from StaminaManager.add_gauge — the
            # obvious-looking spot — is not possible without plumbing a
            # session backref into a manager built with `blades` only.
            for thr_trg in (("on_low_hp", "on_high_hp",
                            "on_low_stamina", "on_high_stamina",
                            "on_low_stability", "on_gauge_full") if is_first_hit else ()):
                dmg_dealt, dmg_taken = self._fire(thr_trg, mover_key, other_key,
                                                  mover_blade, move, matchup,
                                                  dmg_dealt, dmg_taken, logs)
            # full move × result matrix: on_attack_win / on_defense_loss / …
            mname = _MOVE_NAME.get(move)
            # `lose_grind` is what calc_damage returns when Defense loses to
            # Stamina — it is a loss. It was missing from this map, so `res`
            # came back None and BOTH on_defense_loss and on_any_loss were
            # skipped for that matchup. Across a 600-battle fuzz run,
            # on_defense_loss fired exactly zero times.
            res   = {"win": "win", "lose": "loss", "lose_grind": "loss",
                     "mirror": "mirror"}.get(matchup)
            if is_first_hit and mname and res:
                dmg_dealt, dmg_taken = self._fire(f"on_{mname}_{res}", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)
            if is_first_hit and matchup == "win":
                dmg_dealt, dmg_taken = self._fire("on_any_win", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)
            elif is_first_hit and matchup in ("lose", "lose_grind"):
                dmg_dealt, dmg_taken = self._fire("on_any_loss", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)
            if move == MOVE_ATTACK and dmg_dealt > 0:
                dmg_dealt, dmg_taken = self._fire("on_attack_hit", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs,
                                                  repeat_hit=not is_first_hit)
                dmg_dealt, dmg_taken = self._fire("on_any_hit", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs,
                                                  repeat_hit=not is_first_hit)
            if move == MOVE_SPECIAL and is_first_hit:
                before_special = dmg_dealt
                dmg_dealt, dmg_taken = self._fire("on_special", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)
                # Added avatar hits need the generated strike's raw payload,
                # not its zero authored seed or its already-mitigated result.
                generated = getattr(self, 'generated_special_damage', None)
                if generated is None:
                    generated = self.generated_special_damage = {}
                generated[mover_key] = max(0, dmg_dealt - before_special)
                # consume any primed one-shot bonus
                primed = self.primed_bonus.pop(mover_key, 0)
                if primed:
                    dmg_dealt += primed
                    logs.append(f"🔆 Primed energy released — +{primed} damage!")
            if move == MOVE_SPECIAL and is_last_hit:
                dmg_dealt, dmg_taken = self._fire("on_special_last_hit", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)
            if is_first_hit and matchup == "mirror":
                dmg_dealt, dmg_taken = self._fire("on_mirror", mover_key,
                                                  other_key, mover_blade, move,
                                                  matchup, dmg_dealt, dmg_taken, logs)

            if avatar_generated_special and dmg_dealt > 0:
                from cogs.battle import avatar_combat
                from cogs.battle.purification import effective_stats
                attack = effective_stats(self.session, mover_key).get('attack', 0)
                dmg_dealt, avatar_logs = avatar_combat.apply_ult_bonus(
                    self.session, mover_key, dmg_dealt, attack,
                    first_hit=is_first_hit)
                logs.extend(avatar_logs)

            # engine-side ability crit (crit_chance / crit_damage ops)
            p = self.crit_chance_bonus.get(mover_key, 0.0)
            if is_first_hit:
                p += self.tactical.crit_bonus(mover_key, move)
            p = max(0.0, p - self.incoming_crit_chance_reduction(other_key))
            if p > 0 and dmg_dealt > 0 and (matchup == "win" or self.obsession_stacks.get(mover_key, 0) > 0) \
                    and random.random() < min(0.95, p):
                mult = self.crit_damage_mult.get(mover_key, 1.5)
                eff_mult = self.mitigate_crit_multiplier(other_key, mult)
                dmg_dealt = math.ceil(dmg_dealt * eff_mult)
                self.last_hit_was_crit = True
                logs.append(f"🎯 **CRITICAL!** — damage ×{eff_mult:g}!")

        from cogs.battle.special_guard import guarded, reduce_special, special_pierce_pct
        # A hit floor belongs before guard and shields. Applying it after
        # mitigation would restore absorbed damage or defeat invulnerability.
        if move == MOVE_SPECIAL and dmg_dealt > 0 and minimum_hit_damage > 0:
            dmg_dealt = max(dmg_dealt, minimum_hit_damage)
        special = mover_blade.get("special_move") or {}
        special_pierce = special_pierce_pct(special) if move == MOVE_SPECIAL else 0.0
        if guarded(self.session, mover_key, other_key, move):
            dmg_dealt = reduce_special(
                self.session, mover_key, other_key, move, dmg_dealt,
                pierce_pct=special_pierce,
            )
            if is_first_hit:
                reduction_pct = 60.0 * (1.0 - special_pierce / 100.0)
                if special_pierce > 0:
                    logs.append(
                        f'🛡️ **Defense vs Special** — incoming Special damage reduced by '
                        f'**{reduction_pct:g}%** after **{special_pierce:g}% Defense pierce**!'
                    )
                else:
                    logs.append('🛡️ **Defense vs Special** — incoming Special damage reduced by **60%**!')

        if engine is not None:
            # Offensive effects have completed; type crit precedes defenses.
            og = getattr(self.session, "skills_manager", None) or getattr(self.session, "original_generation", None)
            negate_crit = bool(og and og.effect(other_key, "obsidian_barrier") and og.effect(other_key, "obsidian_barrier").get("negate_crit"))
            forced_special = bool(
                move == MOVE_SPECIAL
                and getattr(self, "special_guaranteed_crit", {}).get(mover_key, False)
            )
            forced_hit = bool(
                move == MOVE_ATTACK
                and getattr(self, "attack_guaranteed_crit", {}).pop(mover_key, False)
            )
            forced = self.guaranteed_crit_turns.get(mover_key, 0)
            natural = engine.critical_applies(mover_key, move)
            am = getattr(self.session, "attack_manager", None)
            crit_map = getattr(am, "_active_crit_hits", None) if am is not None else None
            crit_raw = None
            if move in (MOVE_ATTACK, MOVE_SPECIAL) and isinstance(crit_map, dict):
                crit_raw = crit_map.pop(mover_key, None) if is_last_hit else crit_map.get(mover_key)
            crit_hit = bool(crit_raw)
            crit_log_each = False
            if isinstance(crit_raw, tuple) and len(crit_raw) >= 2:
                crit_dmg_mult, crit_def_ignore = float(crit_raw[0]), float(crit_raw[1])
                crit_log_each = bool(crit_raw[2]) if len(crit_raw) >= 3 else False
            else:
                from cogs.battle.constants import CRITICAL_HIT_DAMAGE_MULT, CRITICAL_HIT_DEF_IGNORE
                crit_dmg_mult, crit_def_ignore = CRITICAL_HIT_DAMAGE_MULT, CRITICAL_HIT_DEF_IGNORE
            avatar_crit = False
            if move == MOVE_ATTACK and not natural and not forced and not forced_hit and not crit_hit:
                from cogs.battle import avatar_combat
                avatar_crit = avatar_combat.roll_extra_crit(
                    self.session, mover_key, False,
                    chance_reduction=self.incoming_crit_chance_reduction(other_key),
                )
            from cogs.battle import azeroth
            if negate_crit and (
                forced_special
                or (move == MOVE_ATTACK and (forced or forced_hit or crit_hit))
                or (move == MOVE_SPECIAL and crit_hit)
                or avatar_crit
                or natural
            ):
                self.last_hit_was_crit = False
                logs.append("🔮 **Obsidian Barrier** — negated enemy critical hit bonus damage!")
                if move == MOVE_ATTACK and forced:
                    self.guaranteed_crit_turns[mover_key] = max(0, forced - 1)
                if forced_special and is_last_hit:
                    self.special_guaranteed_crit.pop(mover_key, None)
            elif forced_special and not natural:
                eff_mult = self.mitigate_crit_multiplier(other_key, 2.0)
                dmg_dealt *= eff_mult
                self.last_hit_was_crit = True
                if dmg_dealt > 0:
                    logs.append(f"💥 **CRITICAL!** — Special strike! Damage ×{eff_mult:g}!")
                if is_last_hit:
                    self.special_guaranteed_crit.pop(mover_key, None)
            elif move == MOVE_ATTACK and (forced or forced_hit or avatar_crit) and not natural:
                eff_mult = self.mitigate_crit_multiplier(other_key, 2.0)
                dmg_dealt *= eff_mult
                self.last_hit_was_crit = True
                if avatar_crit and dmg_dealt > 0:
                    logs.append(f"💥 **Avatar** — critical strike! Damage ×{eff_mult:g}!")
                if forced:
                    self.guaranteed_crit_turns[mover_key] = max(0, forced - 1)
            elif move in (MOVE_ATTACK, MOVE_SPECIAL) and crit_hit and (
                not natural or (
                    move == MOVE_ATTACK
                    and azeroth.is_veyrath_bey(self.session, mover_key)
                )
            ):
                # Azeroth can land both independent effects: preserve the
                # already-active type Critical Strike before applying Hit.
                if natural:
                    before_crit = dmg_dealt
                    after_crit = engine.critical(mover_key, move, dmg_dealt, logs)
                    dmg_dealt = self.apply_incoming_crit_mitigation(
                        other_key, before_crit, after_crit
                    )
                    self.last_hit_was_crit = True
                eff_mult = self.mitigate_crit_multiplier(other_key, crit_dmg_mult)
                dmg_dealt *= eff_mult
                self.last_hit_was_crit = True
                if dmg_dealt > 0 and (is_first_hit or crit_log_each):
                    dmg_pct = int(round(eff_mult * 100))
                    def_pct = int(round(crit_def_ignore * 100))
                    logs.append(
                        f"  ⚡ **Critical Hit!** {mover_blade['name']} deals **{dmg_pct}% damage** and ignores **{def_pct}% Defense**!"
                    )
            else:
                before_crit = dmg_dealt
                after_crit = engine.critical(mover_key, move, dmg_dealt, logs)
                dmg_dealt = self.apply_incoming_crit_mitigation(other_key, before_crit, after_crit)
                self.last_hit_was_crit |= natural
                if move == MOVE_ATTACK and forced and natural:
                    self.guaranteed_crit_turns[mover_key] = max(0, forced - 1)
                if forced_special and is_last_hit:
                    self.special_guaranteed_crit.pop(mover_key, None)
            from cogs.battle import unknown_rules
            exclusive_crit = bool(crit_hit and not negate_crit and not natural and not (
                move == MOVE_ATTACK and (forced or forced_hit or avatar_crit)) and not forced_special)
            before_unknown = dmg_dealt
            dmg_dealt = unknown_rules.outgoing(self.session, mover_key, dmg_dealt)
            dmg_dealt = unknown_rules.vulnerability(
                self.session, other_key, dmg_dealt,
                critical_hit=exclusive_crit and self.last_hit_was_crit,
                critical_strike=self.last_hit_was_crit and not exclusive_crit)
            if dmg_dealt > before_unknown and self.last_hit_was_crit and unknown_rules.is_unknown(self.session, other_key):
                logs.append(f"🌑 **Unknown weakness** — critical damage +{70 if exclusive_crit else 50}%!")
            true = self.st.get_duration("true_damage_turns", mover_key) > 0
            from cogs.battle import veyrath
            fraction = veyrath.true_fraction(self.session, mover_key, move) if not true else 0.0
            contact_checked = bool(fraction and dmg_dealt > 0)
            if contact_checked:
                # Preserve exactly half the offensive hit. A single dodge or
                # invulnerable contact blocks both halves; only the ordinary
                # half passes through shields and defensive reduction.
                dmg_dealt, contact_logs = self.damage_filter.contact_gate(
                    mover_key, other_key, mover_blade, other_blade,
                    hit_move, dmg_dealt, is_first_hit)
                logs.extend(contact_logs)
                evaded = dmg_dealt == 0 and any("EVADED" in line for line in contact_logs)
                partial_true = math.floor(max(0, dmg_dealt) * max(0.0, min(1.0, fraction)))
                dmg_dealt -= partial_true
            # A nullified normal hit must not consume shields or invoke reflects.
            if engine.nullifies(mover_key, other_key, hit_move, true_damage=true):
                dmg_dealt = 0
                dmg_taken = 0
            dmg_dealt, defensive_logs = self.damage_filter.defensive(
                mover_key, other_key, mover_blade, other_blade,
                move, dmg_dealt, is_first_hit, **({"contact_checked": True} if contact_checked else {}))
            logs.extend(defensive_logs)
            evaded = evaded or (dmg_dealt == 0 and any("EVADED" in l for l in defensive_logs))

        # Defender reactive triggers (blocked only by evasion, not mover silence).
        # Include the converted portion so on_defend sees every contact and
        # on_take_damage sees true damage that bypassed the ordinary shield.
        if not evaded:
            reactive_damage = max(0, dmg_dealt) + max(0, partial_true)
            reactive_damage, dmg_taken = self._fire_defensive(
                other_key, mover_key, other_blade, hit_move, matchup,
                reactive_damage, dmg_taken, logs)
            # Defensive mitigation still applies to ordinary damage only.
            dmg_dealt = max(0, reactive_damage - partial_true)

        if engine is not None:
            special = mover_blade.get("special_move") or {}
            true = self.st.get_duration("true_damage_turns", mover_key) > 0 or (move == MOVE_SPECIAL and special.get("true_damage", False))
            bypass = (move == MOVE_SPECIAL and special.get("ignores_defense", False)) or self.st.get_duration("ignore_defense_turns", mover_key) > 0 or getattr(self.session, "_damage_bypass", {}).get(mover_key, False)
            # Shared normalization also feeds the Defense-button Special guard above.
            pierce = special_pierce if move == MOVE_SPECIAL else 0.0
            has_strike_override = natural or (
                move == MOVE_ATTACK and (forced or forced_hit or avatar_crit)
            ) or (
                move == MOVE_SPECIAL and forced_special
            )
            if move in (MOVE_ATTACK, MOVE_SPECIAL) and crit_hit and not negate_crit and not has_strike_override:
                pierce += crit_def_ignore * 100
            if move == MOVE_SPECIAL:
                pierce += self.special_pierce_pct.pop(mover_key, 0) + self.tactical.special_defense_pierce(mover_key)
            from cogs.battle import azeroth
            if move in (MOVE_ATTACK, MOVE_SPECIAL) and azeroth.is_veyrath_bey(self.session, mover_key):
                set_pierce = azeroth.defense_pierce(self.session, mover_key, other_key,
                                                  critical_hit=exclusive_crit, special=move == MOVE_SPECIAL)
                if move == MOVE_SPECIAL:
                    set_pierce = max(set_pierce, float(special.get("ignore_def_pct", 0)))
                pierce = min(azeroth.MAX_PIERCE * 100, max(pierce, set_pierce * 100))
            if not true and not bypass:
                dmg_dealt, logs = self.session.attack_manager._apply_passive_reduction(
                    other_key, other_blade, dmg_dealt, logs)
            dmg_dealt = engine.mitigate(mover_key, other_key, hit_move, dmg_dealt,
                                       true_damage=true, bypass_reduction=bypass,
                                       pierce_pct=pierce)
            if (pierce > 0 and not true and not bypass and engine.types[other_key] == 'defense'
                    and not azeroth.is_veyrath_bey(self.session, mover_key)):
                logs.append(f"  🗡️ **{mover_blade['name']}** cuts through **{min(100, pierce):g}%** of {other_blade['name']}'s Defense mitigation!")
            if engine.states[other_key].kinetic_counter_active and move == MOVE_ATTACK:
                # Do not add ordinary guard counter to the special exact-return.
                dmg_taken = 0

        if is_first_hit and move == MOVE_SPECIAL:
            purification.mark(self.session, mover_key, ("special",), logs)
        dmg_dealt = purification.amplify(self.session, mover_key, dmg_dealt, logs,
                                         first=is_first_hit, last=is_last_hit)

        # Draciel barriers absorb after normal mitigation, before HP commits.
        dmg_dealt = self.draciel.mitigate(
            mover_key, other_key, hit_move, dmg_dealt, logs,
            true_damage=self.damage_filter.is_true_damage(mover_key, move))
        dmg_dealt = self.dranzer.mitigate(other_key, hit_move, dmg_dealt, logs)

        from cogs.battle import requiem
        dmg_dealt = requiem.absorb(self.session, other_key, hit_move, dmg_dealt, logs)
        if partial_true:
            if dmg_dealt <= 0:
                self.damage_filter._break_charge_stacks(other_key, other_blade, logs)
            self.partial_true_attack[mover_key] = self.partial_true_attack.get(mover_key, 0) + partial_true
            dmg_dealt += partial_true

        # A rolled critical is not a landed hit. Reward only after final
        # avatar dodge/resistance and HP commit in AttackManager.
        if self.last_hit_was_crit and dmg_dealt > 0:
            self.pending_critical_rewards[mover_key] = True

        # Record per-hit rates; healing follows final dodge and HP commit.
        ls = self.lifesteal_pct.get(mover_key, 0.0)
        if ls and dmg_dealt > 0:
            self.pending_lifesteal_hits.setdefault(mover_key, []).append((dmg_dealt, ls))
        staged = self.staged_landed_ops.pop(mover_key, [])
        if dmg_dealt > 0:
            self.pending_landed_hits.setdefault(mover_key, []).append((dmg_dealt, staged))
        else:
            for rule, *_ in staged:
                if '_landed_once' in rule:
                    self.pending_hit_once.discard((mover_key, rule['_landed_once']))
            if mover_key in self.hit_counter_before:
                self.projected_hit_counters[mover_key] = self.hit_counter_before[mover_key]
        self.hit_counter_before.pop(mover_key, None)
        reflections = self.staged_reflections.pop(mover_key, [])
        if dmg_dealt > 0:
            self.pending_reflection_hits.setdefault(mover_key, []).append((dmg_dealt, reflections))

        # Chain resolution once per move
        if is_first_hit and not mover_silenced:
            logs.extend(self.session.chain_handler.resolve(
                mover_key, mover_blade, other_key, dmg_dealt))

        # Revival check — once, after the full move is projected
        if is_last_hit:
            logs.extend(self._check_revive(other_key, other_blade,
                                           dmg_dealt + cumulative_dmg,
                                           okey=mover_key, move=move,
                                           matchup=matchup))

        return dmg_dealt, dmg_taken, logs

    def _fire_defensive(self, dkey: str, akey: str, dblade: dict, move: str,
                        matchup: str, dmg_dealt: int, dmg_taken: int,
                        logs: list[str]) -> tuple[int, int]:
        """Defender-phase rules: on_defend (any attempt) + on_take_damage."""
        dmg_dealt, dmg_taken = self._fire("on_defend", dkey, akey, dblade,
                                          move, matchup, dmg_dealt, dmg_taken, logs)

        # Windowed reflect, opened by the `reflect_pct_turns` op. The plain
        # `reflect_pct` op can only fire from a rule that is already running,
        # which cannot express "whoever hits me over the next N turns eats a
        # counter" — the rule would have to know in advance that it was going
        # to be attacked. Applied here, on the real incoming hit, so the
        # counter is a percentage of what actually landed.
        # Mitigation first: a reflect is "a percentage of that hit", and the
        # hit is what gets through, so the window has to shrink it before the
        # counter is computed off it.
        rwin = (getattr(self, "resist_windows", None) or {}).get(dkey)
        if rwin and dmg_dealt > 0 and rwin[1] > 0:
            try:
                soak = math.ceil(dmg_dealt * float(rwin[0]) / 100)
            except (TypeError, ValueError):              # noqa: BLE001
                soak = 0
            if soak > 0:
                before_soak = dmg_dealt
                dmg_dealt = max(0, dmg_dealt - soak)
                logs.append(f"  🛡️ **Braced** — {int(rwin[0])}% absorbed "
                            f"({before_soak} → {dmg_dealt})!")

        win = (getattr(self, "reflect_windows", None) or {}).get(dkey)
        if win and dmg_dealt > 0 and win[1] > 0:
            try:
                ref = math.ceil(dmg_dealt * float(win[0]) / 100)
            except (TypeError, ValueError):              # noqa: BLE001
                ref = 0
            if ref > 0:
                if getattr(self.session, 'defer_landed_hit_effects', False):
                    self.staged_reflections.setdefault(akey, []).append(('reflect_pct', float(win[0]), 'Counter Stance'))
                else:
                    dmg_taken += ref
                    logs.append(f"  🪞 **Counter Stance** — {int(win[0])}% of that "
                                f"hit comes straight back ({ref})!")

        if dmg_dealt > 0:
            dmg_dealt, dmg_taken = self._fire("on_take_damage", dkey, akey, dblade,
                                              move, matchup, dmg_dealt, dmg_taken, logs)
        return dmg_dealt, dmg_taken

    def _check_revive(self, key: str, blade: dict, incoming: int,
                       okey: str = "", move: str = "",
                       matchup: str = "") -> list[str]:
        logs: list[str] = []
        from cogs.battle.purification import hp_healing_locked
        from cogs.battle.turbo_wings import active as wings_active
        if incoming <= 0 or wings_active(self.session, key) or hp_healing_locked(self.session, key):
            return logs
        # Revival is armed by the 'revive'/'revive_pct' ops; fires when HP
        # would hit 0. Flat and percentage grants stack into one HP total.
        if self.session.hp.get(key, 0) - incoming <= 0 and not self.st.revival_used.get(key):
            hp = self.revive_pool.get(key, 0)
            pct = self.revive_pool_pct.get(key, 0.0)
            if pct > 0:
                max_hp = self.session.max_hp_per_player.get(key) or self.session.max_hp or 0
                hp += math.ceil(max_hp * pct / 100)
            if hp > 0:
                self.st.revival_used[key] = True
                # counteract the lethal blow: restore to `hp` after damage lands
                hp = purification.heal_amount(self.session, key, hp)
                self.session.hp[key] = incoming + hp
                logs.append(f"⚡ **{blade.get('name','?')}** REFUSES to fall — revived with {hp} HP!")
                # The rest of a revival bundle (stamina, cleanse, buffs,
                # counters...) is ordinary DSL ops on the blade's own
                # on_would_burst rule, run through the normal dispatcher —
                # not more hardcoded logic here.
                self._fire("on_would_burst", key, okey, blade, move, matchup,
                          0, 0, logs)
        return logs

    def tick_dmg_amps(self) -> list[str]:
        """Expire timed dmg_amp grants and undodgeable windows.

        Called once per round by the session.
        """
        logs: list[str] = []
        # getattr rather than direct access: this is called every round from
        # the session, and an engine built by an older path (or a harness) must
        # not take a whole battle down over a missing bookkeeping dict.
        undodgeable = getattr(self, "undodgeable_turns", None)
        if undodgeable:
            for key, turns in list(undodgeable.items()):
                left = int(turns) - 1
                if left > 0:
                    undodgeable[key] = left
                else:
                    undodgeable.pop(key, None)
        windows = getattr(self, "reflect_windows", None)
        if windows:
            for key, entry in list(windows.items()):
                try:
                    entry[1] = int(entry[1]) - 1
                except (TypeError, ValueError, IndexError):   # noqa: BLE001
                    windows.pop(key, None)
                    continue
                if entry[1] <= 0:
                    windows.pop(key, None)
                    logs.append("  ⏳ The counter stance drops.")

        rwindows = getattr(self, "resist_windows", None)
        if rwindows:
            for key, entry in list(rwindows.items()):
                try:
                    entry[1] = int(entry[1]) - 1
                except (TypeError, ValueError, IndexError):   # noqa: BLE001
                    rwindows.pop(key, None)
                    continue
                if entry[1] <= 0:
                    rwindows.pop(key, None)
                    logs.append("  ⏳ The brace wears off.")

        # `ability_amp` windows expire here too — one sweep, one place, so a
        # new timed mechanism cannot be added without an expiry by accident.
        amps = getattr(self, "ability_amp", None)
        if amps:
            for key, entry in list(amps.items()):
                try:
                    entry[1] = int(entry[1]) - 1
                except (TypeError, ValueError, IndexError):   # noqa: BLE001
                    amps.pop(key, None)
                    continue
                if entry[1] <= 0:
                    amps.pop(key, None)
                    logs.append("  ⏳ The amplified kit settles back down.")
        if not getattr(self, "timed_dmg_amps", None):
            return logs
        still: list[list] = []
        for entry in self.timed_dmg_amps:
            entry[2] -= 1
            if entry[2] > 0:
                still.append(entry)
            else:
                # Subtract exactly what was granted. add_dmg_amp is a running
                # total shared with permanent grants, so it must never be
                # zeroed wholesale — a blade with both would lose the permanent
                # one too.
                self.st.dmg_amp_stacks[entry[0]] = max(
                    0.0, self.st.dmg_amp_stacks.get(entry[0], 0.0) - entry[1])
                logs.append(f"  ⏳ Overdrive fades — damage amp "
                            f"-{int(entry[1] * 100)}%.")
        self.timed_dmg_amps = still
        return logs

    def _tick_zones(self) -> list[str]:
        """Advance every open zone one round, discharging when it is due.

        The strikes are spread across the window rather than fired every
        round: a zone that stands for 8 rounds and hits 4 times should land
        on rounds 2, 4, 6 and 8, not exhaust itself in the first four and
        then sit there doing nothing for the rest of its life.

        Damage is applied straight to the target's HP rather than routed
        through `apply()`. A zone tick has no attacker move, no matchup and
        no defender phase — pushing it through the move pipeline would fire
        every on-hit trigger in the game for something nobody swung.
        """
        logs: list[str] = []
        if not getattr(self, "zones", None):
            return logs

        still: list[dict] = []
        for z in self.zones:
            z["left"] -= 1
            elapsed = z["turns"] - z["left"]
            # How many strikes SHOULD have landed by now, given how far
            # through the window we are. Firing on the difference keeps the
            # spacing even for any turns/hits pair without a schedule table.
            due = (elapsed * z["hits"]) // z["turns"]
            while z["fired"] < due:
                before = (z["total"] * z["fired"]) // z["hits"]
                z["fired"] += 1
                # Carved out of the running total, so the strikes always sum
                # to exactly `total` however awkwardly it divides.
                dmg = (z["total"] * z["fired"]) // z["hits"] - before
                tgt = z["target"]
                if tgt in self.session.hp:
                    self.dranzer.terminal(tgt, dmg, logs)
                    logs.append(f"{z['emoji']} **{z['name']}** — the zone "
                                f"strikes for {dmg}! "
                                f"({z['fired']}/{z['hits']})")
            if z["left"] > 0:
                still.append(z)
            else:
                logs.append(f"{z['emoji']} **{z['name']}** — the zone fades.")
        self.zones = still
        return logs

    def tick_extras(self) -> list[str]:
        """Expire timed_modes (transforms) and decrement cooldowns.

        Called once per round, alongside tick_dmg_amps() — kept as its own
        method rather than folded into that one because the two mechanisms it
        sweeps (a mode with an optional finale, and a plain cooldown counter)
        didn't exist when tick_dmg_amps was written and don't share its
        per-entry shape.
        """
        logs: list[str] = purification.tick(self.session)
        extended = getattr(self, "extended", None)
        if extended is not None:
            logs.extend(extended.tick())
        genetic = getattr(self, "genetic", None)
        if genetic is not None:
            logs.extend(genetic.tick())
        cooldowns = getattr(self, "cooldowns", None)
        if cooldowns:
            for ck, turns in list(cooldowns.items()):
                left = int(turns) - 1
                if left > 0:
                    cooldowns[ck] = left
                else:
                    cooldowns.pop(ck, None)

        # Purification cover running out. Announced, because the window
        # closing is the moment the ward can trigger again — the player needs
        # to know they are exposed and that the next debuff pays out.
        for wk, left in list(getattr(self, "ward_turns", {}).items()):
            left = int(left) - 1
            if left > 0:
                self.ward_turns[wk] = left
            else:
                self.ward_turns.pop(wk, None)
                cfg = self.ward_cfg.get(wk) or {}
                logs.append(f"✨ **{cfg.get('name', 'Ward')}** — protection "
                            f"fades. It can purify again.")

        logs.extend(self._tick_zones())
        self.eclipse_phase.clear()

        for k in list(getattr(self, "obsession_timer", {}).keys()):
            if self.obsession_stacks.get(k, 0) > 0:
                self.obsession_timer[k] -= 1
                if self.obsession_timer[k] <= 0:
                    self.obsession_stacks[k] = 0
                    self.obsession_timer.pop(k, None)
                    self.crit_chance_bonus[k] = 0.0
                    logs.append("⏳ **Killing Frenzy** — Obsession stacks have expired!")

        for k in list(getattr(self, "clone_duration", {}).keys()):
            if self.unleash_hound_active.get(k, False):
                self.clone_duration[k] -= 1
                if self.clone_duration[k] <= 0:
                    self.unleash_hound_active[k] = False
                    self.clone_duration.pop(k, None)
                    logs.append("🐺 **Unleash the Hound** — The shadow clones disperse back into the shadows.")

        if getattr(self, "timed_stamina_cost_increases", None):
            still_costs: list[list] = []
            sm = getattr(getattr(self, "session", None), "stamina_manager", None)
            for entry in self.timed_stamina_cost_increases:
                entry[2] -= 1
                if entry[2] > 0:
                    still_costs.append(entry)
                elif sm is not None and hasattr(sm, "cost_increase"):
                    cur_inc = float(sm.cost_increase.get(entry[0], 0.0) or 0.0)
                    sm.cost_increase[entry[0]] = max(0.0, round(cur_inc - float(entry[1]), 4))
            self.timed_stamina_cost_increases = still_costs

        if not getattr(self, "timed_modes", None):
            return logs
        still: list[dict] = []
        for entry in self.timed_modes:
            entry["turns"] -= 1
            if entry["turns"] > 0:
                still.append(entry)
                continue
            key = entry["key"]
            # Only revert/pay off if the mode wasn't already changed by
            # something else in the meantime — a stale timer firing its
            # finale on top of an unrelated later mode would be a bug, not a
            # feature.
            if self.modes.get(key) != entry["mode"]:
                continue
            self.modes[key] = entry["revert_to"]
            logs.append(f"  🔁 **{entry['ab_name']}** — {entry['mode']} fades.")
            if entry["on_expire"]:
                okey = self._other_key(key)
                self._run_ops({"do": entry["on_expire"]}, entry["ab_name"],
                              key, okey, "", 0, 0, logs)
        self.timed_modes = still
        return logs

    # ── Per-hit proc (multi-hit specials / attack) ────────────────────────────
    def process_hit_proc(self, key: str, blade: dict, okey: str,
                         hit_dmg: int, *, move: str = MOVE_SPECIAL) -> tuple[int, list[str]]:
        logs: list[str] = []
        # Fire `on_hit` on each sub-hit; `on_any_hit` fires here for Specials
        # (for Attacks, `on_any_hit` runs inside `apply()` with full matchup/deferral).
        hit_dmg, _ = self._fire("on_hit", key, okey, blade, move, "win",
                                hit_dmg, 0, logs)
        if move == MOVE_SPECIAL:
            hit_dmg, _ = self._fire("on_any_hit", key, okey, blade, move, "win",
                                    hit_dmg, 0, logs)
        return hit_dmg, logs

    # ── Generic primed one-shot bonus (old solar-flare contract) ─────────────
    def consume_solar_flare(self, key: str, blade: dict) -> tuple[int, list[str]]:
        bonus = self.primed_bonus.pop(key, 0)
        if bonus:
            return bonus, [f"🔆 Primed energy released — +{bonus} damage!"]
        return 0, []

    # ── Per-round ticks (called by session) ──────────────────────────────────
    def apply_stamina_regen(self, key: str) -> list[str]:
        logs: list[str] = []
        amt = self.regen_per_turn.get(key, 0)
        if amt:
            try:
                sm  = self.session.stamina_manager
                cap = getattr(sm, "max_stamina", {}).get(key, 15) or 15
                sm.stamina[key] = round(min(float(cap),
                                            sm.stamina.get(key, 0) + amt), 2)
                logs.append(f"🔋 Regenerated {amt:g} stamina.")
                self.stamina_regen_applied_this_round[key] = (
                    self.stamina_regen_applied_this_round.get(key, 0.0) + amt
                )
            except Exception:
                pass
        return logs

    def apply_dot_tick_extras(self, key: str, blade: dict) -> list[str]:
        logs: list[str] = []
        # generic HP regen op + turn_start rules
        amt = self.hp_regen_per_turn.get(key, 0)
        if amt:
            self._heal(key, amt, logs, blade.get("name", "Regen"))
        _, _ = self._fire("turn_start", key, self._other_key(key), blade,
                          "", "", 0, 0, logs)
        _, _ = self._fire("turn_end", key, self._other_key(key), blade,
                          "", "", 0, 0, logs)
        return logs

    # ── Pre-battle choice stubs (mode blades declare via rules/UI later) ─────
    def needs_pre_battle_choice(self, key: str) -> bool:
        return False

    # ── Compat helpers used by defense_manager ───────────────────────────────
    def _get_buf_bonus(self, key: str, stat: str) -> int:
        """Current buff bonus for a stat (delegates to StatusManager)."""
        return self.st.get_buff_bonus(key, stat)

    def get_shatter_defense_reduction(self, key: str, ab: dict) -> int:
        """Defense reduction from accumulated shatter stacks (legacy field
        shape ``ab["shatter"]`` still honoured; stacks live in StatusManager)."""
        stacks = self.shatter_stacks.get(key, 0)
        if stacks <= 0:
            return 0
        shat = ab.get("shatter", {}) if isinstance(ab, dict) else {}
        per  = shat.get("defense_reduction_per_stack", 5)
        cap  = shat.get("max_defense_reduction", 50)
        return min(stacks * per, cap)

    # ── Passive properties read straight off the blade ────────────────────────
    #
    # These two are read from the ability list at the moment they matter rather
    # than granted by a trigger, for the same reason `get_shatter_defense_
    # reduction` is: they describe what the blade IS in this form, not
    # something that happens to it. Routing them through a trigger would make
    # them depend on whether the owner's ability fired before or after the
    # damage it is supposed to modify — an ordering question with no good
    # answer inside a single round.

    def _passive_pct(self, key: str, blade: dict, want_op: str) -> float:
        """Sum the values of every `want_op` on this blade, amp included."""
        total = 0.0
        silenced = getattr(getattr(self, "st", None), "is_silenced", None)
        if callable(silenced) and silenced(key):
            return 0.0
        for _rid, rule in self._rules_for(blade, key):
            if rule.get('when') not in ('passive', 'setup'):
                continue
            if not all(self._check(c, key, self._other_key(key), '', '')
                       for c in rule.get('if', [])):
                continue
            for op in rule.get("do") or []:
                if op.get("op") != want_op:
                    continue
                try:
                    total += float(self._amped(key, op, op.get("value", 0)))
                except (TypeError, ValueError):          # noqa: BLE001
                    continue
        return total

    def pierce_pct(self, key: str, blade: dict) -> float:
        """How much of the defender's DEF this blade ignores, 0–100.

        Deliberately separate from `ignore_defense`, which zeroes DEF outright
        AND nullifies the opponent's counter. Partial pierce does neither of
        those things — it shaves the stat and leaves the counter alone, so a
        50% pierce is half of a full pierce rather than most of one.
        """
        return max(0.0, min(100.0, self._passive_pct(key, blade,
                                                     "ignore_defense_pct")))

    def attack_defense_pierce_pct(self, key: str, blade: dict) -> float:
        """Literal DEF-stat penetration on normal Attacks, not Specials."""
        return max(0.0, min(95.0, self._passive_pct(
            key, blade, "attack_defense_pierce_pct")))

    def counter_damage_pct(self, key: str, blade: dict) -> float:
        """Extra percent this blade adds to a counter it lands."""
        return max(0.0, self._passive_pct(key, blade, "counter_damage_pct"))

    def _incoming_crit_pct(self, defender_key: str, op_name: str) -> float:
        """Read fractional crit-mitigation op (0.0-1.0) off defender's active rules."""
        if not defender_key:
            return 0.0
        self._ensure_state()
        blade = (getattr(self.session, "blades", None) or {}).get(defender_key)
        if not blade:
            return 0.0
        raw = self._passive_pct(defender_key, blade, op_name)
        if raw > 1.0:
            raw /= 100.0
        return max(0.0, min(1.0, raw))

    def incoming_crit_chance_reduction(self, defender_key: str) -> float:
        """Absolute crit-chance reduction (0.0-1.0) applied against attackers."""
        return self._incoming_crit_pct(defender_key, "reduce_enemy_crit_chance")

    def incoming_crit_damage_reduction(self, defender_key: str) -> float:
        """Fractional reduction (0.0-1.0) applied to incoming bonus crit damage."""
        return self._incoming_crit_pct(defender_key, "reduce_crit_damage_pct")

    def mitigate_crit_multiplier(self, defender_key: str, mult: float) -> float:
        """Scale down only the bonus crit portion (> 1.0) by defender's crit-damage mitigation."""
        red = self.incoming_crit_damage_reduction(defender_key)
        if red <= 0.0 or mult <= 1.0:
            return float(mult)
        return 1.0 + (float(mult) - 1.0) * (1.0 - red)

    def apply_incoming_crit_mitigation(
        self, defender_key: str, base_dmg: float, crit_dmg: float
    ) -> float:
        """Reduce incoming bonus crit damage (crit_dmg - base_dmg) by defender mitigation."""
        red = self.incoming_crit_damage_reduction(defender_key)
        if red <= 0.0 or crit_dmg <= base_dmg:
            return crit_dmg
        return base_dmg + (crit_dmg - base_dmg) * (1.0 - red)

    def check_awakening_thresholds(self, logs: list[str]) -> None:
        """Trigger low-HP `evolve_form` rules immediately once HP drops below threshold."""
        self._ensure_state()
        blades = getattr(self.session, "blades", None) or {}
        hp_map = getattr(self.session, "hp", None) or {}
        for key, blade in list(blades.items()):
            if hp_map.get(key, 0) <= 0 or blade.get("has_awakened"):
                continue
            if self.st is not None and callable(getattr(self.st, "is_silenced", None)) and self.st.is_silenced(key):
                continue
            okey = self._other_key(key)
            for rid, rule in self._rules_for(blade, key):
                if rule.get("when") != "on_low_hp":
                    continue
                if not any(isinstance(op, dict) and op.get("op") == "evolve_form" for op in (rule.get("do") or [])):
                    continue
                if self._rule_fires(rid, rule, "on_low_hp", key, okey, "", ""):
                    ab_name = rule.get("_name", blade.get("name", "Ability"))
                    self._run_ops(rule, ab_name, key, okey, "", 0, 0, logs)

    def _compiled_for(self, blade: dict) -> list:
        """Compiled rules for a blade, tolerating anything unexpected."""
        try:
            return self._rules_for(blade or {}) or []
        except Exception:                                # noqa: BLE001
            return []

    def resolve_pre_battle_choice(self, key: str, mode: str) -> list[str]:
        self.modes[key] = mode
        return [f"🔁 Mode set: {mode}"]

    # ── misc ──────────────────────────────────────────────────────────────────
    def _other_key(self, key: str) -> str:
        hp = getattr(self.session, "hp", {}) or {}
        for k in hp:
            if k != key:
                return k
        return "e" if key == "p" else "p"
