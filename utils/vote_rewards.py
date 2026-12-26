"""Durable Top.gg reward bookkeeping shared by the vote cog and profile saves."""
from copy import deepcopy
from datetime import datetime, timezone

from utils.xp_boost import K_SURGE_UNTIL

COIN_REWARD = 20_000
WINTER_BOX_REWARD = 2
SURGE_REWARD_SECONDS = 3 * 60 * 60
CLAIM_WINDOW_SECONDS = 12 * 60 * 60
K_LAST_CLAIM = "topgg_last_claim"
K_LAST_VOTE_CREATED = "topgg_last_vote_created_at"
K_REMINDER_AT = "topgg_vote_reminder_at"
K_REMINDER_SENT = "topgg_vote_reminder_sent"
K_REWARDS_COUNT = "topgg_rewards_count"
K_WINTER_TOTAL = "topgg_winter_boxes_total"
K_PENDING_RECEIPTS = "topgg_pending_reward_dms"
VOTE_FIELDS = (K_LAST_CLAIM, K_LAST_VOTE_CREATED, K_REMINDER_AT, K_REMINDER_SENT,
               K_REWARDS_COUNT, K_WINTER_TOTAL, K_PENDING_RECEIPTS)


def parse_vote_time(value):
    """Compare instants rather than formatting (fractional seconds included)."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("Empty vote timestamp")
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def preserve_vote_rewards(incoming, current):
    """Keep asynchronously credited votes when a legacy whole-profile save races.

    Most mutations use the row lock; older get_user/update_user callers still
    save a detached snapshot. Rebase ONLY missed vote rewards onto that snapshot
    so a background payout cannot disappear or be paid twice.
    """
    if not current or K_LAST_VOTE_CREATED not in current:
        return
    missed = max(0, int(current.get(K_REWARDS_COUNT, 0)) - int(incoming.get(K_REWARDS_COUNT, 0)))
    boxes = max(0, int(current.get(K_WINTER_TOTAL, 0)) - int(incoming.get(K_WINTER_TOTAL, 0)))
    if missed:
        incoming["coins"] = int(incoming.get("coins", 0) or 0) + missed * COIN_REWARD
        incoming[K_SURGE_UNTIL] = max(
            int(current.get(K_SURGE_UNTIL, 0) or 0),
            int(incoming.get(K_SURGE_UNTIL, 0) or 0) + missed * SURGE_REWARD_SECONDS,
        )
    if boxes:
        from cogs.events.christmas_core import grant_presents
        grant_presents(incoming, boxes)
    # Also protect the DM/reminder acknowledgement state from stale writes.
    for key in VOTE_FIELDS:
        if key in current:
            incoming[key] = deepcopy(current[key])
        else:
            incoming.pop(key, None)
