"""
story_ai.py — the School League opponent, driving a real PvP battle.

What this is, and what it is not
--------------------------------
Story Mode fights run on `cogs/battle/session.py` — the same `BattleSession`
that `;battle` uses, with stability, ring-outs, the full ability DSL, named
Special moves, status effects and the real damage pipeline. None of that
existed in Story before; it ran on the boss resolver, where a blade's ability
did nothing and its Special was `attack × 2.6`.

What Story keeps from the boss engine is its **brain**, not its rules:
`OpponentModel` and the `DIFFICULTY` ladder are pure — they take move strings
and a couple of numbers, and know nothing about any engine. That is the IQ 1–5
dial the League's difficulty modes are built on.

The lossy part, stated plainly
------------------------------
`boss_ai.choose_move` searches by cloning a `Fighter` and calling
`boss_ai.resolve`. A `BattleSession` cannot be cloned — its state lives across
eight managers and resolving mutates them — so the search runs on a
**projection** of the live session into a `Fighter` pair.

The projection carries HP, the three combat stats, stamina and gauge. It does
not carry stability, shields, burns or ability state, so the search cannot see
a ring-out coming. The opponent therefore plays a good move, not a perfect one,
and that is an accepted trade rather than an oversight: the alternative is a
second combat engine, which is the thing this rewrite exists to delete.

The stamina trap
----------------
`boss_ai.STAMINA_COST` is a **separate, stale copy** of the cost table —
1.5 / 1.5 / 0 / 1.0 / 3.0 against the live
`stamina_manager.STAMINA_COST` of 2.2 / 2.2 / 0 / 1.5 / 4.4. Left alone, the
search would happily pick a Special the real session cannot pay for, and
`deduct_cost` would drive the opponent into a stamina KO it never chose. Every
move is re-checked before it is used — by asking
`stamina_manager.cost_for(key, move)`, NOT by reading a table.

That distinction is the whole guard, and it was briefly lost. This used to
re-check against `stamina_manager.STAMINA_COST`, which was correct only while
that table WAS the price. Attack and Defense now scale with the blade's own
stats, so the table became the base of a curve rather than the answer, and a
guard that read it cleared moves the session could not pay for — reintroducing
the exact KO described above. Ask the manager; it is the only thing that knows.
"""

from __future__ import annotations

import logging
from typing import Optional

from cogs.battle import special_gate
from cogs.battle.boss import boss_ai as ai
from cogs.core.constants import (
    MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA,
    STABILITY_ATTACK_HIT, STABILITY_DEF_PASSIVE, STABILITY_STAMINA_RECOVERY,
)

log = logging.getLogger("beyblade_bot.story.ai")

# Cheapest first, so the fallback ladder degrades gracefully. Stamina costs
# nothing and is therefore always affordable — the guaranteed last resort.
_FALLBACK_ORDER = (MOVE_STAMINA, MOVE_CHARGE, MOVE_DEFENSE, MOVE_ATTACK,
                   MOVE_SPECIAL)

