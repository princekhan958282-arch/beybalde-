"""
cogs/attack_manager.py
----------------------
Dedicated Attack Manager.

Centralises every piece of attack-resolution logic that was previously
scattered between session.py (resolve_pair), damage_rules.py, and
ability_engine.py so BattleSession stays thin.

Responsibilities
----------------
  • Raw damage calculation (delegating maths to damage_rules helpers)
  • Stat-multiplier scaling
  • Crit announcement
  • Passive flat damage reduction (Dead Phoenix / Undying Blaze)
  • Type modifier application — outgoing ATK bonus + incoming DEF mitigation
  • Defense-pierce / shatter-stack pre-processing
  • Solar Flare bonus consumption
  • Special move resolution (multi-hit loop + per-hit procs)
  • Gauge updates post-attack
  • HP application and counter-hit HP application
  • Counter log messages

What stays elsewhere
--------------------
  • Ability primitives (rage, buffs, chains, shields) — AbilityEngine.apply()
  • Stamina costs and gauge state — StaminaManager
  • Stamina KO check — StaminaManager.check_stamina_ko()
  • Grind debuff tracking — session._resolve_round_inner (small, session-scoped)
  • Round-log assembly for non-attack events (DoT, regen) — session

Public API
----------
  AttackManager(session)          — construct once per BattleSession

  .resolve_pair(mkey, okey, mmove, omove, mblade, oblade, mstats, ostats)
      → (dmg_dealt: int, dmg_taken: int, matchup: str, logs: list[str])

  .apply_pair_results(k1, k2, b1, b2, m1, m2,
                      dmg_p1, counter_p1, matchup_p1,
                      dmg_p2, counter_p2, matchup_p2)
      → logs: list[str]
      Applies damage to hp dict and emits counter/counter-announce log lines.

  .build_round_summary(p1, p2, k1, k2, m1, m2, dmg_p1, dmg_p2,
                       matchup_p1, matchup_p2, extra_logs)
      → list[str]
      Builds the human-readable round results block.
"""

from __future__ import annotations

import math
import random
from typing import TYPE_CHECKING, Any

from .constants import (
    MOVE_ATTACK, MOVE_DEFENSE, MOVE_STAMINA, MOVE_SPECIAL, MOVE_CHARGE,
    MOVE_LABELS,
    SPECIAL_GAUGE_MAX,
    CRITICAL_HIT_CHANCE,
    CRITICAL_HIT_DAMAGE_MULT,
    CRITICAL_HIT_DEF_IGNORE,
)
from .damage_rules import calc_damage, resolve_special
from . import avatar_combat as AVC
from . import button_profile, unknown_rules
from cogs.abilities.special_moves import SELF_MANAGED_HITS
from cogs.ui.log_formatter import format_battle_logs  # NEW: Import log formatter

if TYPE_CHECKING:
    import discord
    from .session import BattleSession


def critical_hit_spec(blade: dict | None, move: str) -> tuple[float, float, float] | None:
    """Return ``(chance, dmg_mult, def_ignore)`` for exclusive Critical Hit, or ``None``.

    Evaluates declarative ``critical_hit`` ops in the blade's abilities via
    ``GeneticEngine.static_critical_hit_specs`` (zero hardcoded Bey IDs/names).
    """
    from cogs.abilities.genetic_engine import GeneticEngine

    specs = GeneticEngine.static_critical_hit_specs(blade, move)
    if not specs:
        return None
    best = max(specs, key=lambda s: (s["dmg_mult"], s["def_ignore"], s["chance"]))
    return (float(best["chance"]), float(best["dmg_mult"]), float(best["def_ignore"]))


def critical_hit_allowed(blade: dict | None, move: str) -> bool:
    """Return True when *blade* may roll an exclusive Critical Hit on *move*."""
    return critical_hit_spec(blade, move) is not None


