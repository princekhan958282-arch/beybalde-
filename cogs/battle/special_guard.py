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


# These four official defensive Specials predate executable Special rules.
# Their existing block metadata belongs to the move, not to a copied passive.
_AUTHORED_BLOCK_IDS = frozenset({"BB046", "BB061", "BB065", "BB074"})


def activate_block(session, key, blade, special, logs):
    """Open a brief brace *after* casting; it protects the next full rounds.

    A Special can resolve before or after the opposing move. Waiting until the
    following round makes the protection useful for the same number of rounds
    regardless of player order. A repeated cast refreshes, never multiplies.
    """
    if (blade.get("id") not in _AUTHORED_BLOCK_IDS or blade.get("custom")
            or blade.get("story_unknown") or blade.get("boss_source")):
        return
    try:
        pct = float(special.get("block_pct", 0) or 0)
        turns = int(special.get("block_turns", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return
    if not (0 < pct <= 1 and turns > 0):
        return
    pct, turns = min(.40, pct), min(2, turns)
    now = int(session.round)
    windows = getattr(session, "_special_blocks", None)
    if windows is None:
        windows = session._special_blocks = {}
    start, end = now + 1, now + turns
    previous = windows.get(key)
    if previous is not None and previous[1] >= now:
        start = min(start, previous[0])
        end = max(end, previous[1])
    windows[key] = (start, end, pct, special.get("name", "Special guard"))
    logs.append(f"🛡️ **{windows[key][3]}** — braced against ordinary damage "
                f"by {pct*100:g}% for the next {turns} round(s)!")


def reduce_block(session, defender, damage, logs):
    """Apply the Special brace once per ordinary hit, not to shielded damage."""
    windows = getattr(session, "_special_blocks", {})
    active = windows.get(defender)
    if not active:
        return damage
    start, end, pct, name = active
    now = int(session.round)
    if now > end:
        windows.pop(defender, None)
        return damage
    if now < start or damage <= 0:
        return damage
    cut = math.floor(damage * pct)
    if cut:
        logs.append(f"🛡️ **{name}** — absorbed {cut} incoming damage!")
    return damage - cut

# Authored Special evasion is a move effect, not a transferable passive.
_AUTHORED_EVASION_IDS = frozenset({"BB067", "BB073"})


def activate_evasion(session, key, blade, special, logs):
    """Increase the existing contact evasion roll for following full rounds."""
    if (blade.get("id") not in _AUTHORED_EVASION_IDS or blade.get("custom")
            or blade.get("story_unknown") or blade.get("boss_source")):
        return
    try:
        pct = float(special.get("evasion_buff_pct", 0) or 0)
        turns = int(special.get("evasion_buff_turns", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return
    if not (0 < pct <= .30 and 0 < turns <= 2):
        return
    now = int(session.round)
    windows = getattr(session, "_special_evasion", None)
    if windows is None:
        windows = session._special_evasion = {}
    previous = windows.get(key)
    start, end = now + 1, now + turns
    if previous is not None and previous[1] >= now:
        start = min(start, previous[0])
        end = max(end, previous[1])
    name = special.get("name", "Special evasion")
    windows[key] = (start, end, pct, name)
    logs.append(f"💨 **{name}** — +{pct*100:g} percentage points evasion "
                f"for the next {turns} round(s)!")


def evasion_bonus(session, key):
    """Return the single non-stacking move buff; expire on the next contact."""
    windows = getattr(session, "_special_evasion", {})
    active = windows.get(key)
    if not active:
        return 0.0, None
    start, end, pct, name = active
    now = int(session.round)
    if now > end:
        windows.pop(key, None)
    elif now >= start:
        return pct, name
    return 0.0, None