# ── The ring-out guard ───────────────────────────────────────────────────────
#
# What the projection cannot see is stability, and stability is what ends a
# large share of these battles: attacking costs the ATTACKER 10, defending
# costs the DEFENDER 6, and the Stamina action is the only move that puts any
# back. A search blind to that will happily attack itself off the ring on the
# turn it was winning.
#
# So one thing the search does not know is handed to it directly: do not play a
# move that rings you out when a legal move exists that does not. It is a
# decision improvement, not a stat multiplier — which is the whole basis the
# difficulty modes were asked to be built on.
#
# HOW MUCH IT IS WORTH, measured rather than assumed. Paired runs, identical
# seeds, 160 matches per cell, a level-100 player against the whole League:
#
#     Normal    IQ 3                 91.2% player win rate
#     Nightmare IQ 5, guard off      85.6%
#     Nightmare IQ 5, guard on       83.8%
#
# So the IQ rung is doing the work — 5.6 points — and this guard adds about
# 1.8 more, which at n=160 is three matches and inside the noise. It fires
# roughly once every 24 battles, because reaching 0 stability takes ten
# straight attacks and most battles end first. Keep it because never ringing
# yourself out is strictly correct play and it costs one comparison; do not
# reach for it as the lever if Nightmare ever needs to be genuinely harder.
#
# The numbers are imported from the real table rather than retyped. They are
# the guaranteed component only; counters, clashes and blocks move stability
# too and depend on what the other side plays, which is exactly the part that
# cannot be known when the move is chosen.
_SELF_STABILITY = {
    MOVE_ATTACK:  STABILITY_ATTACK_HIT,          # -10
    MOVE_DEFENSE: STABILITY_DEF_PASSIVE,         # -6
    MOVE_STAMINA: STABILITY_STAMINA_RECOVERY,    # +25
    MOVE_CHARGE:  0,
    MOVE_SPECIAL: 0,
}

# Both high-IQ rungs guard stability; lower rungs retain their behavior.
STABILITY_GUARD_RUNGS = frozenset({"nightmare", "grandmaster"})


def affordable(session, key: str, move: str) -> bool:
    """Can this side actually pay for `move` in the REAL session right now?

    The authority is `stamina_manager`, never `boss_ai`'s copy of the table.
    """
    if move == MOVE_DEFENSE and getattr(session, "defense_locked_turns", {}).get(key, 0) > 0:
        return False
    if move == MOVE_SPECIAL:
        # The gauge AND any second resource the blade carries. Routed through
        # special_gate so the League opponent is held to exactly the rule the
        # SPECIAL button enforces — a fourth private copy of "gauge >= 150"
        # is how an opponent ends up firing a Special the player could not.
        # gauge_max omitted so the blade's own cost is used — passing the
        # global constant here is exactly how the opponent ends up held to a
        # different rule than the player's button.
        if not special_gate.ready(
                session, key, session.blades.get(key),
                session.stamina_manager.gauge.get(key, 0)):
            return False
    # `stamina_manager.cost_for`, never the STAMINA_COST table. The table is
    # only the BASE of the curve now — Attack and Defense scale with the
    # blade's stats — so reading it here cleared moves at the base price that
    # `deduct_cost` then charged at the scaled one, which is precisely the
    # stamina KO this function exists to prevent (see the module docstring).
    return session.stamina_manager.can_afford(key, move)


def legal_moves(session, key: str) -> list[str]:
    """Every move this side can pay for. Never empty — Stamina is free."""
    out = [m for m in _FALLBACK_ORDER if affordable(session, key, m)]
    return out or [MOVE_STAMINA]


