"""
battle/stamina_manager.py
-------------------------
Dedicated Stamina Manager.

Centralises all stamina cost deduction, passive regen, action recovery,
and the Special Gauge. No damage or ability logic lives here.

Action Stamina Costs
--------------------
  Attack  = 1.5
  Defense = 1.5
  Stamina = 0   (the action earns stamina instead)
  Charge  = 1.0 (fills Special Gauge by +50)
  Special = 3.0

Special Gauge
-------------
The gauge fills during battle:
  • Attacking       → +GAUGE_PER_ATTACK
  • Defending       → +GAUGE_PER_DEFENSE
  • Using Stamina   → +GAUGE_PER_STAMINA
  • Taking damage   → +GAUGE_PER_DMG_TAKEN
  • Using Charge    → +GAUGE_PER_CHARGE (50 flat)

Special is unlocked at gauge >= SPECIAL_GAUGE_MAX (150).
Using Special resets the gauge to 0.
"""

import math
import random
from . import button_profile
from .constants import (
    MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_SPECIAL, MOVE_CHARGE,
    SPECIAL_GAUGE_MAX,
    STAMINA_COST_MAX, STAMINA_COST_MIN, STAMINA_COST_STAT_WEIGHT,
)


# ── Per-action stamina costs ──────────────────────────────────────────────────
# Raised alongside the per-bey bar below. Bars now run ~13 at a low stamina stat
# to ~26 at a maxed one, where they used to be a flat 15 for everybody; leaving
# costs at the old 1.5/3.0 would have meant nobody ever runs out and the whole
# stamina economy quietly stops existing. These are scaled so a BASELINE bey
# gets about the same number of actions before exhaustion as it does today,
# while a stamina blade genuinely gets more out of its stat.
STAMINA_COST: dict[str, float] = {
    MOVE_ATTACK:  2.2,
    MOVE_DEFENSE: 2.2,
    MOVE_STAMINA: 0.0,   # the action earns stamina instead
    MOVE_CHARGE:  1.5,
    MOVE_SPECIAL: 4.4,
}

# ── Maximum battle stamina ────────────────────────────────────────────────────
# THE BUG THIS REPLACES: this used to be a flat 15.0 for every blade, and
# starting stamina was `3 + stat * 0.05` clamped to it — so any bey with a
# stamina stat of 240 or more started at exactly 15. At level 100 nearly every
# bey is over 240, which meant every maxed bey had an identical stamina bar and
# the stamina stat stopped paying entirely partway up the level curve.
#
# The bar is now derived per bey, so the stat keeps mattering all the way to
# level 100 and a stamina blade visibly out-lasts an attack blade.
STAMINA_MAX_BASE     = 11.0   # bar for a bey with no stamina stat at all
STAMINA_MAX_PER_STAT = 0.05   # +1 bar per 20 stat
STAMINA_MAX_CEILING  = 30.0   # hard stop, so no future stat curve runs away

# Kept as the legacy name at its legacy value. Nothing in the manager uses it
# any more — it is the fallback for display code that has no per-player bar to
# read, and boss_ai keeps its own copy for boss fighters.
STAMINA_MAX = 15.0


def max_stamina_for(sta_stat: float) -> float:
    """The battle stamina ceiling for a bey with this stamina stat."""
    raw = STAMINA_MAX_BASE + max(0.0, float(sta_stat)) * STAMINA_MAX_PER_STAT
    return round(min(STAMINA_MAX_CEILING, raw), 2)

# ── Stamina action heal tuning ────────────────────────────────────────────────
# Base heal = ceil(sta_stat × STAMINA_HEAL_RATIO)
# Tuned to 0.7 (Stamina System Update):
# At STA 80:  56 HP base
# At STA 100: 70 HP base
# At STA 120: 84 HP base
# Low HP bonus (below 40% HP) scales up to ×1.2 on top of this.
# If the opponent ATTACKS (or uses Special) during your Stamina move,
# the final heal is cut by 50% (interrupted heal).
STAMINA_HEAL_RATIO = 0.7
STAMINA_HEAL_MIN   = 20    # floor so even low-STA blades always get something
STAMINA_HEAL_INTERRUPT_MULT = 0.5  # heal multiplier when attacked mid-heal

