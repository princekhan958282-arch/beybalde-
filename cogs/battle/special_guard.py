"""Defense-button guard against an opponent's Special in live PvP/Story."""
import math
from .constants import MOVE_DEFENSE, MOVE_SPECIAL


def guarded(session, attacker, defender, move):
    moves = getattr(session, 'moves', {}) or {}
    if move != MOVE_SPECIAL or moves.get(defender) != MOVE_DEFENSE:
        return False
    special = (getattr(session, 'blades', {}).get(attacker, {}).get('special_move') or {})
    status = getattr(session, 'status', None)
    true_turns = status.get_duration('true_damage_turns', attacker) if status is not None else 0
    return not (special.get('true_damage', False) or true_turns > 0)


def special_pierce_pct(special):
    """Return authored Special defense pierce as percentage points (0–100)."""
    raw = special.get("pierce_defense_pct", special.get("ignore_def_pct", 0))
    try:
        pierce = float(raw or 0)
        if 0 < pierce <= 1:
            pierce *= 100
    except (TypeError, ValueError):
        pierce = 0.0
    return max(0.0, min(100.0, pierce))


def reduce_special(session, attacker, defender, move, damage, *, pierce_pct=0):
    if guarded(session, attacker, defender, move):
        # Defense keeps 40% before pierce; pierce removes the same share of
        # that 60% reduction. Round down per hit, including direct Special damage.
        pierce = max(0.0, min(100.0, float(pierce_pct or 0)))
        reduction = 0.60 * (1.0 - pierce / 100.0)
        return math.floor(max(0, damage) * (1.0 - reduction))
    return damage