def project(session, key: str, okey: str) -> ai.Fighter:
    """One side of the live session as a `boss_ai.Fighter`.

    Deliberately a snapshot: the search clones and mutates it, and nothing it
    does may reach back into the session.
    """
    sm = session.stamina_manager
    stats = (session.battle_stats or {}).get(key) or {}
    blade = (session.blades or {}).get(key) or {}
    name = blade.get("name") or key

    try:
        sp_max = float(sm.cap_for(key))
    except Exception:                                    # noqa: BLE001
        sp_max = ai.STAMINA_MAX

    # A Special's damage scales with the levelled `special` stat, and the
    # search prices Specials off `special_mult`. Without it a level-100 blade's
    # Special looks like its printed one and the opponent under-rates the most
    # expensive move it owns.
    printed_sp = float((blade.get("stats") or {}).get("special", 0) or 0)
    eff_sp = float((getattr(session, "special_stats", None) or {}).get(key, 0))
    special_mult = (max(1.0, eff_sp / printed_sp)
                    if printed_sp > 0 and eff_sp > 0 else 1.0)

    from cogs.battle.purification import effective_stats
    from cogs.battle.damage_rules import resolve_special, resolve_special_hits
    from cogs.battle import unknown_rules
    unknown_blade = unknown_rules.is_unknown_blade(blade)
    faces_unknown = unknown_rules.faces_unknown(session, key)
    stats = effective_stats(session, key)
    gimmicks = getattr(session, 'type_gimmicks', None)
    morph_factor = gimmicks.stat_multiplier(key) if gimmicks else 1
    formula_damage = (resolve_special(blade, effective_stats=stats)[1]
                      if (blade.get("special_move") or {}).get("damage_formula") else None)
    from utils.mastery_special import true_hits
    if unknown_blade or true_hits(blade):
        # Unknown and mastered Galactic Astral use an authored flat Special, not the approximate
        # attack-derived Special assumed by the generic boss search.
        formula_damage = sum(resolve_special_hits(blade, eff_sp, stats))
    from copy import deepcopy
    from cogs.battle.draciel import cost_surcharge
    draciel = getattr(getattr(session, 'ability', None), 'draciel', None)
    draciel_state = deepcopy(draciel.states.get(key, {})) if draciel else {}
    if draciel_state:
        draciel_state['clock'] = session.round
    # Effective stats/costs already contain the live Draciel modifiers. Remove
    # those once before the projected Fighter reapplies its cloned runtime.
    draciel_attack = draciel.stat_multiplier(key, 'attack') if draciel else 1
    draciel_defense = draciel.stat_multiplier(key, 'defense') if draciel else 1
    phoenix = getattr(getattr(session, 'ability', None), 'dranzer', None)
    phoenix_state = deepcopy(phoenix.states.get(key, {})) if phoenix else {}
    if phoenix and (phoenix.owned(key) or phoenix_state.get('transfers') or phoenix_state.get('shred_until', -1) >= session.round):
        phoenix_state['_source_key'] = key
        phoenix_state['statuses'] = {
            attr: deepcopy(getattr(session.status, attr).get(key, [] if attr == 'active_buffs' else 0))
            for attr in ('silenced_turns', 'burn_stacks', 'burn_duration', 'burn_dmg', 'ability_2_disabled')}
    else:
        phoenix_state = {}
    if phoenix_state: phoenix_state['clock'] = session.round
    base_stats = effective_stats(session, key, include_dranzer=False)
    def base_cost(move):
        cost = sm.cost_for(key, move)
        if phoenix and phoenix.enabled(key) and phoenix.owned(key) == 'GT':
            stacks = phoenix_state.get('turbo', 0) if phoenix_state.get('turbo_until', -1) >= session.round else 0
            cost = cost / (1 - .05 * stacks) - (1 if phoenix.secondary(key) and stacks == 3 and move == 'attack' else 0)
        return cost - cost_surcharge(draciel_state, session.round, move)
    return ai.Fighter(
        ability_blade=deepcopy(blade),
        draciel_state=draciel_state,
        dranzer_state=phoenix_state,
        combat_round=session.round - 1,
        special_damage=formula_damage,
        special_hits=max(1, int((blade.get("special_move") or {}).get("hits", 1))) if true_hits(blade) else 1,
        special_true_damage=bool(unknown_blade and blade["special_move"].get("true_damage")),
        unknown_defense_break_until=unknown_rules.defense_break_until(session, key),
        invulnerable_turns=getattr(getattr(session, "status", None), "invulnerable_turns", {}).get(key, 0),
        bey_type=blade.get("type", ""), level=stats.get("level", 1),
        stats_pretyped=True,
        morph_rounds=gimmicks.states[key].adaptive_morph_rounds if gimmicks else 0,
        morph_stat_factor=morph_factor,
        morph_hp_factor=morph_factor,
        base_max_hp=float(session.max_hp_per_player.get(key, 1)) / morph_factor,
        gimmick_controls=gimmicks.export_controls(key) if gimmicks else [],
        move_costs={move: base_cost(move) for move in ai.ALL_MOVES},
        name=str(name),
        hp=float(session.hp.get(key, 0)),
        max_hp=float(session.max_hp_per_player.get(key, 1) or 1),
        attack=float(base_stats.get("attack", 0)) / morph_factor / draciel_attack,
        defense=float(base_stats.get("defense", 0)) / morph_factor / draciel_defense / unknown_rules.defense_break_factor(session, key),
        stamina_stat=float(stats.get("stamina", 0)) / morph_factor,
        sp=float(sm.stamina.get(key, 0.0)),
        sp_max=sp_max,
        gauge=float(sm.gauge.get(key, 0.0)),
        # `is_boss` stays False. It is the heal-ceiling flag, and a League
        # opponent is a blade at level 100, not a raid boss.
        is_boss=False,
        dmg_mult=ai.type_damage_mult(blade.get("type")) * (1.5 if unknown_blade else 1.0),
        special_mult=special_mult,
        hp_heal_lock_after=(unknown_rules.HEAL_LOCK_AFTER_TURN if faces_unknown else None),
        stamina_heal_lock_until=(getattr(session, "_unknown_stamina_heal_until", {}).get(key, 0)
                                 if faces_unknown else 0),
    )