class AttackManager:
    """Owns the full attack-resolution pipeline for one BattleSession.

    Constructed once and stored as ``session.attack_manager``.
    All methods are synchronous — no async needed since no Discord calls happen here.
    """

    def __init__(self, session: "BattleSession") -> None:
        self.session = session
        self._active_crit_hits: dict[str, tuple[float, float, bool]] = {}
        self._direct_landed_hits: dict[str, int] = {}

    def _genetic_engine(self):
        ab = getattr(self.session, "ability", None)
        if ab is None:
            return None
        if not hasattr(ab, "genetic") and hasattr(ab, "_ensure_state"):
            ab._ensure_state()
        return getattr(ab, "genetic", None)

    def _crit_specs_for(self, mkey: str, mblade: dict, move: str) -> tuple[list[dict], list[dict]]:
        from .fallen_empire_rules import imperial_armor
        if imperial_armor(self.session, mkey):
            return [], []
        gen = self._genetic_engine()
        if gen is not None:
            specs = gen.critical_hit_specs(mkey, mblade, move)
        else:
            from cogs.abilities.genetic_engine import GeneticEngine
            specs = GeneticEngine.static_critical_hit_specs(mblade, move)
        from . import veyrath, azeroth
        bonus = (veyrath.crit_bonus(self.session, mkey) + azeroth.conquest_crit_bonus(self.session, mkey)
                 if move in (MOVE_ATTACK, MOVE_SPECIAL) else 0.0)
        if bonus:
            specs = [dict(spec) for spec in specs]
            if specs:
                # Boost the strongest existing roll once, not every native proc.
                target = max(specs, key=lambda spec: float(spec.get("chance", CRITICAL_HIT_CHANCE)))
                target["chance"] = min(1.0, float(target.get("chance", CRITICAL_HIT_CHANCE)) + bonus)
            else:
                specs = [{"chance": min(1.0, bonus), "dmg_mult": CRITICAL_HIT_DAMAGE_MULT,
                          "def_ignore": CRITICAL_HIT_DEF_IGNORE, "per_hit": False}]
        return (
            [s for s in specs if not s.get("per_hit")],
            [s for s in specs if s.get("per_hit")],
        )

    def _roll_crit_specs(
        self, specs: list[dict], *, per_hit_flag: bool = False, defender_key: str = ""
    ) -> tuple[float, float, bool] | None:
        best: tuple[float, float, bool] | None = None
        for spec in specs:
            if self._roll_critical_hit(
                float(spec.get("chance", CRITICAL_HIT_CHANCE)),
                defender_key=defender_key,
            ):
                cand = (
                    float(spec.get("dmg_mult", CRITICAL_HIT_DAMAGE_MULT)),
                    float(spec.get("def_ignore", CRITICAL_HIT_DEF_IGNORE)),
                    bool(per_hit_flag or spec.get("per_hit")),
                )
                if best is None or cand[0] > best[0] or (cand[0] == best[0] and cand[1] > best[1]):
                    best = cand
        return best

    def _apply_def_ignore_to_ostats(
        self, okey: str, ostats: dict, def_ignore: float, *, attacker_key=None
    ) -> dict:
        from . import azeroth, unknown_org
        if unknown_org.active(self.session, okey):
            return ostats
        genuine_set = (attacker_key is not None and azeroth.is_veyrath_bey(self.session, attacker_key))
        if self._negates_crit(okey):
            return (azeroth.pierce_stats(ostats, azeroth.defense_pierce(self.session, attacker_key, okey))
                    if genuine_set else ostats)
        ostats = unknown_rules.bypass_resistance(self.session, okey, ostats)
        if genuine_set:
            # Critical Hit's existing 60% and the set's 95% are alternative
            # penetration amounts, never successive multiplications.
            fraction = max(def_ignore, azeroth.defense_pierce(self.session, attacker_key, okey, critical_hit=True))
            return azeroth.pierce_stats(ostats, min(azeroth.MAX_PIERCE, fraction))
        if def_ignore <= 0 or ostats.get("_ignore_defense", False):
            return ostats
        out = dict(ostats)
        def_before = float(out.get("defense", 50))
        out["_counter_defense"] = def_before
        out["defense"] = max(1.0, def_before * (1.0 - def_ignore))
        return out

    def _roll_critical_hit(self, chance: float = CRITICAL_HIT_CHANCE, *, defender_key: str = "") -> bool:
        """Roll the Critical Hit chance for eligible Beyblade moves."""
        ab_eng = getattr(self.session, "ability", None)
        if ab_eng is not None and hasattr(ab_eng, "incoming_crit_chance_reduction") and defender_key:
            chance = max(0.0, float(chance) - ab_eng.incoming_crit_chance_reduction(defender_key))
        engine = getattr(self.session, "type_gimmicks", None)
        rng_fn = getattr(engine, "rng", None) if engine is not None else None
        if not callable(rng_fn):
            rng_fn = getattr(self.session, "rng", None)
        roll = rng_fn() if callable(rng_fn) else random.random()
        return roll < chance

    def _negates_crit(self, defender_key: str) -> bool:
        """Return True if *defender_key* has an active Obsidian Barrier crit-negate effect."""
        og = getattr(self.session, "skills_manager", None) or getattr(self.session, "original_generation", None)
        eff = og.effect(defender_key, "obsidian_barrier") if og else None
        return bool(eff and eff.get("negate_crit"))

    def _apply_crit_fallback(
        self,
        mkey: str,
        okey: str,
        mblade: dict,
        dmg_dealt: float,
        logs: list[str],
        crit_spec: tuple[float, float] | bool | None,
        *,
        log_hit: bool = True,
    ) -> float:
        """Apply Critical Hit multiplier when ``AbilityEngine.apply`` skipped ``type_gimmicks``."""
        if not crit_spec:
            return dmg_dealt
        if self._negates_crit(okey):
            self.session.ability.last_hit_was_crit = False
            if log_hit:
                logs.append("🔮 **Obsidian Barrier** — negated enemy critical hit bonus damage!")
            return dmg_dealt
        if isinstance(crit_spec, tuple) and len(crit_spec) >= 2:
            dmg_mult, def_ignore = float(crit_spec[0]), float(crit_spec[1])
        else:
            dmg_mult, def_ignore = CRITICAL_HIT_DAMAGE_MULT, CRITICAL_HIT_DEF_IGNORE
        ab_eng = getattr(self.session, "ability", None)
        if ab_eng is not None and hasattr(ab_eng, "mitigate_crit_multiplier"):
            dmg_mult = ab_eng.mitigate_crit_multiplier(okey, dmg_mult)
        dmg_dealt *= dmg_mult
        dmg_dealt = unknown_rules.vulnerability(self.session, okey, dmg_dealt, critical_hit=True)
        self.session.ability.last_hit_was_crit = True
        if log_hit and dmg_dealt > 0:
            dmg_pct = int(round(dmg_mult * 100))
            def_pct = int(round(def_ignore * 100))
            logs.append(
                f"  ⚡ **Critical Hit!** {mblade['name']} deals **{dmg_pct}% damage** and ignores **{def_pct}% Defense**!"
            )
        return dmg_dealt

    # =========================================================================
    #  Main entry point — resolve one player's move against the opponent
    # =========================================================================

    def resolve_pair(
        self,
        mkey:   str,
        okey:   str,
        mmove:  str,
        omove:  str,
        mblade: dict,
        oblade: dict,
        mstats: dict,
        ostats: dict,
    ) -> tuple[int, int, str, list[str]]:
        """Resolve one attacker → defender pairing.

        Returns ``(dmg_dealt, dmg_taken, matchup, log_lines)``.

        ``dmg_taken`` is non-zero only when a Defense counter returns damage
        to the attacker (handled by the Attack-vs-Defense branch in
        damage_rules.calc_damage).
        """
        logs: list[str] = []
        if not hasattr(self, "_active_crit_hits"):
            self._active_crit_hits = {}
        self._active_crit_hits.pop(mkey, None)
        getattr(self, "_direct_landed_hits", {}).pop(mkey, None)
        self.session.ability.staged_landed_ops.pop(mkey, None)
        self.session.ability.projected_hit_counters.pop(mkey, None)
        self.session.ability.hit_counter_before.pop(mkey, None)
        self.session.ability.staged_reflections.pop(mkey, None)
        if not hasattr(self, 'pending_nth_hits'):
            self.pending_nth_hits = {}
        self.pending_nth_hits.pop(mkey, None)
        from . import requiem, unknown_org
        if mmove == unknown_org.FROZEN and getattr(self.session, "_org_compressed", False):
            return 0, 0, "mirror", []
        whip_strike = requiem.button_attack(self.session, mkey, mmove)

        # ── Non-combat moves: no damage, but abilities STILL run ─────────────
        # Gauge for STAMINA/CHARGE is already added by session._resolve_round_inner.
        # Returning early here skipped AbilityEngine.apply() entirely, which
        # meant: every `passive` rule went silent on any round its owner banked
        # or charged (~40% of rounds), the whole on_stamina_win / _loss /
        # _mirror trigger family was never dispatched even once, and
        # DamageFilter step 1 — the only thing that ticks buff and silence
        # durations — never ran, so timed buffs froze instead of expiring.
        # calc_damage already classifies these moves (Stamina beats Defense,
        # loses to Attack, mirrors everything else), so ask it for the matchup
        # and run the pipeline with zero damage.
        if mmove in (MOVE_STAMINA, MOVE_CHARGE) and not whip_strike:
            _, _, matchup, _ = calc_damage(mmove, mstats, ostats, mblade, omove)
            _, _, ab_logs = self.session.ability.apply(
                mkey, okey, mblade, oblade, mmove, matchup, 0, 0
            )
            logs.extend(ab_logs)
            if mmove == MOVE_CHARGE:
                logs.extend(self._bank_charge_stack(mkey, mblade))
                # `on_charge`, fired here rather than left to the move x result
                # matrix. calc_damage returns "mirror" for EVERY charge, so
                # on_charge_win / on_charge_loss are unreachable by
                # construction and only on_charge_mirror can ever fire — which
                # is a large part of why no blade in the roster reacts to
                # Charge at all. This is the honest hook.
                _, _ = self.session.ability._fire(
                    "on_charge", mkey, okey, mblade, mmove, matchup, 0, 0, logs)
            # Damage stays 0: apply_pair_results deliberately skips HP changes
            # for non-combat moves. Abilities that deal damage on a Stamina win
            # use true_damage / steal_hp, which write session.hp directly.
            return 0, 0, matchup, logs

        if mmove == MOVE_SPECIAL:
            # Specials never cost stability (spec: "Special move → self 0").
            # The old -10 here meant blades could ring THEMSELVES out by
            # unleashing their own special.
            dmg, logs = self._resolve_special(mkey, okey, mmove, mblade, oblade, logs)
            return dmg, 0, "win", logs

        # ── Check active defense-pierce before preprocessing ──────────────────
        pierce_turns = self.session.status.get_duration("ignore_defense_turns", mkey)
        piercing_defense = pierce_turns > 0
        self.session._damage_bypass = {mkey: piercing_defense}

        # ── Pre-process defender stats (pierce / shatter / def buff) ──────────
        ostats, pre_logs = self.session.defense_manager.preprocess_defender_stats(
            mkey, okey, mblade, oblade, ostats, attacker_stats=mstats
        )
        logs.extend(pre_logs)

        ostats = unknown_rules.with_full_skill_debuffs(self.session, okey, ostats)
        # ── Avatar: Guard Breaker shreds DEF for the opening rounds ──────────
        ostats, _avc_logs = AVC.apply_defence_break(self.session, mkey, ostats)
        logs.extend(_avc_logs)

        og = getattr(self.session, "original_generation", None)
        if og:
            ostats = og.preprocess(mkey, okey, ostats)

        # ── Raw damage from damage_rules ──────────────────────────────────────
        from .fallen_empire_rules import imperial_armor
        if not imperial_armor(self.session, okey):
            ostats = self.session.ability.dranzer.attack_stats(mkey, ostats)
        gen = self._genetic_engine()
        mh_cfg = gen.attack_multi_hit_cfg(mkey, mblade) if (mmove == MOVE_ATTACK and gen is not None) else None
        mh_hits = mh_cfg["hits"] if mh_cfg else 1

        from . import azeroth
        if mmove == MOVE_ATTACK and not imperial_armor(self.session, okey):
            # Counter-gated ordinary Attack penetration; leave enemy stats
            # and counter strength intact. Specials follow their own resolver.
            pierce = self.session.ability.attack_defense_pierce_pct(mkey, mblade)
            if pierce:
                before = ostats.get("defense", 50)
                ostats = azeroth.pierce_stats(ostats, pierce / 100)
                if ostats.get("defense") != before:
                    logs.append(f"🗡️ **Defense Pierce** — {pierce:g}% DEF ignored!")
        base_ostats = ostats
        if mmove == MOVE_ATTACK:
            ostats = azeroth.pierce_stats(ostats, azeroth.defense_pierce(self.session, mkey, okey))
        pre_crit_ostats = ostats
        has_crit_strike = False
        allow_dual_crit = False
        base_crit: tuple[float, float, bool] | None = None
        per_hit_crit_specs: list[dict] = []
        hit0_crit: tuple[float, float, bool] | None = None
        if mmove == MOVE_ATTACK:
            move_crit_specs, per_hit_crit_specs = self._crit_specs_for(mkey, mblade, mmove)
            engine = getattr(self.session, "type_gimmicks", None)
            has_crit_strike = bool(
                (engine and engine.critical_applies(mkey, mmove))
                or self.session.status.get_duration("guaranteed_crit_turns", mkey) > 0
                or getattr(self.session.ability, "attack_guaranteed_crit", {}).get(mkey, False)
            )
            from . import azeroth
            allow_dual_crit = azeroth.is_veyrath_bey(self.session, mkey)
            # Azeroth's Critical Hit and type Critical Strike have separate
            # authored chances. Let both rolls resolve on the same Attack.
            if not has_crit_strike or allow_dual_crit:
                base_crit = self._roll_crit_specs(move_crit_specs, per_hit_flag=False, defender_key=okey)
                hit0_crit = base_crit or self._roll_crit_specs(per_hit_crit_specs, per_hit_flag=True, defender_key=okey)
            if hit0_crit is not None:
                self._active_crit_hits[mkey] = hit0_crit
                ostats = self._apply_def_ignore_to_ostats(okey, base_ostats, hit0_crit[1], attacker_key=mkey)
        from . import corruption
        calc_mblade = mblade
        if mmove == MOVE_ATTACK and corruption.is_corrupted(self.session, mkey):
            _bp = dict(mblade.get("button_profile") or {})
            _atk_bp = dict(_bp.get("attack") or {})
            _atk_bp["move_power"] = float(_atk_bp.get("move_power", 100.0)) * corruption.move_multiplier(self.session, mkey)
            _bp["attack"] = _atk_bp
            calc_mblade = dict(mblade, button_profile=_bp)
        dmg_dealt, dmg_taken, matchup, is_crit = calc_damage(
            mmove, mstats, ostats, calc_mblade, omove
        )
        if mmove == MOVE_ATTACK and omove == MOVE_DEFENSE and requiem.unguarded(self.session, okey):
            # Requiem Whip removes Defense's Attack guard reduction and counter.
            dmg_dealt, _, _, _ = calc_damage(
                MOVE_ATTACK, mstats, ostats, calc_mblade, MOVE_ATTACK)
            dmg_taken = 0
            matchup = "win"
        guard_broken = getattr(self.session, "_guard_broken_this_round", set())
        if mmove == MOVE_ATTACK and omove == MOVE_DEFENSE and okey in guard_broken:
            from .combat_rules import base_damage
            from .button_profile import move_power
            effective_defense = (
                min(ostats.get("defense", 50), max(1, mstats.get("attack", 50)))
                if ostats.get("_ignore_defense", False)
                else ostats.get("defense", 50)
            )
            raw = base_damage(mstats.get("level", mblade.get("level", 1)),
                              move_power(calc_mblade, mmove),
                              mstats.get("attack", 50), effective_defense)
            dmg_dealt = raw
            dmg_taken = 0
            matchup = "win"
            def_stat = ostats.get("_counter_defense", ostats.get("defense", 50))
            def_loss = max(1, int(round(def_stat * 0.15)))
            self.session.status.add_buff(okey, "defense", -def_loss, rounds=2, source="Defense Breaker", hostile=True)
            logs.append(
                f"💥 **GUARD BREAK!** {mblade['name']} shatters {oblade['name']}'s guard with Defense Breaker! "
                f"Full damage dealt ({dmg_dealt}), enemy Defense reduced by 15% (-{def_loss}), and Defense disabled for next turn!"
            )
        elif mmove == MOVE_DEFENSE and omove == MOVE_ATTACK and mkey in guard_broken:
            matchup = "lose"
            dmg_dealt = 0
            dmg_taken = 0
        if whip_strike:
            # Damage uses Attack's power/math; owner triggers and stamina/gauge
            # costs still see the chosen button. Defense under Whip drops its
            # Attack guard reduction and counter.
            target_move = (
                MOVE_ATTACK if omove == MOVE_DEFENSE and requiem.unguarded(self.session, okey)
                else omove
            )
            dmg_dealt, dmg_taken, _, _ = calc_damage(
                MOVE_ATTACK, mstats, ostats, mblade, target_move)
            if target_move != omove:
                dmg_taken = 0
            logs.append(f"⚔️ **Requiem Whip** — {mmove.title()} also delivers an Attack strike!")
        if mmove == MOVE_ATTACK:
            dmg_dealt = self.session.ability.dranzer.attack_bonus(mkey, dmg_dealt)

        if og and mmove == MOVE_ATTACK and omove == MOVE_DEFENSE:
            from .combat_rules import base_damage
            from .button_profile import move_power
            raw = base_damage(mstats.get("level", 1), move_power(mblade, mmove),
                              mstats.get("attack", 0), ostats.get("defense", 1))
            saved = max(0, raw - dmg_dealt)
            if og.effect(mkey, "feint"):
                fraction = (.30 if hit0_crit is not None and not self._negates_crit(okey)
                            else unknown_rules.resist_fraction(self.session, okey, .30))
                dmg_dealt += saved * fraction
                saved *= (1 - fraction)
            og.guard_saved[okey] = og.guard_saved.get(okey, 0) + saved

        # Explicit avatar/ability crits remain overrides; natural type crits
        # are rolled centrally, once per valid action, before either pairing.
        is_crit = False

        # ── Ignore Defense: suppress the counter-hit when piercing defense ────
        # When defense is pierced the counter is nullified and we announce once.
        # Announce the applied bypass even when another effect has already
        # suppressed the counter. Full pierce preserves a safe stat ratio.
        # Now we announce unconditionally whenever piercing is active and the
        # opponent used Defense, then clear any residual counter just in case.
        if piercing_defense:
            if omove == MOVE_DEFENSE:
                dmg_taken = 0
                logs.append(
                    f"  🎯 **Defense Pierce** — {mblade['name']} cuts through "
                    f"{oblade['name']}'s Defense! Counter NULLIFIED!"
                )
            elif dmg_taken > 0:
                # A bypassed counter must never survive this pairing.
                dmg_taken = 0

        # ── Storm Spriggan CS: Shadow Crux Overdrive (2x Defense guard/counter) ─
        if (
            omove == MOVE_DEFENSE
            and corruption.is_corrupted(self.session, okey)
            and not piercing_defense
            and okey not in guard_broken
            and not requiem.unguarded(self.session, okey)
        ):
            if mmove == MOVE_ATTACK and dmg_dealt > 0:
                dmg_dealt *= 0.5 if corruption.is_legacy(self.session, okey) else 1 / corruption.move_multiplier(self.session, okey)
            if dmg_taken > 0:
                dmg_taken *= corruption.move_multiplier(self.session, okey)

        # ── Defender's counter bonus ─────────────────────────────────────────
        # `dmg_taken` is the counter the DEFENDER lands on us, so the bonus is
        # read off THEIR blade. After the pierce block above, so a nullified
        # counter stays nullified rather than being nullified and then
        # amplified back into existence.
        if dmg_taken > 0:
            try:
                cpct = self.session.ability.counter_damage_pct(okey, oblade)
            except Exception:                            # noqa: BLE001
                cpct = 0.0
            if cpct > 0:
                extra = math.ceil(dmg_taken * cpct / 100)
                if extra > 0:
                    dmg_taken += extra
                    logs.append(
                        f"  ↩️ **Counter Surge** — {oblade['name']}'s counter "
                        f"hits **{cpct:g}%** harder (+{extra})!")

        counter_cfg = gen.counter_multi_hit_cfg(okey, oblade) if (dmg_taken > 0 and omove == MOVE_DEFENSE and gen is not None) else None
        if counter_cfg:
            cmult = float(counter_cfg["counter_mult"])
            dmg_taken = math.ceil(dmg_taken * cmult)
            logs.append(
                f"  {counter_cfg['emoji']} **{counter_cfg['label']}** — {oblade['name']} counters in unison ({cmult:g}x counter damage)!"
            )

        # NOTE: stat_mult (level bonus) is now baked into the effective stats
        # dict built by session.py before resolve_pair is called.  Do NOT apply
        # it again here — doing so would double-scale the level bonus.

        # ── Passive flat damage reduction — skipped when piercing defense ──────
        if not piercing_defense and not getattr(self.session, "type_gimmicks", None):
            dmg_dealt, logs = self._apply_passive_reduction(okey, oblade, dmg_dealt, logs)

        # ── Avatar: every Nth strike carries a slice of total Attack ─────────
        if mmove == MOVE_ATTACK and dmg_dealt > 0:
            _nth, _nth_logs = AVC.nth_hit_bonus(
                self.session, mkey, mstats.get("attack", 0),
                count_hit=not getattr(self.session, 'defer_landed_hit_effects', False))
            av = AVC._av(self.session, mkey)
            if (getattr(self.session, 'defer_landed_hit_effects', False)
                    and av is not None and av.nth_hit_interval > 0):
                self.pending_nth_hits[mkey] = _nth_logs
            if _nth:
                dmg_dealt += _nth
                if not getattr(self.session, 'defer_landed_hit_effects', False):
                    logs.extend(_nth_logs)

        # ── Crit announcement ─────────────────────────────────────────────────
        if is_crit:
            logs.append(
                f"  💥 **CRITICAL HIT!** {mblade['name']} scores a crit! "
                f"(bypasses Shield Gate!)"
            )
            logs.extend(AVC.on_crit(self.session, mkey))

        # ── Defense Pierce announce (non-Defense move) ────────────────────────
        # For Attack vs Defense, the announce already fired above.
        # For Attack vs non-Defense moves, pierce stripped passive/type
        # reductions — announce it so the player sees the effect.
        if piercing_defense and omove != MOVE_DEFENSE:
            logs.append(
                f"  🎯 **Defense Pierce** — {mblade['name']} bypasses "
                f"{oblade['name']}'s defense!"
            )

        # ── Solar Flare bonus ─────────────────────────────────────────────────
        if mmove == MOVE_ATTACK and matchup in ("win", "lose"):
            sf_bonus, sf_logs = self.session.ability.consume_solar_flare(mkey, mblade)
            dmg_dealt += sf_bonus
            logs.extend(sf_logs)

        # ── Ability engine & unified multi-hit Attack loop ──────────────────
        base_subhit_raw = dmg_dealt
        uncretted_raw = None
        if mmove == MOVE_ATTACK and mh_hits > 1 and per_hit_crit_specs and ostats is not pre_crit_ostats:
            uncretted_raw, _, _, _ = calc_damage(mmove, mstats, pre_crit_ostats, mblade, omove)

        hit1_dmg, dmg_taken, ab_logs = self.session.ability.apply(
            mkey, okey, mblade, oblade, mmove, matchup, dmg_dealt, dmg_taken,
            is_first_hit=True, cumulative_dmg=0, is_last_hit=(mh_hits <= 1),
        )
        logs.extend(ab_logs)
        crit_pending = self._active_crit_hits.pop(mkey, None)
        if crit_pending is not None and (not unknown_rules.is_unknown(self.session, okey)
                                        or not getattr(self.session, "type_gimmicks", None)):
            hit1_dmg = self._apply_crit_fallback(
                mkey, okey, mblade, hit1_dmg, logs, crit_pending
            )
        dmg_dealt = hit1_dmg

        if mmove == MOVE_ATTACK and mh_cfg and mh_hits > 1 and (hit1_dmg > 0 or mh_cfg.get("on_zero")):
            hit_scales = mh_cfg["hit_scales"]
            total_multi_dmg = hit1_dmg
            sub_lines = [f"    • **Primary Strike:** {hit1_dmg} damage"]
            extra_logs: list[str] = []
            tg_engine = getattr(self.session, "type_gimmicks", None)
            for hit_n in range(1, mh_hits):
                scale = float(hit_scales[hit_n]) if hit_n < len(hit_scales) else 0.85
                sub_crit = base_crit
                if sub_crit is None and per_hit_crit_specs and (not has_crit_strike or allow_dual_crit):
                    sub_crit = self._roll_crit_specs(per_hit_crit_specs, per_hit_flag=True, defender_key=okey)

                if sub_crit is not None and sub_crit is not base_crit:
                    adj_ostats = self._apply_def_ignore_to_ostats(okey, base_ostats, sub_crit[1], attacker_key=mkey)
                    sub_calc, _, _, _ = calc_damage(mmove, mstats, adj_ostats, mblade, omove)
                    sub_base = math.ceil(sub_calc * scale)
                elif uncretted_raw is not None:
                    sub_base = math.ceil(uncretted_raw * scale)
                else:
                    sub_base = math.ceil(base_subhit_raw * scale)

                if sub_crit is not None:
                    # Sub-hit of a move-level crit only logs once on Hit 1; per-hit crits log per sub-hit.
                    self._active_crit_hits[mkey] = (
                        sub_crit[0], sub_crit[1], bool(sub_crit[2] and sub_crit is not base_crit)
                    )
                else:
                    self._active_crit_hits.pop(mkey, None)

                sub_hit_logs: list[str] = []
                if mh_cfg.get("activate_passives", True):
                    sub_base, proc_logs = self.session.ability.process_hit_proc(
                        mkey, mblade, okey, sub_base, move=MOVE_ATTACK
                    )
                    sub_hit_logs.extend(proc_logs)

                sub_dmg, _, sub_ab_logs = self.session.ability.apply(
                    mkey, okey, mblade, oblade, mmove, matchup, sub_base, 0,
                    is_first_hit=False,
                    cumulative_dmg=total_multi_dmg,
                    is_last_hit=(hit_n == mh_hits - 1),
                )
                sub_hit_logs.extend(sub_ab_logs)
                if tg_engine is None and mkey in self._active_crit_hits:
                    c_pend = self._active_crit_hits.pop(mkey, None)
                    sub_dmg = self._apply_crit_fallback(
                        mkey, okey, mblade, sub_dmg, sub_hit_logs, c_pend,
                        log_hit=bool(c_pend and len(c_pend) >= 3 and c_pend[2]),
                    )
                else:
                    self._active_crit_hits.pop(mkey, None)

                total_multi_dmg += sub_dmg
                sub_lines.append(f"    • **{mh_cfg['sub_label']} {hit_n}:** {sub_dmg} damage")
                extra_logs.extend(sub_hit_logs)

            self._active_crit_hits.pop(mkey, None)
            logs.append(
                f"  {mh_cfg['emoji']} **{mh_cfg['label']}** — {mh_hits}-hit assault "
                f"({sum(hit_scales):.2g}x total scale)!\n" + "\n".join(sub_lines)
            )
            logs.extend(extra_logs)
            dmg_dealt = total_multi_dmg

        # ── Knockout chance bonus (stacks across active passives) ─────────────
        if dmg_dealt > 0 and mmove in (MOVE_ATTACK, MOVE_SPECIAL):
            ko_list = (
                gen.knockout_bonuses(mkey, mblade)
                if gen is not None
                else [
                    (ab.get("name", "Knockout"), ab.get("knockout_chance_bonus", 0))
                    for ab in self.session.ability._get_abilities(mblade, mkey)
                    if ab.get("knockout_chance_bonus", 0) > 0
                ]
            )
            for ko_name, ko_chance in ko_list:
                if ko_chance > 0 and random.random() < ko_chance:
                    bonus_dmg = max(10, int(dmg_dealt * 0.25))  # 25% of hit as bonus true dmg
                    dmg_dealt += bonus_dmg
                    logs.append(
                        f"  💥 **{ko_name}** — "
                        f"{mblade['name']} lands a devastating blow! "
                        f"+**{bonus_dmg} bonus true damage**!"
                    )

        # ── Gauge generation ──────────────────────────────────────────────────
        self._update_gauge(mkey, okey, mmove, dmg_dealt)

        # ── Stability costs ───────────────────────────────────────────────────
        stab = self.session.stability_manager
        if mmove == MOVE_ATTACK:
            if matchup == "mirror":
                # Attack vs Attack: the clash penalty IS the whole cost
                # (-10 each, spec table). Applying the base attack cost on
                # top made mirrors drain -20/round → ring-out by round 5.
                # Guard with mkey < okey so the clash fires only once across
                # the two resolve_pair calls (p1→p2 and p2→p1).
                if mkey < okey:
                    logs.extend(stab.apply_clash_penalty(mkey, okey))
            else:
                # Attacker loses stability whether they hit or not
                logs.extend(stab.apply_attack_cost(mkey, hit=dmg_dealt > 0))
                # Counter: attacker got countered → attacker loses stability
                if dmg_taken > 0:
                    logs.extend(stab.apply_counter_penalty(mkey))

            # ── Attack signature effect: strip stability on type advantage ────
            if dmg_dealt > 0 and stab.is_effects_active(mkey, okey):
                atk_type_mod = self.session.type_mods.get(mkey)
                enemy_mod = self.session.type_mods.get(okey)
                enemy_type = enemy_mod.btype if enemy_mod else ""
                logs.extend(self._type_signature_attack(mkey, okey, enemy_type, atk_type_mod))

        dmg_taken = unknown_rules.outgoing(self.session, okey, dmg_taken)
        return dmg_dealt, dmg_taken, matchup, logs

    # =========================================================================
    #  HP application + counter-announce (called after both pairs resolved)
    # =========================================================================

    @staticmethod
    def _landed_hit_count(actual, hits):
        # Count individual HP contacts, not wholly dodged hits or the tail of
        # a barrage after KO. The same budget is used for landed ability ops.
        remaining = max(0, actual)
        count = 0
        for damage in hits:
            landed = min(remaining, max(0, damage))
            if landed > 0:
                count += 1
                remaining -= landed
        return count or int(actual > 0)

    def _commit_special_damage(self, attacker, defender, blade, move, damage, logs):
        """Keep the authored true component separate from ordinary mitigation."""
        from utils.mastery_special import true_hits
        pulses = true_hits(blade) if move == MOVE_SPECIAL else ()
        runtime = self.session.ability.dranzer
        parts = getattr(self, 'phoenix_hit_parts', {}).get(attacker) if move == MOVE_SPECIAL else None
        if not pulses:
            return runtime.commit_damage(defender, damage, logs, parts), None
        if self.session.status.is_invulnerable(defender):
            logs.append("🛡️ **Galactic Meteor Shower** — invulnerability blocks both meteors!")
            return 0, 0
        # The normal portion has already passed the ordinary defensive pipeline.
        # Resolve both meteor strikes in order, with the native terminal true
        # damage path; the fixed rider is never scaled or multiplied by extra hits.
        quotient, remainder = divmod(int(damage), len(pulses))
        actual = count = 0
        for i, pulse in enumerate(pulses):
            normal = runtime.commit_damage(defender, quotient + (i < remainder), logs)
            true = runtime.terminal(defender, pulse, logs)
            actual += normal + true
            count += int(normal + true > 0)
            logs.append(f"☄️ **Galactic Meteor Shower** — meteor {i + 1}: {true} actual true damage!")
        return actual, count

    def _incoming_attack_parts(self, attacker, defender, move, damage, logs):
        """Apply late normal resistance without reducing converted true damage."""
        from . import wolborg
        pending = getattr(self.session.ability, "partial_true_attack", {})
        true_part = min(max(0, damage), pending.pop(attacker, 0)) if move == MOVE_ATTACK else 0
        if move == MOVE_ATTACK:
            before = damage
            damage, _ = wolborg.maybe_sub_zero_counter(self.session, attacker, defender, damage, logs)
            if true_part and before > 0:
                true_part = min(damage, round(true_part * damage / before))
        normal = wolborg.mitigate_incoming_attack(self.session, defender, move, max(0, damage - true_part), logs)
        return normal + true_part, true_part

    def apply_pair_results(
        self,
        k1: str, k2: str,
        b1: dict, b2: dict,
        m1: str, m2: str,
        dmg_p1: int, counter_p1: int, matchup_p1: str,
        dmg_p2: int, counter_p2: int, matchup_p2: str,
    ) -> list[str]:
        """Apply all damage to hp dict and return log lines for this step.

        Handles:
          • Normal move damage (p1 → p2 and p2 → p1)
          • Counter-hit reflections
        """
        logs: list[str] = []
        hp   = self.session.hp
        from . import requiem
        whip1 = requiem.button_attack(self.session, k1, m1)
        whip2 = requiem.button_attack(self.session, k2, m2)
        # Attack-vs-Stamina's advantage is already in calc_damage and the
        # "super effective" move summary. Repeating a pre-commit total here
        # disagrees with actual HP lost on lethal, dodged or resisted hits.

        # ── Apply normal move damage ──────────────────────────────────────────
        # Avatar immortality is checked here, at the one place HP actually
        # drops, so it covers every damage source that funnels through the
        # round rather than just direct attacks.
        # Defender's avatar gets first refusal on the hit — dodge zeroes it,
        # a dodge can roll a counter, otherwise flat resistance shaves it down.
        # Immortality is checked last, on whatever actually got through.
        from cogs.abilities.extended_effects import runtime
        extra = runtime(self.session)
        tactical = getattr(getattr(self.session, "ability", None), "tactical", None)
        engine = getattr(self.session, "type_gimmicks", None)
        returned = []
        self.committed_damage = {k1: 0, k2: 0}
        direct = getattr(self, "_direct_landed_hits", {})
        self.committed_hits = {k: direct.pop(k, 0) for k in (k1, k2)}
        self.committed_counters = {k1: 0, k2: 0}
        from . import wolborg
        if m1 not in (MOVE_STAMINA, MOVE_CHARGE, "time_frozen") or whip1:
            dmg_p1, true_part = self._incoming_attack_parts(k1, k2, m1, dmg_p1, logs)
            raw_p1 = dmg_p1
            dmg_p1, _ctr, _avl = AVC.absorb_incoming(self.session, k2, k1, dmg_p1,
                                                  **({"true_part": true_part} if true_part else {}))
            logs.extend(_avl)
            if _ctr and not (engine and engine.returns_damage(k1, k2, m1)):
                count = self.session.ability.dranzer.terminal(k1, _ctr, logs)
                self.committed_counters[k2] += int(count > 0)
            dmg_p1, _imm = AVC.guard_lethal(self.session, k2, dmg_p1)
            logs.extend(_imm)
            from .type_gimmicks import hp_damage
            dmg_p1 = hp_damage(dmg_p1)
            from .combat_rules import damage_hp
            actual, meteor_hits = self._commit_special_damage(k1, k2, b1, m1, dmg_p1, logs)
            remaining = hp[k2]
            if engine and engine.returns_damage(k1, k2, m1):
                returned.append((k1, actual))
                counter_p1 = 0
            hp[k2] = remaining
            self.session.ability.dranzer.after_incoming(k2, logs)
            self.committed_damage[k1] = actual
            hits = getattr(self.session.ability, "pending_landed_hits", {}).get(k1, [])
            self.committed_hits[k1] += (meteor_hits if meteor_hits is not None else
                self._landed_hit_count(actual, (amount for amount, _ in hits)))
            self._commit_nth_hit(k1, actual, logs)
            if self.session.ability.pending_critical_rewards.pop(k1, False) and actual > 0:
                logs.extend(AVC.on_crit(self.session, k1))
            self.session.ability.draciel.committed(k1, k2, m1, actual)
            self.session.ability.dranzer.committed(k1, k2, m1, actual)
            if extra is not None:
                extra.committed(k1, k2, m1, actual, logs)
            if tactical is not None:
                tactical.committed(k1, k2, m1, actual, logs)
            if actual > 0:
                wolborg.add_stack(self.session, k1, logs, reason="clash hit")
            if raw_p1 > 0:
                wolborg.true_frost_reflect(self.session, k2, k1, raw_p1, logs)
                if m2 == MOVE_DEFENSE or matchup_p1 == "lose":
                    wolborg.add_stack(self.session, k2, logs, reason="block/deflect")
        if m2 not in (MOVE_STAMINA, MOVE_CHARGE, "time_frozen") or whip2:
            dmg_p2, true_part = self._incoming_attack_parts(k2, k1, m2, dmg_p2, logs)
            raw_p2 = dmg_p2
            dmg_p2, _ctr, _avl = AVC.absorb_incoming(self.session, k1, k2, dmg_p2,
                                                  **({"true_part": true_part} if true_part else {}))
            logs.extend(_avl)
            if _ctr and not (engine and engine.returns_damage(k2, k1, m2)):
                count = self.session.ability.dranzer.terminal(k2, _ctr, logs)
                self.committed_counters[k1] += int(count > 0)
            dmg_p2, _imm = AVC.guard_lethal(self.session, k1, dmg_p2)
            logs.extend(_imm)
            from .type_gimmicks import hp_damage
            dmg_p2 = hp_damage(dmg_p2)
            from .combat_rules import damage_hp
            actual, meteor_hits = self._commit_special_damage(k2, k1, b2, m2, dmg_p2, logs)
            remaining = hp[k1]
            if engine and engine.returns_damage(k2, k1, m2):
                returned.append((k2, actual))
                counter_p2 = 0
            hp[k1] = remaining
            self.session.ability.dranzer.after_incoming(k1, logs)
            self.committed_damage[k2] = actual
            hits = getattr(self.session.ability, "pending_landed_hits", {}).get(k2, [])
            self.committed_hits[k2] += (meteor_hits if meteor_hits is not None else
                self._landed_hit_count(actual, (amount for amount, _ in hits)))
            self._commit_nth_hit(k2, actual, logs)
            if self.session.ability.pending_critical_rewards.pop(k2, False) and actual > 0:
                logs.extend(AVC.on_crit(self.session, k2))
            self.session.ability.draciel.committed(k2, k1, m2, actual)
            self.session.ability.dranzer.committed(k2, k1, m2, actual)
            if extra is not None:
                extra.committed(k2, k1, m2, actual, logs)
            if tactical is not None:
                tactical.committed(k2, k1, m2, actual, logs)
            if actual > 0:
                wolborg.add_stack(self.session, k2, logs, reason="clash hit")
            if raw_p2 > 0:
                wolborg.true_frost_reflect(self.session, k1, k2, raw_p2, logs)
                if m1 == MOVE_DEFENSE or matchup_p2 == "lose":
                    wolborg.add_stack(self.session, k1, logs, reason="block/deflect")

        # Commit both simultaneous hits before healing either side. A side
        # killed by this exchange cannot be revived by ordinary lifesteal.
        for key in (k1, k2):
            actual = self.committed_damage[key]
            self.session.ability.commit_landed_effects(key, actual, logs)
            self.session.ability.commit_lifesteal(key, actual, logs)
        for key, other, blade, move, matchup in (
            (k1, k2, b1, m1, matchup_p1),
            (k2, k1, b2, m2, matchup_p2),
        ):
            self.session.ability.commit_damage_dealt(
                key, other, blade, move, matchup, self.committed_damage[key], logs
            )
            # The defender's received-damage bank uses the same committed
            # amount, never the pre-mitigation damage or hit count.
            received = getattr(self.session.ability, "commit_damage_received", None)
            if callable(received):
                received(other, key, self.session.blades[other], move, matchup,
                         self.committed_damage[key], logs)
        for key in (k1, k2):
            self.session.ability.commit_reflections(key, self.committed_damage[key], logs)

        # Tagged terminal HP damage: deliberately does not re-enter abilities,
        # avatar reflection, crit rolls, or the mitigation pipeline.
        self.session.counter_damage_events = [
            {"kind": "counter", "target": key, "amount": amount}
            for key, amount in returned]
        for key, amount in returned:
            from .combat_rules import damage_hp
            actual = self.session.ability.dranzer.terminal(key, amount, logs)
            self.committed_counters[k2 if key == k1 else k1] += int(actual > 0)
            logs.append(f"↩️ **Kinetic Counter** — returns **{amount} actual HP damage**!")

        # ── Apply counter-hit reflections ─────────────────────────────────────
        # Ordinary Attack/Defense counters are mutually exclusive, but
        # authored reactions can legitimately return damage from both sides
        # of a mirror. The standard mirror pairing itself returns zero.
        if counter_p1 > 0:
            actual = self.session.ability.dranzer.terminal(k1, counter_p1, logs)
            self.committed_counters[k2] += int(actual > 0)
            logs.append(
                f"  🔰 **Counter!** {b1['name']} hits {b2['name']}'s Defense — "
                f"**{actual} actual HP damage** reflected back at {b1['name']}!"
            )
        if counter_p2 > 0:
            actual = self.session.ability.dranzer.terminal(k2, counter_p2, logs)
            self.committed_counters[k1] += int(actual > 0)
            logs.append(
                f"  🔰 **Counter!** {b2['name']} hits {b1['name']}'s Defense — "
                f"**{actual} actual HP damage** reflected back at {b2['name']}!"
            )

        og = getattr(self.session, "original_generation", None)
        if og:
            og.committed(k1, k2, m1, self.committed_damage[k1], logs)
            og.committed(k2, k1, m2, self.committed_damage[k2], logs)
        return logs

    # =========================================================================
    #  Round summary builder
    # =========================================================================

    def build_round_summary(
        self,
        p1: "discord.Member",
        p2: "discord.Member",
        k1: str,
        k2: str,
        m1: str,
        m2: str,
        dmg_p1: int,
        dmg_p2: int,
        matchup_p1: str,
        matchup_p2: str,
        extra_logs: list[str],
        round_names: Optional[dict[str, str]] = None,
        round_moves: Optional[dict[str, Optional[str]]] = None,
    ) -> list[str]:
        """Build the compact two-column round results block for Discord embeds.

        extra_logs are automatically cleaned by log_formatter.format_battle_logs()
        to deduplicate identical messages and group repeated ability effects.
        This keeps the battle log concise and readable.

        Returns a list of lines that session.py joins into an embed description.
        Layout:
          ┌──────────────────────────────────┐
          │  Round N  ·  🔴 Name  vs  🔵 Name │
          │  🔴 [move icon] Move   🔵 [move]  │
          │  ❤️ dmg dealt         ❤️ dmg dealt│
          │  ── effects / extra logs ──────── │
          │  ❤️ HP left           ❤️ HP left  │
          └──────────────────────────────────┘
        """
        # ── Move label helpers ────────────────────────────────────────────────
        from . import requiem
        MOVE_SHORT = {
            MOVE_ATTACK:  "Attack",
            MOVE_DEFENSE: "Defense",
            MOVE_STAMINA: "Stamina",
            MOVE_SPECIAL: "Special",
            MOVE_CHARGE:  "Charge",
        }

        import re as _re
        _EMOJI = _re.compile(
            "["
            "\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
            "\uFE0F\u200D\u2049\u203C\u20E3"
            "]+"
        )

        def _clean(line: str) -> str:
            """Strip emoji clutter so log lines read like plain sentences."""
            return _EMOJI.sub("", line).strip(" —-·")

        def _move_block(member, key: str, move: str, dmg: int, matchup: str) -> list[str]:
            from . import corruption
            blade = (round_names or {}).get(key) or self.session.blades[key].get("name", member.display_name)
            move_name = (
                (round_moves or {}).get(key)
                or corruption.move_display_name(self.session, key, move)
                or MOVE_SHORT.get(move, move)
            )
            out = [f"**{blade} used {move_name}!**"]
            if move in (MOVE_CHARGE,):
                out.append("Special gauge charged up!")
            elif move == MOVE_STAMINA:
                out.append("It braced and recovered stamina!")
                if dmg > 0:
                    out.append(f"Its Whip strike dealt **{dmg}** damage!")
            elif move == MOVE_DEFENSE and requiem.button_attack(self.session, key, move):
                out.append(f"It dropped its guard and its Whip strike dealt **{dmg}** damage!")
            elif move == MOVE_DEFENSE and dmg <= 0:
                out.append("Its guard was outmaneuvered!" if matchup in ("lose", "lose_grind")
                           else "It held its guard!")
            elif dmg > 0:
                if matchup == "win":
                    out.append(f"It's super effective! Dealt **{dmg}** damage!")
                elif matchup == "mirror":
                    out.append(f"They clashed head-on! **{dmg}** damage!")
                else:
                    out.append(f"It was resisted... **{dmg}** damage.")
            else:
                out.append("But it was blocked!")
            return out

        lines: list[str] = []
        b1n = (round_names or {}).get(k1) or self.session.blades[k1].get("name", p1.display_name)
        b2n = (round_names or {}).get(k2) or self.session.blades[k2].get("name", p2.display_name)

        # ── Classify extra logs per blade, extract cost lines ─────────────────
        _STA_RE  = _re.compile(r"stamina cost: (-[\d.]+)\s*→\s*`?([\d.]+)`?")
        _STAB_RE = _re.compile(r"stability ([+-]\d+).*?→\s*`?(\d+)`?")

        buckets: dict[str, list[str]] = {b1n: [], b2n: [], "": []}
        costs: dict[str, dict] = {b1n: {}, b2n: {}}
        cleaned = [_clean(l) for l in format_battle_logs(extra_logs or [])]
        w1 = b1n.split()[0] if b1n else ""
        w2 = b2n.split()[0] if b2n else ""
        def _owner(line: str) -> str:
            if b1n in line: return b1n
            if b2n in line: return b2n
            # first-word fallback (e.g. "Lord's Decree" → Lord Spriggan),
            # only when the two blades' first words differ
            if w1 != w2 and len(w1) > 3 and w1 in line: return b1n
            if w1 != w2 and len(w2) > 3 and w2 in line: return b2n
            return ""

        for line in cleaned:
            if not line:
                continue
            owner = _owner(line)
            if owner:
                ms = _STA_RE.search(line)
                mb = _STAB_RE.search(line)
                if ms:
                    c = costs[owner]
                    c["sta_d"] = c.get("sta_d", 0) + float(ms.group(1))
                    c["sta_v"] = ms.group(2)
                    continue
                if mb:
                    c = costs[owner]
                    c["stab_d"] = c.get("stab_d", 0) + int(mb.group(1))
                    c["stab_v"] = mb.group(2)
                    continue
            buckets[owner].append(line)

        def cost_line(name: str) -> str:
            c = costs[name]
            parts = []
            if "stab_d" in c:
                parts.append(f"Stability {c['stab_d']:+d} → {c['stab_v']}")
            if "sta_d" in c:
                parts.append(f"Stamina {c['sta_d']:+g} → {c['sta_v']}")
            return "  •  ".join(parts)

        # ── Player 1 block ─────────────────────────────────────────────────────
        lines += _move_block(p1, k1, m1, dmg_p1, matchup_p1)
        lines += buckets[b1n]
        cl = cost_line(b1n)
        if cl:
            lines.append(f"-# {cl}")
        lines.append("")

        # ── Player 2 block ─────────────────────────────────────────────────────
        lines += _move_block(p2, k2, m2, dmg_p2, matchup_p2)
        lines += buckets[b2n]
        cl = cost_line(b2n)
        if cl:
            lines.append(f"-# {cl}")

        # ── Shared / unattributed lines ────────────────────────────────────────
        if buckets[""]:
            lines.append("")
            lines += buckets[""]

        return lines

    # =========================================================================
    #  Private helpers
    # =========================================================================

    def _bank_charge_stack(self, key: str, blade: dict) -> list[str]:
        """Bank one Charge stack, and steady the blade slightly.

        Charge used to be a pure skip-turn: +50 gauge and nothing else, while
        `damage_rules` hands an attacker its best multiplier in the game
        against it. Banking gives the turn a payoff worth the exposure — and
        the stacks are knocked loose if the charge is interrupted (see
        DamageFilter._break_charge_stacks), so it stays a gamble.

        Inert unless the blade authored `button_profile.charge.max_stacks`.
        """
        cfg = button_profile.charge_cfg(blade)
        if cfg["max_stacks"] <= 0:
            return []
        eng = self.session.ability
        cur = int(eng.counters.get((key, "charge_stack"), 0))
        if cur >= cfg["max_stacks"]:
            return [f"  🔋 **Overcharge** — {blade.get('name', '?')} is already "
                    f"at maximum charge ({cur}/{cfg['max_stacks']})."]
        eng.counters[(key, "charge_stack")] = cur + 1
        logs = [f"  🔋 **Overcharge** — {blade.get('name', '?')} banks a charge "
                f"stack ({cur + 1}/{cfg['max_stacks']})!"]
        steady = cfg["stability_per_stack"]
        if steady > 0:
            try:
                logs.extend(
                    self.session.stability_manager._apply(key, steady) or [])
            except Exception:                            # noqa: BLE001
                pass
        return logs

    def _resolve_special(
        self,
        mkey:   str,
        okey:   str,
        mmove:  str,
        mblade: dict,
        oblade: dict,
        logs:   list[str],
    ) -> tuple[int, list[str]]:
        """Resolve a MOVE_SPECIAL: multi-hit loop with per-hit procs."""
        from . import wolborg
        if wolborg.is_wolborg(mblade):
            from .purification import effective_stats
            def_stats = effective_stats(self.session, okey)
            _spc = getattr(self.session, "special_stats", {}).get(mkey)
            actual, result = wolborg.resolve_special(
                self.session, mkey, okey, mblade, oblade,
                _spc, float(def_stats.get("defense", 0)), logs,
            )
            if not hasattr(self, "_direct_landed_hits"):
                self._direct_landed_hits = {}
            self._direct_landed_hits[mkey] = self._landed_hit_count(actual, result.get("hits", []))
            return 0, logs
        sm         = self.session.stamina_manager
        ab_eng     = self.session.ability
        # The effective special stat scales the authored damage — this is what
        # makes a Special grow with the bey's level. Absent (older sessions,
        # tests) it resolves to the printed damage exactly.
        # Partial defense-pierce and a per-hit damage floor, both authored on
        # `special_move` alongside `ignores_defense` — `defense_manager`'s
        # partial-pierce path (`pierce_pct`) is bypassed for Specials entirely
        # (see below), so a Special that only wants to shave a few percent off
        # mitigation, rather than ignore it outright, had no way to say so.
        _sm_block    = mblade.get("special_move") or {}
        # Eclipse Thunderbird Omega Special check
        is_omega = False
        if _sm_block.get("omega_special") and getattr(ab_eng, "eclipse_phase", {}).get(mkey) and not getattr(ab_eng, "eclipse_sealed", {}).get(mkey):
            _sm_block = dict(_sm_block["omega_special"])
            is_omega = True
            if hasattr(ab_eng, "eclipse_sealed"):
                ab_eng.eclipse_sealed[mkey] = True
                ab_eng.eclipse_sealed[(mkey, "eclipse_flight")] = True
            if hasattr(ab_eng, "eclipse_phase"):
                ab_eng.eclipse_phase[mkey] = False
            logs.append("🌌 **FINAL ECLIPSE FLIGHT (Ω Special)** — Eclipse Thunderbird crashes down with catastrophic cosmic fury! Eclipse Flight is permanently sealed.")
        # Using the authored Burst Special spends its cooldown even when
        # silence or ability disabling suppresses the on_special rider.
        if (mblade.get("special_requires") or {}).get("cooldown_name") == "burst_finisher":
            ab_eng.cooldowns[(mkey, "burst_finisher")] = 4
        _min_hit_dmg = int(_sm_block.get("min_hit_damage", 0) or 0)
        from . import corruption
        _spc = getattr(self.session, "special_stats", {}).get(mkey)
        from .purification import effective_stats
        og = getattr(self.session, "original_generation", None)
        if og:
            og.preprocess(mkey, okey, effective_stats(self.session, okey))
        _live_stats = effective_stats(self.session, mkey)
        hits, per_hit, flavour, ignores_def = resolve_special(dict(mblade, special_move=_sm_block), _spc, _live_stats)
        if is_omega and _sm_block.get("atk_pct"):
            omega_atk_bonus = int(round(_live_stats.get("attack", 0) * (float(_sm_block["atk_pct"]) / 100.0)))
            per_hit += omega_atk_bonus
            logs.append(f"  ⚡ **Ω Impact** — +{omega_atk_bonus} bonus damage from modified Attack ({_sm_block['atk_pct']}%)!")
        phoenix = ab_eng.dranzer
        native_phoenix_special = phoenix.owned(mkey) and not unknown_rules.is_unknown(self.session, mkey)
        if native_phoenix_special:
            hits = phoenix.special_hits(mkey)
            if not hasattr(self, 'phoenix_hit_parts'): self.phoenix_hit_parts = {}
            self.phoenix_hit_parts[mkey] = []
        elif hasattr(self, 'phoenix_hit_parts'):
            self.phoenix_hit_parts.pop(mkey, None)
        # Abilities can grant extra hits (e.g. a max-stack payoff). Consumed
        # here so it applies to exactly one Special, then clears.
        _extra = 0
        try:
            _extra = int(getattr(ab_eng, "extra_special_hits", {}).pop(mkey, 0) or 0)
        except Exception:
            _extra = 0
        if _extra > 0:
            hits += _extra
            logs.append(
                f"  ⚔️ **Max Stacks** — +{_extra} bonus hit"
                f"{'s' if _extra > 1 else ''} ({_extra * per_hit} extra damage)!"
            )
        # ── Avatar multi-hit modifiers ───────────────────────────────────────
        hits, per_hit, _mh_logs = AVC.multi_hit_shape(
            self.session, mkey, hits, per_hit)
        logs.extend(_mh_logs)

        mult       = (1.0 if _sm_block.get("damage_formula")
                      else self.session.stat_mult.get(mkey, 1.0))
        # ── Honor active defense-pierce turns for Special moves ──────────────
        # preprocess_defender_stats is bypassed for SPECIAL, so we check and
        # consume ignore_defense_turns here manually.  If the attacker has an
        # active pierce buff, the Special also ignores defense (and the turns
        # are decremented so the buff doesn't last forever).
        pierce_logged = False
        pierce_turns = self.session.status.get_duration("ignore_defense_turns", mkey)
        if pierce_turns > 0:
            ignores_def = True
            # Decrement directly — set_duration() is a max-merge and can't reduce
            d = self.session.status.ignore_defense_turns
            d[mkey] = max(0, pierce_turns - 1)
            logs.append(
                f"  🎯 **Defense Pierce** — {mblade['name']} Special IGNORES all defense!"
            )
            pierce_logged = True

        self.session._damage_bypass = {mkey: ignores_def}

        if flavour:
            logs.append(f"  🌟 {flavour[0]}")
        if hits > 1:
            logs.append(f"  ⚡ **{hits}-hit barrage begins!**")
        # Only log native ignores_def here; the buff branch above already logged
        # when pierce_logged=True, so skip to avoid printing the same line twice.
        if ignores_def and not pierce_logged:
            logs.append(
                f"  🎯 **{mblade['name']}** — Special IGNORES all defense!"
            )

        # Blades in SELF_MANAGED_HITS apply their own hits directly to
        # session.hp inside _on_special / apply_new_special.  The outer loop
        # still runs so per-hit procs, gauges, and ability.apply() side-effects
        # (buffs, silences) fire normally — but we skip adding hit_dmg to
        # total_dmg and skip the stamina gauge for "dmg_taken" to avoid
        # double-counting damage that was already deducted from hp.
        self_managed = mblade.get("name", "") in SELF_MANAGED_HITS

        # Per-hit damage, in order. A `damage_per_hit` LIST was being averaged
        # by resolve_special, so "110 then 70" became 90/90 and the authored
        # shape of a front-loaded Special never reached the stadium. A scalar
        # blade gets its value repeated, which is byte-identical to before.
        from .damage_rules import resolve_special_hits
        try:
            hit_table = resolve_special_hits(mblade, _spc, _live_stats)
        except Exception:                                # noqa: BLE001
            hit_table = [per_hit] * max(1, hits)
        _authored = len(hit_table)
        # Extra hits granted by an ability are appended at the base value; the
        # authored table only describes the authored hits.
        while len(hit_table) < hits:
            hit_table.append(per_hit)

        # The avatar's per-hit multiplier, applied to the AUTHORED hits.
        #
        # `multi_hit_shape` above already folded it into `per_hit`, but this
        # table is rebuilt from the blade's authored damages and `per_hit` now
        # only reaches the filler entries appended just above. So the bonus was
        # landing on the extra hits and none of the real ones: four avatars
        # advertised a bonus on every hit, printed it in the battle log, and
        # changed almost nothing. Slicing to `_authored` is what stops the
        # filler — which already carries it — from being multiplied twice.
        _mh_mult = AVC.multi_hit_mult(self.session, mkey, hits)
        if _mh_mult != 1.0:
            for _i in range(min(_authored, len(hit_table))):
                hit_table[_i] = int(round(hit_table[_i] * _mh_mult))
        _cs_mult = corruption.special_damage_multiplier(self.session, mkey)
        if _sm_block.get("damage_formula") and not corruption.is_legacy(self.session, mkey):
            _cs_mult = corruption.move_multiplier(self.session, mkey)
        if _cs_mult != 1.0:
            per_hit = int(round(per_hit * _cs_mult))
            hit_table = [int(round(v * _cs_mult)) for v in hit_table]

        # Optional per-hit rider that reads live battle state. Authored as
        # `special_move.per_hit_bonus`, one entry per hit, null where a hit has
        # none. Only one source is supported so far — the stability the enemy
        # has already lost — which is what lets a finisher hit harder the more
        # it has already rattled its opponent.
        bonus_table = (mblade.get("special_move") or {}).get("per_hit_bonus") or []

        def _rider(idx: int) -> tuple[int, str]:
            if idx >= len(bonus_table) or not isinstance(bonus_table[idx], dict):
                return 0, ""
            spec = bonus_table[idx]
            if spec.get("source") == "own_stamina_above":
                # Reward for firing while still spinning strongly: every whole
                # point of stamina above `threshold` is worth `per`, capped at
                # `max_stacks`. Reads the CURRENT bar, so the bonus is the
                # player's to earn by holding stamina back rather than a flat
                # rider they always get.
                try:
                    sp = float(self.session.stamina_manager.stamina.get(mkey, 0.0))
                    thr = float(spec.get("threshold", 7))
                    stacks = int(math.floor(sp - thr))
                    stacks = max(0, min(int(spec.get("max_stacks", 3)), stacks))
                    if stacks <= 0:
                        return 0, ""
                    amount = stacks * int(spec.get("per", 50))
                    return amount, (f"  🌪️ **Adaptive Punish** — {sp:.1f} stamina "
                                    f"→ {stacks} stack(s), **+{amount}** damage!")
                except Exception:                        # noqa: BLE001
                    return 0, ""
            if spec.get("source") != "enemy_stability_lost":
                return 0, ""
            try:
                stab = self.session.stability_manager
                # `max` is the per-player starting value AND the ceiling, so it
                # is the only correct baseline — a type whose blades start at
                # 120 has lost nothing at 120, not -20.
                start = float(stab.max.get(okey, 100) or 100)
                now = float(stab.stability.get(okey, start))
                lost = max(0.0, start - now)
                amount = int(math.floor(lost * float(spec.get("pct", 0.5))))
                if amount <= 0:
                    return 0, ""
                return amount, (f"  💀 **Judgment** — {int(lost)} stability "
                                f"already lost → **+{amount}** damage!")
            except Exception:                            # noqa: BLE001
                return 0, ""

        # Cumulative Special amp from the `special_amp_stack` op. Read ONCE and
        # applied to the base of every hit, so a 2-hit Special is amplified
        # twice in total rather than squared.
        _amp = 1.0
        try:
            _amp += float(getattr(ab_eng, "special_amp_stack", {}).get(mkey, 0.0))
        except Exception:                                # noqa: BLE001
            _amp = 1.0
        if _amp > 1.0:
            logs.append(f"  💀 **Grave Decree** — Special damage "
                        f"×{_amp:.2f} from accumulated judgement!")

        total_dmg = 0
        chain_crit_active = False
        has_chain_crit = bool(_sm_block.get("chain_crit"))
        if not hasattr(self, "_active_crit_hits"):
            self._active_crit_hits = {}
        self._active_crit_hits.pop(mkey, None)
        _tg_engine = getattr(self.session, "type_gimmicks", None)
        _has_special_crit = bool(
            (_tg_engine and _tg_engine.critical_applies(mkey, MOVE_SPECIAL))
            or getattr(ab_eng, "special_guaranteed_crit", {}).get(mkey, False)
        )
        sp_move_crit_specs, sp_per_hit_crit_specs = (
            self._crit_specs_for(mkey, mblade, MOVE_SPECIAL)
            if (not self_managed and hits > 0 and not _has_special_crit)
            else ([], [])
        )
        sp_base_crit = (
            self._roll_crit_specs(sp_move_crit_specs, per_hit_flag=False, defender_key=okey)
            if sp_move_crit_specs
            else None
        )
        for hit_n in range(hits):
            if sp_base_crit is not None:
                self._active_crit_hits[mkey] = sp_base_crit
            elif sp_per_hit_crit_specs and not _has_special_crit:
                sub_sp_crit = self._roll_crit_specs(sp_per_hit_crit_specs, per_hit_flag=True, defender_key=okey)
                if sub_sp_crit is not None:
                    self._active_crit_hits[mkey] = sub_sp_crit
                else:
                    self._active_crit_hits.pop(mkey, None)
            else:
                self._active_crit_hits.pop(mkey, None)
            base_for_hit = hit_table[hit_n] if hit_n < len(hit_table) else per_hit
            if native_phoenix_special:
                # Native formula already reads the boosted effective ATK. Only
                # apply earned Corruption move power, not its stat bonus twice.
                base_for_hit = phoenix.special_damage(mkey, okey, hit_n) * _mh_mult * corruption.move_multiplier(self.session, mkey)
            base_for_hit = math.ceil(base_for_hit * _amp)
            rider, rider_log = _rider(hit_n)
            if rider_log:
                logs.append(rider_log)
            hit_base = math.ceil((base_for_hit + rider) * mult)
            if has_chain_crit:
                if not chain_crit_active:
                    crit_chance = max(0.25, getattr(ab_eng, "crit_chance_bonus", {}).get(mkey, 0.0))
                    if hasattr(ab_eng, "incoming_crit_chance_reduction"):
                        crit_chance = max(0.0, crit_chance - ab_eng.incoming_crit_chance_reduction(okey))
                    if random.random() < crit_chance:
                        chain_crit_active = True
                        logs.append(f"  💥 **CHAIN CRIT ACTIVATED!** — Hit {hit_n + 1} scores a Critical Hit! All subsequent strikes locked to Critical Hits!")
                if chain_crit_active:
                    crit_mult = getattr(ab_eng, "crit_damage_mult", {}).get(mkey, 1.5)
                    if hasattr(ab_eng, "mitigate_crit_multiplier"):
                        crit_mult = ab_eng.mitigate_crit_multiplier(okey, crit_mult)
                    hit_base = math.ceil(hit_base * crit_mult)
            if (_sm_block.get('non_damage') and hit_n >= _authored
                    and hit_base <= 0):
                # A DSL-created Special has no printed hit damage. Its avatar
                # filler hits reuse the raw on_special payload; normal per-hit
                # procs, crits and defenses still resolve independently below.
                hit_base = getattr(ab_eng, 'generated_special_damage', {}).get(mkey, 0)

            # Per-hit proc (on_hit abilities — Reckless Fury etc.)
            hit_base, proc_logs = self.session.ability.process_hit_proc(
                mkey, mblade, okey, hit_base
            )
            logs.extend(proc_logs)

            # is_first_hit=True only on the first hit (controls buff ticking and
            # on_special firing).  is_last_hit=True only on the final hit so
            # revival and KO-resist project the full cumulative damage correctly.
            is_first = hit_n == 0
            is_last  = hit_n == hits - 1

            hit_dmg, _, ab_logs = self.session.ability.apply(
                mkey, okey, mblade, oblade, MOVE_SPECIAL, "win", hit_base, 0,
                is_first_hit=is_first,
                cumulative_dmg=total_dmg,
                is_last_hit=is_last,
                avatar_special_pending=True,
                minimum_hit_damage=_min_hit_dmg,
            )

            if _tg_engine is None and not self_managed and mkey in self._active_crit_hits:
                c_sp_pend = self._active_crit_hits.get(mkey)
                hit_dmg = self._apply_crit_fallback(
                    mkey, okey, mblade, hit_dmg, logs,
                    c_sp_pend,
                    log_hit=bool(is_first or (c_sp_pend and len(c_sp_pend) >= 3 and c_sp_pend[2])),
                )

            # Passive flat damage reduction (Dead Phoenix / Undying Blaze)
            # Skipped if the Special explicitly ignores defense
            if not ignores_def and not getattr(self.session, "type_gimmicks", None):
                hit_dmg, logs = self._apply_passive_reduction(okey, oblade, hit_dmg, logs)

            # Gauge — defender gains from taking damage; attacker does NOT gain
            # gauge from their own Special move (they just consumed the full
            # gauge to fire it — awarding per-hit "attack" gauge immediately
            # refunds a chunk of what was spent, effectively making multi-hit
            # Specials cheaper than single-hit ones).

            if self_managed:
                # Handler already wrote to session.hp — only track gauges/logs,
                # don't add to total_dmg (session HP was already reduced).
                logs.extend(ab_logs)
                continue

            total_dmg += hit_dmg
            if native_phoenix_special:
                phoenix.special_landed(mkey, okey, hit_n, hit_dmg)
                self.phoenix_hit_parts[mkey].append(hit_dmg)

            if hit_dmg > 0 and not getattr(self.session, 'defer_landed_hit_effects', False):
                sm.add_gauge(okey, "dmg_taken")

            logs.extend(ab_logs)
            if hits > 1:
                logs.append(f"  💥 **Hit {hit_n + 1}/{hits}** — **{hit_dmg} dmg** before avatar defenses")

        self._active_crit_hits.pop(mkey, None)
        if hits > 1:
            logs.append(f"  🔥 **Special damage before avatar defenses: {total_dmg}**")

        from . import requiem, special_guard
        requiem.cast(self.session, mkey, mblade, logs)
        unknown_rules.special_cast(self.session, mkey, okey, logs)
        special_guard.activate_block(self.session, mkey, mblade, _sm_block, logs)
        special_guard.activate_evasion(self.session, mkey, mblade, _sm_block, logs)

        return total_dmg, logs

    def _commit_nth_hit(self, key, actual, logs):
        pending = getattr(self, 'pending_nth_hits', {})
        if key not in pending:
            return
        lines = pending.pop(key)
        if actual > 0:
            counts = getattr(self.session, '_avatar_hit_counts', {})
            counts[key] = counts.get(key, 0) + 1
            self.session._avatar_hit_counts = counts
            logs.extend(lines)

    def _apply_passive_reduction(
        self,
        okey:     str,
        oblade:   dict,
        dmg_dealt: int,
        logs:     list[str],
    ) -> tuple[int, list[str]]:
        """Apply stacked passive flat damage reductions from defender's active abilities."""
        gen = self._genetic_engine()
        reds = (
            gen.passive_damage_reductions(okey, oblade)
            if gen is not None
            else [
                (_oab.get("name", "Passive"), _oab.get("passive_damage_reduction", 0))
                for _oab in self.session.ability._get_abilities(oblade, okey)
                if _oab.get("passive_damage_reduction", 0)
            ]
        )
        for ab_name, _red in reds:
            if _red and dmg_dealt > 0:
                dmg_dealt = max(0, dmg_dealt - _red)
                red_txt = int(_red) if float(_red).is_integer() else _red
                logs.append(
                    f"  🦅 **{ab_name}** — "
                    f"{oblade['name']} reduces incoming damage by **{red_txt}**!"
                )
        return dmg_dealt, logs

    def _apply_atk_type_mod(
        self,
        mkey:     str,
        mblade:   dict,
        mmove:    str,
        dmg_dealt: int,
        logs:     list[str],
        okey:     str = "",
    ) -> tuple[int, list[str]]:
        """Apply outgoing Attack-type stat modifier.

        Gated behind type-advantage: the attacker's bonus only activates when
        resolve_active_bonuses() says their side is active for this matchup.
        Mirror matchups (attack vs attack, defense vs defense, stamina vs
        stamina) return (False, False) so neither side gets a bonus.
        """
        from cogs.abilities.type_system import resolve_active_bonuses
        atk_type_mod = self.session.type_mods.get(mkey)
        if atk_type_mod and dmg_dealt > 0 and mmove == MOVE_ATTACK:
            # Resolve advantage gate
            enemy_mod  = self.session.type_mods.get(okey)
            enemy_type = enemy_mod.btype if enemy_mod else ""
            a_active, _ = resolve_active_bonuses(atk_type_mod.btype, enemy_type)
            if not a_active:
                return dmg_dealt, logs
            pre = dmg_dealt
            dmg_dealt = atk_type_mod.apply_attack(dmg_dealt)
            if dmg_dealt != pre:
                logs.append(
                    f"  ⚔️ **Type Bonus ({atk_type_mod.btype.title()})** — "
                        f"{mblade['name']} deals +**{dmg_dealt - pre}** bonus dmg!"
                    )
            # Attack's signature effect: a landing Attack knocks the opponent
            # off its axis. Only Attack gets it, and only while advantaged —
            # which by the chart means against Stamina, or against Balance.
            logs.extend(self._type_signature_attack(mkey, okey, enemy_type,
                                                    atk_type_mod))
        return dmg_dealt, logs

    def _type_signature_attack(self, mkey: str, okey: str, enemy_type: str,
                               mod) -> list[str]:
        """Attack-type advantage: strip stability from the defender."""
        from cogs.abilities.type_system import (
            ATTACK_STABILITY_STRIP, BALANCE_EFFECT_SCALE, normalise_type)
        if normalise_type(getattr(mod, "btype", "")) != "attack":
            return []
        amount = ATTACK_STABILITY_STRIP
        # Balance is never FULLY disadvantaged — it eats half of any signature
        # effect aimed at it. That is the counterweight to Balance also
        # granting its opponent a full bonus.
        if normalise_type(enemy_type) == "balance":
            amount = max(1, int(round(amount * BALANCE_EFFECT_SCALE)))
        sm = getattr(self.session, "stability_manager", None)
        if sm is None:
            return []
        try:
            out = sm._apply(okey, -amount)
        except Exception:                            # noqa: BLE001
            return []
        return [f"  💢 **Type Edge (Attack)** — stability -{amount}!"] + list(out or [])

    def _apply_def_type_mod(
        self,
        okey:     str,
        oblade:   dict,
        dmg_dealt: int,
        logs:     list[str],
        mkey:     str = "",
    ) -> tuple[int, list[str]]:
        """Apply incoming Defense-type stat modifier.

        Gated behind type-advantage: the defender's bonus only activates when
        resolve_active_bonuses() says their side (b_active) is active for
        this matchup.  Mirror matchups suppress both sides.
        """
        from cogs.abilities.type_system import resolve_active_bonuses
        def_type_mod = self.session.type_mods.get(okey)
        if def_type_mod is not None and dmg_dealt > 0:
            atk_mod    = self.session.type_mods.get(mkey)
            atk_type   = atk_mod.btype if atk_mod else ""
            _, b_active = resolve_active_bonuses(atk_type, def_type_mod.btype)
            if not b_active:
                return dmg_dealt, logs
            pre = dmg_dealt
            dmg_dealt = def_type_mod.apply_defense(dmg_dealt)
            if dmg_dealt != pre:
                logs.append(
                    f"  🛡️ **Type Mitigation ({def_type_mod.btype.title()})** — "
                    f"{oblade['name']} reduces damage by **{pre - dmg_dealt}**!"
                )
                # Defence's signature effect: what it absorbs, it sends back.
                # The mitigated amount is already computed right here, so this
                # costs nothing and is self-limiting — a bigger hit reflects
                # more, a hit it barely felt reflects nothing.
                logs.extend(self._type_signature_defense(
                    okey, mkey, atk_type, def_type_mod, pre - dmg_dealt))
        return dmg_dealt, logs

    def _type_signature_defense(self, okey: str, mkey: str, atk_type: str,
                                mod, mitigated: int) -> list[str]:
        """Defence-type advantage: return part of what it just absorbed."""
        from cogs.abilities.type_system import (
            DEFENSE_REFLECT, BALANCE_EFFECT_SCALE, normalise_type)
        if normalise_type(getattr(mod, "btype", "")) != "defense" or mitigated <= 0:
            return []
        pct = DEFENSE_REFLECT
        if normalise_type(atk_type) == "balance":
            pct *= BALANCE_EFFECT_SCALE
        back = int(mitigated * pct)
        if back <= 0:
            return []
        hp = getattr(self.session, "hp", None)
        if hp is None or mkey not in hp:
            return []
        from .combat_rules import commit_hp_damage
        back = commit_hp_damage(self.session, mkey, back)
        name = self.session.blades.get(mkey, {}).get("name", "the attacker")
        return [f"  🔃 **Type Edge (Defense)** — **{back}** of that came "
                f"straight back at {name}!"]

    def _update_gauge(
        self,
        mkey:   str,
        okey:   str,
        mmove:  str,
        dmg_dealt: int,
    ) -> None:
        """Update special gauge based on the move and damage dealt.

        NOTE: MOVE_STAMINA and MOVE_CHARGE gauge additions are handled by
        session._resolve_round_inner before resolve_pair is called — do NOT
        add them here or the player gets double gauge credit.
        MOVE_SPECIAL gauge is added per-hit inside _resolve_special — skip here.
        """
        sm = self.session.stamina_manager

        if mmove == MOVE_ATTACK:
            sm.add_gauge(mkey, "attack")
        elif mmove == MOVE_DEFENSE:
            sm.add_gauge(mkey, "defense")
        # MOVE_STAMINA: gauge handled by session.py (sm.add_gauge "stamina")
        # MOVE_CHARGE:  gauge handled by session.py (sm.add_gauge "charge")
        # MOVE_SPECIAL: gauge handled per-hit in _resolve_special

        # Defender gains gauge from taking damage (attack only)
        if (dmg_dealt > 0 and mmove == MOVE_ATTACK
                and not getattr(self.session, 'defer_landed_hit_effects', False)):
            sm.add_gauge(okey, "dmg_taken")