# ── Stamina action recovery tuning ────────────────────────────────────────────
# Stamina restored by the Stamina move. This used to be a flat +3 for everyone,
# with a comment claiming "stat scaling lives in starting stamina" — which was
# exactly the part that got clamped to 15 and stopped scaling. It scales here
# now, so a stamina blade recovers faster as well as holding more.
# Stamina-type bonus (+1) stacks on top when type advantage is active.
STAMINA_RECOVERY_BASE     = 3.0
STAMINA_RECOVERY_PER_STAT = 0.012   # +1.2 recovery per 100 stat

# ── Passive regen tuning ──────────────────────────────────────────────────────
# A small per-round trickle so a bey is never permanently stranded at zero.
# Deliberately far below the Stamina move's recovery: this is a floor against
# lockout, not an alternative to actually spending a turn recovering.
STAMINA_REGEN_BASE     = 0.08
STAMINA_REGEN_PER_STAT = 0.0008     # +0.08 per 100 stat

# ── Starting stamina tuning ───────────────────────────────────────────────────
# Battle-start stamina = START_BASE + (sta_stat × START_PER_STAT), clamped to
# the bey's OWN ceiling (max_stamina_for) rather than a global 15.
# Continuous per-point scaling: 1 stat = 0.05 stamina, so 20 stat = +1.
# At STA 1: 3.05 | STA 100: 8 | STA 240: 15 | STA 400: 23 — no longer flat-topped.
STAMINA_START_BASE     = 0
STAMINA_START_PER_STAT = 0.05