def stability_after(session, key: str, move: str) -> float:
    """This side's stability after playing `move`, as far as it can be known."""
    try:
        cur = float(session.stability_manager.stability.get(key, 0))
    except Exception:                                    # noqa: BLE001
        return 1.0
    return cur + _SELF_STABILITY.get(move, 0)


def guard_ringout(session, key: str, okey: str, move: str, legal: list[str],
                  values: Optional[dict] = None) -> str:
    """Swap out a move that would ring this side out, if anything else will do.

    Returns `move` unchanged when it is survivable, when stability is not in
    play for this matchup at all, or when every legal move loses — a guard that
    invented an illegal move to survive would be worse than the ring-out.
    """
    try:
        if not session.stability_manager.is_effects_active(key, okey):
            # Stability is inert for this type matchup, so the deltas above
            # will not be applied and predicting them would fire the guard for
            # a ring-out that cannot happen.
            return move
    except Exception:                                    # noqa: BLE001
        pass
    if stability_after(session, key, move) > 0:
        return move
    safe = [m for m in legal if stability_after(session, key, m) > 0]
    if not safe:
        return move
    if values:
        return max(safe, key=lambda m: values.get(m, float("-inf")))
    # No scores to rank by: take the move that recovers the most.
    return max(safe, key=lambda m: _SELF_STABILITY.get(m, 0))


class LeagueOpponent:
    """The NPC side of a School League battle.

    `BattleSession` asks this for a move whenever a round opens, and writes the
    answer straight into `session.moves`. It carries the small amount of
    identity the session needs — `key`, a `profile` stub, a `level` and an
    `hp_gain` — so that no profile read ever reaches the store for a player
    who does not exist.
    """

    def __init__(self, member, blade: dict, difficulty: str,
                 level: int = 100, hp_gain: int = 0,
                 rng=None, avatar_id: Optional[str] = None,
                 bit_beast_id: Optional[str] = None) -> None:
        self.member = member
        self.key = str(member.id)
        self.blade = blade
        self.difficulty = difficulty
        self.level = int(level)
        self.hp_gain = int(hp_gain)
        self.rng = rng
        # The blader card this opponent fights as. Read by
        # `BattleSession._avatar_card_for`, which looks it up straight from the
        # avatar roster — an NPC has no profile to equip anything from.
        self.avatar_id = avatar_id
        # Optional signature Bit Beast, loaded by BattleSession from the same roster.
        self.bit_beast_id = bit_beast_id
        # Read by `BattleSession._profile_for`. Empty on purpose: an opponent
        # has no parts, no avatar and no mastery.
        self.profile: dict = {}
        self.model = ai.OpponentModel()
        self._last_seen_round = 0

    # ── the IQ dial ──────────────────────────────────────────────────────────
    @property
    def decision_difficulty(self) -> str:
        return self.difficulty

    @property
    def iq(self) -> int:
        return int((ai.DIFFICULTY.get(self.decision_difficulty) or {}).get("iq", 1))

    @property
    def iq_label(self) -> str:
        return ai.IQ_LABELS.get(self.iq, "?")

    @property
    def guards_stability(self) -> bool:
        return self.difficulty in STABILITY_GUARD_RUNGS

    # ── the one method the session calls ─────────────────────────────────────
    async def choose(self, session) -> str:
        okey = next((k for k in session.moves if k != self.key), None)
        if okey is None:                                 # pragma: no cover
            return MOVE_STAMINA

        # Feed the model what the human actually did last round, so `read` and
        # `predict` have something to work with. Without this the whole
        # opponent-modelling half of the IQ ladder is inert and every rung
        # plays the same.
        try:
            last = (getattr(session, "last_moves", None) or {}).get(okey)
            if last and session.round > self._last_seen_round:
                self.model.observe(last)
                self._last_seen_round = session.round
        except Exception:                                # noqa: BLE001
            pass

        me = project(session, self.key, okey)
        foe = project(session, okey, self.key)
        if self.iq >= 5:
            # Give only the high-IQ projection the actual live defense lock,
            # breaker progress and stability reserve.
            for fighter, key, other in ((me, self.key, okey), (foe, okey, self.key)):
                fighter.defense_lock_turns = getattr(session, "defense_locked_turns", {}).get(key, 0)
                fighter.defense_break_streak = getattr(session, "atk_vs_def_streak", {}).get((key, other), 0)
                fighter.stability = session.stability_manager.stability.get(key, 100)
                fighter.max_stability = session.stability_manager.max.get(key, 100)

        values: dict = {}
        try:
            move, values = ai.choose_move(
                me, foe, self.model,
                rng=self.rng, difficulty=self.decision_difficulty)
        except Exception:                                # noqa: BLE001
            move = None

        return self.select_move(session, okey, move, values)

    def select_move(self, session, okey, move, values) -> str:
        if self.iq >= 5 and values:
            legal = legal_moves(session, self.key)
            if move not in legal:
                ranked = [m for m in legal if m in values]
                move = max(ranked, key=values.get) if ranked else move
        move = self.clamp(session, move)
        if self.guards_stability:
            legal = legal_moves(session, self.key)
            move = self.clamp(session, guard_ringout(
                session, self.key, okey, move, legal, values))
        return move

    def clamp(self, session, move: Optional[str]) -> str:
        """The chosen move, or the best affordable one under the REAL table.

        `boss_ai` carries its own stale cost table, so a move that the search
        believes is affordable may not be. Falling back to the most expensive
        move that IS affordable keeps the opponent playing rather than
        defaulting to Stamina every time the search overreaches.
        """
        legal = legal_moves(session, self.key)
        if move in legal:
            return move
        for candidate in reversed(_FALLBACK_ORDER):
            if candidate in legal:
                return candidate
        return MOVE_STAMINA