class StaminaManager:
    """Manages stamina and the special gauge for both players in a BattleSession."""

    def __init__(self, blades: dict[str, dict], effective_stats: dict[str, dict] | None = None):
        self._blades = blades
        # Modified stats (base + parts + avatar + level mult) supplied by the
        # session. When present these override raw blade["stats"] for all
        # stamina-stat reads so boosted blades get their real values.
        self._eff: dict[str, dict] = effective_stats or {}
        # Per-player max stamina, derived from each bey's own stamina stat.
        # Must be built BEFORE self.stamina: starting stamina clamps to it.
        self.max_stamina: dict[str, float] = {
            key: max_stamina_for(self._sta_stat(key)) for key in blades
        }
        self.stamina: dict[str, float] = {
            key: self._initial_stamina(self._sta_stat(key), self.max_stamina[key])
            for key in blades
        }
        # Special Gauge (0–150), keyed by player ID string
        self.gauge: dict[str, int] = {key: 0 for key in blades}
        # Stamina-loss resistance (0–0.9), set by abilities via the
        # `stamina_cost_reduction` op at battle setup. Applied to per-move
        # costs here and to enemy drains inside AbilityEngine.
        self.drain_reduction: dict[str, float] = {key: 0.0 for key in blades}
        # The opposite: a SURCHARGE on this player's own move costs, set by the
        # `stamina_cost_increase` op. This is the drawback half of an ability
        # that buys damage with endurance — `drain_reduction` clamps to
        # 0.0–0.9 and can only ever make costs cheaper, so a negative value
        # there is silently swallowed and the drawback never exists.
        # Applies only to the moves listed in `cost_increase_moves`; the
        # default is Attack and Special, never the Stamina recovery move.
        self.cost_increase: dict[str, float] = {key: 0.0 for key in blades}
        # A FLAT surcharge in stamina points, added after the percentage one.
        # A percentage cannot express "+0.2 stamina per stack": 0.2 of the
        # 2.2 Attack cost is one number and 0.2 of the 4.4 Special cost is
        # another, and a stacking drawback has to be the same size every time
        # it stacks or the player cannot reason about it.
        self.cost_increase_flat: dict[str, float] = {key: 0.0 for key in blades}
        self.cost_increase_moves: dict[str, tuple[str, ...]] = {
            key: (MOVE_ATTACK, MOVE_SPECIAL) for key in blades
        }
        self.consecutive_defense: dict[str, int] = {key: 0 for key in blades}

    # ── Stat helper ───────────────────────────────────────────────────────────

    def _sta_stat(self, key: str) -> int:
        """Player's stamina stat — modified (parts/avatar/level) if available."""
        eff = self._eff.get(key)
        if eff and "stamina" in eff:
            return max(0, float(eff.get("stamina", 0)))
        return max(0, int(self._blades.get(key, {}).get("stats", {}).get("stamina", 0)))

    # ── Initialisation helper ─────────────────────────────────────────────────

    @staticmethod
    def _initial_stamina(sta_stat: int, ceiling: float | None = None) -> float:
        """Battle-start stamina = stamina stat / 20, clamped to `ceiling`.

        Continuous scaling — every single stat point counts (1 = +0.05).
        Rounded to 2 decimals so every single point shows.

        `ceiling` is the bey's OWN maximum. It used to be the global 15, which
        is what made every bey above 240 stamina start identically.
        """
        cap = max_stamina_for(sta_stat) if ceiling is None else float(ceiling)
        from .combat_rules import starting_stamina
        return starting_stamina(float(sta_stat), cap)

    def cap_for(self, key: str) -> float:
        """This player's stamina ceiling. Falls back to the legacy flat max."""
        return float(self.max_stamina.get(key, STAMINA_MAX))

    # ── Public: cost deduction ────────────────────────────────────────────────

    def _scaled_cost(self, key: str, move: str, base: float) -> float:
        """Attack/Defense cost scaled by the stat that button actually uses.

        Attack and Defense both cost a flat 2.2 for every blade in the game,
        so a 500-Attack monster paid exactly what a 47-Attack starter paid and
        stacking a stat cost nothing anywhere in the economy.

        The scaling is a RATIO against the blade's own stamina stat, not an
        absolute curve, and that is the load-bearing choice. A flat per-point
        version (`2.2 + (stat - median) * 0.012`) was measured against the
        real roster and rejected: by level 100 every maxed blade pins the
        ceiling and converges on one clamped cost — the same "the stat stops
        paying partway up the curve" failure the STAMINA_MAX_* block above
        already had to fix once. Because both stats grow together the ratio is
        level-invariant, so Blood Dragon pays 3.25 at level 1 and 3.38 at 100.

        It also says something the flat version cannot: stamina is the stat
        that lets you USE your other stats. Dead Phoenix and Drakoryn have all
        but identical Defense (189 vs 190), but Dead Phoenix's much larger
        stamina stat lets it defend for 2.45 where Drakoryn pays 3.48.
        """
        if move not in (MOVE_ATTACK, MOVE_DEFENSE) or base <= 0:
            return base
        if STAMINA_COST_STAT_WEIGHT <= 0:
            return base
        stats = (self._blades.get(key) or {}).get("stats") or {}
        stat = float(stats.get(
            "attack" if move == MOVE_ATTACK else "defense", 0) or 0)
        sta = float(stats.get("stamina", 0) or 0)
        if stat <= 0 or sta <= 0:
            # A blade with no stamina stat would divide by zero; one with no
            # attack/defense stat has nothing to scale. Both keep the flat cost.
            return base
        scaled = base * (1 + STAMINA_COST_STAT_WEIGHT * (stat / sta - 1))
        return round(min(STAMINA_COST_MAX, max(STAMINA_COST_MIN, scaled)), 2)

    def _cost_and_note(self, key: str, move: str) -> tuple[float, str]:
        """The whole cost pipeline, once: `(cost, explanatory note)`.

        THE BUG THIS REPLACES: `deduct_cost` used to own this calculation
        privately, and three other places answered "what does this move cost?"
        by reading the STAMINA_COST table directly. That was harmless while the
        table WAS the answer. It stopped being the answer the moment Attack and
        Defense started scaling with stats, and the most expensive consequence
        was silent: `story_ai.affordable` cleared a move at the base price, and
        `deduct_cost` then charged the scaled one — driving the League opponent
        into a stamina KO it never chose, which is the exact failure that
        function's docstring says it exists to prevent.

        So the calculation lives here, once, and everything that needs the
        number — the deduction, the affordability check, the label the player
        is shown — calls it rather than reproducing it.
        """
        # Scale FIRST, so the surcharge/discount pipeline below composes on top
        # of the real cost and the ordering guarantee in its comment holds.
        cost = self._scaled_cost(key, move,
                                 button_profile.stamina_cost(
                                     self._blades.get(key), move,
                                     STAMINA_COST.get(move, 0.0)))
        from .unknown_org import is_blade
        if is_blade(self._blades.get(key)):
            # Divine immunity: use the authored ordinary base cost only,
            # never temporary or repeated-action surcharges.
            return cost, ""
        og = getattr(self, "original_generation", None)
        if cost <= 0 and not (og and og.states) and not getattr(self, 'draciel_runtime', None):
            return 0.0, ""
        note = ""
        # Surcharge first, discount second — so a blade carrying both pays
        # the discount on the raised cost rather than on the base, and the
        # two effects cannot be reordered into different numbers.
        if move in self.cost_increase_moves.get(key, ()):
            inc  = max(0.0, self.cost_increase.get(key, 0.0))
            flat = max(0.0, self.cost_increase_flat.get(key, 0.0))
            if inc > 0 or flat > 0:
                cost = round(cost * (1.0 + inc) + flat, 2)
                parts = []
                if inc:
                    parts.append(f"+{int(inc * 100)}%")
                if flat:
                    parts.append(f"+{flat:g}")
                note = f" *({' '.join(parts)} cost)*"
        if move == MOVE_DEFENSE:
            consec = self.consecutive_defense.get(key, 0)
            if consec >= 1:
                extra = 1.0 + (consec - 1) * 0.5
                cost = round(cost + extra, 2)
                note += f" *(continuous defense +{extra:g} stamina)*"
        red = min(0.9, max(0.0, self.drain_reduction.get(key, 0.0)))
        if red > 0:
            cost = round(cost * (1.0 - red), 2)
            note += f" *(-{int(red * 100)}% drain)*"
        extra = getattr(self, "effect_runtime", None)
        if extra is not None:
            adjusted = extra.cost(key, move, "stamina", cost)
            if adjusted != cost:
                note += f" *(ability cost {cost:g} → {adjusted:g})*"
            cost = adjusted
        from .combat_rules import type_stamina_cost
        cost = type_stamina_cost(self._blades.get(key, {}).get("type"), cost)
        og = getattr(self, "original_generation", None)
        if og:
            cost = og.cost(key, move, cost)
        draciel = getattr(self, 'draciel_runtime', None)
        if draciel:
            cost = draciel.cost(key, move, cost)
        dranzer = getattr(self, 'dranzer_runtime', None)
        if dranzer:
            cost = dranzer.cost(key, move, cost)
        # Only active earned CS/Turbo forms carry a stamina surcharge.
        # Read the live battle state so expiry/forfeit cannot leave it behind;
        # cost_for, can_afford, and deduct_cost all share this calculation.
        state = getattr(self, "corruption_states", {}).get(key) or {}
        mult = float(state.get("stamina_cost_mult", 1)) if state.get("is_corrupted") else 1.0
        if cost > 0 and mult > 1 and move != MOVE_STAMINA:
            cost = round(cost * mult, 2)
            note += f" *({mult:g}× Corruption stamina cost)*"
        return cost, note

    def cost_for(self, key: str, move: str) -> float:
        """What `move` will ACTUALLY cost `key` right now, all in.

        Per-blade override, stat scaling, surcharge, discount — the same number
        `deduct_cost` is about to remove, because it is the same code path.
        Ask this, never STAMINA_COST, which is only the base of the curve.
        """
        return self._cost_and_note(key, move)[0]

    def deduct_cost(self, key: str, move: str) -> list[str]:
        """Deduct the stamina cost for the given move. Returns log lines."""
        cost, note = self._cost_and_note(key, move)
        tactical = getattr(self, "tactical_runtime", None)
        if tactical is not None:
            shortfall = tactical.cost_shortfall(key, cost)
            if shortfall:
                self.stamina[key] += shortfall
                note += f" *(Emergency Reserve paid {math.ceil(shortfall * 2)} HP)*"
        if cost <= 0:
            return []
        from .combat_rules import spend_resource
        self.stamina[key] = round(spend_resource(self.stamina.get(key, 0.0), cost), 2)
        name = self._blades.get(key, {}).get("name", "Unknown")
        return [f"💨 **{name}** stamina cost: -{cost:g} → `{self.stamina[key]:g}`{note}"]

    # ── Public: action-based stamina recovery (MOVE_STAMINA) ─────────────────

    def apply_stamina_action(self, key: str, hp: dict[str, int], type_mod, type_active: bool = False,
                             attacked: bool = False, max_hp: int | None = None, gimmicks=None,
                             no_hp_heal: bool = False, heal_block_reason: str | None = None) -> list[str]:
        """Process the 'Use Stamina' action: recover stamina + heal HP.

        Legacy arguments remain accepted for external callers. Type healing and
        Overdrive are resolved centrally; matchup and interruption do not reduce
        the new standard healing. `max_hp` supplies the battle-local HP cap.
        """
        from .type_gimmicks import TypeGimmickEngine
        blade = self._blades[key]
        engine = gimmicks or TypeGimmickEngine({key: blade.get("type")}, blades=self._blades)
        heal, _, recovery = engine.recovery(key, self._sta_stat(key))
        if blade.get("id") == "BB016" or blade.get("name") == "Trypio":
            heal = min(heal, 112)
        if recovery is None:
            # Keep the existing normal resource recovery; Overdrive replaces it.
            recovery = STAMINA_RECOVERY_BASE + self._sta_stat(key) * STAMINA_RECOVERY_PER_STAT
        from .combat_rules import recover_hp, recover_resource
        self.stamina[key] = recover_resource(self.stamina[key], self.cap_for(key), recovery)
        is_overdrive = getattr(getattr(engine, "states", {}).get(key), "overdrive_active", False)
        if no_hp_heal:
            return [f"⚡ **{blade['name']}** recovers **+{recovery:g} Battle Stamina**! (HP heal disabled during {heal_block_reason or 'Requiem Whip'}!)"]
        if attacked and not is_overdrive:
            heal = 0
        else:
            from .purification import heal_amount
            session = (getattr(self, "purification_session", None)
                       or getattr(getattr(self, 'tactical_runtime', None), 'session', None))
            if session is not None:
                burst = getattr(getattr(session, 'ability', None), 'burst', None)
                if burst is not None:
                    heal = burst.action_heal(key, heal)
                heal = heal_amount(session, key, heal)
        from utils.hp_system import max_hp_for_blade
        cap = max_hp_for_blade(blade) if max_hp is None else max_hp
        hp[key], actual = recover_hp(hp[key], cap, heal)
        if attacked and not is_overdrive:
            return [f"⚡ **{blade['name']}** recovers **+{recovery:g} Battle Stamina**! (HP heal neutralized by attack!)"]
        return [f"⚡ **{blade['name']}** recovers **{actual} HP** and **+{recovery:g} Battle Stamina**!"]

    # ── Public: passive regen ─────────────────────────────────────────────────
    def apply_passive_regen(self, key: str, hp: dict[str, int]) -> list[str]:
        """A small per-round stamina trickle, scaled by the stamina stat.

        Was a stub returning [] — it has been called every round from
        session.py since it was written and did nothing, so the stamina stat
        had no passive value at all.

        Silent by design: it fires every single round for both players, so
        logging it would bury the actual exchange under noise. The number shows
        up in the stamina bar, which is where a player reads it anyway.
        """
        cap = self.cap_for(key)
        current = self.stamina.get(key, 0.0)
        if current >= cap:
            return []
        regen = STAMINA_REGEN_BASE + self._sta_stat(key) * STAMINA_REGEN_PER_STAT
        if regen <= 0:
            return []
        self.stamina[key] = round(min(cap, current + regen), 2)
        return []

    # ── Public: Special Gauge ─────────────────────────────────────────────────

    def add_gauge(self, key: str, source: str) -> None:
        """Increment a player's Special Gauge based on what triggered it.

        source is one of: 'attack', 'defense', 'stamina', 'dmg_taken', 'charge'.
        """
        # Per-blade gauge generation. Absent a `button_profile`, this returns
        # the same GAUGE_PER_* constants the literal map used to hold, so the
        # 113 blades that have not opted in gain exactly what they always did.
        gain = button_profile.gauge_gain(self._blades.get(key), source)
        if source == "charge":
            av = getattr(self, "avatar_bonuses", {}).get(key)
            if av is not None:
                gain = av.apply_charge_bonus(gain)
        tactical = getattr(self, "tactical_runtime", None)
        if tactical is not None:
            gain = tactical.gauge_gain(key, gain, source)
        self.gauge[key] = min(SPECIAL_GAUGE_MAX, self.gauge.get(key, 0) + gain)

    def gauge_ready(self, key: str) -> bool:
        return self.gauge.get(key, 0) >= SPECIAL_GAUGE_MAX

    def consume_gauge(self, key: str) -> None:
        """Reset gauge to 0 after a Special is used."""
        self.gauge[key] = 0  # Will create key if missing

    # ── Public: Stamina KO check ──────────────────────────────────────────────

    def check_stamina_ko(self, key: str, hp: dict[str, int], blades: dict[str, dict]) -> list[str]:
        """If this player's stamina hit 0, apply Stamina KO logic and return logs."""
        if self.stamina.get(key, 0) > 0 or hp.get(key, 0) <= 0:
            return []
        okey = None
        for k in hp.keys():
            if k != key:
                okey = k
                break
        if okey is None:
            return []  # FIX #4: Added missing return statement
        winner_sta = self._sta_stat(okey)  # modified stat (parts/avatar/level)
        spin_finish_chance = min(0.40, winner_sta * 0.004)
        hp[key] = 0
        blade_name = blades.get(key, {}).get("name", "Unknown")
        if spin_finish_chance > 0 and random.random() < spin_finish_chance:
            return [
                f"🌀 **SPIN FINISH!** **{blade_name}** ran out of Stamina and was "
                f"finished by superior spin! ({int(spin_finish_chance*100)}% chance)"
            ]
        return [f"💀 **{blade_name}** has run out of Stamina and stops spinning!"]

    # ── Convenience ───────────────────────────────────────────────────────────

    def can_afford(self, key: str, move: str) -> bool:
        """Can `key` pay for `move` right now?

        Asks `cost_for`, not the table. This has no battle callers today, and
        that is exactly why it is worth keeping honest: a public method that
        answers with the base price is how the next caller reintroduces the
        League's stamina-KO bug the moment somebody wires it up.
        """
        if move not in STAMINA_COST:
            raise ValueError(f"Unknown move: {move}. Valid moves: {list(STAMINA_COST.keys())}")
        cost = self.cost_for(key, move)
        tactical = getattr(self, "tactical_runtime", None)
        return (self.stamina.get(key, 0.0) >= cost or
                (tactical is not None and tactical.can_pay_shortfall(key, cost)))