class GalacticTrialOpponent(LeagueOpponent):
    """Trial of Will: IQ 5 reads the opponent, but plays a glass cannon.

    The generic search can value damage prevention so highly that it defends
    indefinitely. Keep its opponent model and Attack/Charge ranking, but don't
    let that defensive evaluation override this encounter's offensive role.
    """
    def select_move(self, session, okey, move, values):
        from cogs.battle import button_profile

        key = self.key
        sm = session.stamina_manager
        blade = session.blades[key]
        gauge = sm.gauge.get(key, 0)
        gauge_cost = special_gate.gauge_cost(blade)
        reserve = sm.stamina.get(key, 0)
        legal = legal_moves(session, key)
        stability_active = session.stability_manager.is_effects_active(key, okey)

        def safe(candidate):
            return (candidate in legal and
                    reserve > sm.cost_for(key, candidate) and
                    (not stability_active or stability_after(session, key, candidate) > 0))

        immune = session.status.is_invulnerable(okey)
        # Don't spend Meteor Shower on a target it cannot hit.
        if not immune and safe(MOVE_SPECIAL):
            return MOVE_SPECIAL
        if gauge >= gauge_cost:
            # Preserve a loaded Special while immune or while recovering the
            # stamina to cast it safely. Charging a full gauge wastes a turn.
            return MOVE_STAMINA
        if stability_active and stability_after(session, key, MOVE_ATTACK) <= 0:
            return MOVE_STAMINA

        # A Charge that completes the gauge is worth more than another small
        # attack. Otherwise use IQ 5's pressure-move scores and predictions.
        can_charge = safe(MOVE_CHARGE)
        if immune:
            return MOVE_CHARGE if can_charge else MOVE_STAMINA
        if can_charge and gauge + button_profile.gauge_gain(blade, MOVE_CHARGE) >= gauge_cost:
            if reserve > sm.cost_for(key, MOVE_CHARGE) + sm.cost_for(key, MOVE_SPECIAL):
                return MOVE_CHARGE
            return MOVE_STAMINA

        pressure = [m for m in (MOVE_ATTACK, MOVE_CHARGE) if safe(m)]
        if not pressure:
            return MOVE_STAMINA
        if move in pressure:
            return move
        scored = [m for m in pressure if m in values]
        return max(scored, key=values.get) if scored else pressure[0]


class UnknownProModel(ai.OpponentModel):
    """Read what follows the opponent's last move, not just overall frequency."""

    def predict(self, opponent):
        base = super().predict(opponent)
        recent = self.history[-ai.MEMORY_FULL:]
        if len(recent) < 3:
            return base
        last = recent[-1]
        replies = {move: 0.0 for move in base}
        samples = 0
        for idx in range(len(recent) - 1):
            if recent[idx] == last and recent[idx + 1] in replies:
                replies[recent[idx + 1]] += self.decay ** (len(recent) - 2 - idx)
                samples += 1
        total = sum(replies.values())
        if samples < 2 or total <= 0:
            return base
        # Keep the frequency model as a prior; a couple of coincidences
        # cannot dictate the whole next move.
        weight = min(.50, samples * .12)
        return {m: (1 - weight) * prob + weight * replies[m] / total
                for m, prob in base.items()}


class UnknownOpponent(LeagueOpponent):
    """IQ 6 Pro: no deliberate suboptimal picks, live legality and ring-out guard."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.model = UnknownProModel()

    @property
    def decision_difficulty(self):
        return "grandmaster"

    @property
    def iq_label(self):
        return "Grandmaster Pro"

    @property
    def guards_stability(self):
        return True

    def select_move(self, session, okey, move, values):
        legal = legal_moves(session, self.key)
        if getattr(session, "defense_locked_turns", {}).get(self.key, 0) > 0:
            legal = [m for m in legal if m != MOVE_DEFENSE]
        if not legal:
            return MOVE_STAMINA
        # The simulation's costs and Special gates may differ from live
        # state. Rank only legal moves, instead of falling back to Stamina
        # when it chose an invalid move. Preserve a charged legal Special.
        if move == MOVE_SPECIAL and move in legal and values == {MOVE_SPECIAL: 1.0}:
            return guard_ringout(session, self.key, okey, move, legal, values)
        ranked = [m for m in legal if m in values]
        if ranked:
            move = max(ranked, key=lambda m: (values[m], _FALLBACK_ORDER.index(m)))
        elif move not in legal:
            move = next(m for m in reversed(_FALLBACK_ORDER) if m in legal)
        return guard_ringout(session, self.key, okey, move, legal, values)


class UnknownOrgOpponent(LeagueOpponent):
    """The shadow's authored attacks; Judgements are a separate encounter event."""
    async def choose(self, session):
        return "attack" if session.stamina_manager.can_afford(self.key, "attack") else "stamina"
