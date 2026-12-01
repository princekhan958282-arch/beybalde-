"""
cogs/updates/service.py — the one entry point everything else uses.

    UPDATE_RELEASED · EVENT_STARTED · BALANCE_CHANGE · MAINTENANCE
    IMPORTANT_NOTICE

Admin panel or game system → **notify()** → the queue → the worker → a DM.

`notify()` writes the update row, resolves the audience, enqueues it, and
returns. It never sends anything itself — the worker owns delivery, so a caller
cannot accidentally block a command for the length of a broadcast, and a send
that is interrupted resumes from the ledger rather than from a lost coroutine.

It is also reachable without importing this package:

    bot.dispatch("beycord_notify", {...})

which is the same shape `beycord_battle_end` already uses, so a cog can fire a
notification without taking a dependency on the notification system.
"""

from __future__ import annotations

import logging
import asyncio
import time
import urllib.parse
from typing import Optional

from . import prefs as P
from . import store as S
from . import targeting as T

log = logging.getLogger("beyblade_bot.updates")

# Update lifecycle. DRAFT is composed but unsent; QUEUED has rows in the
# ledger; DONE means the worker found nothing left to do.
DRAFT = "DRAFT"
QUEUED = "QUEUED"
SENDING = "SENDING"
DONE = "DONE"
CANCELLED = "CANCELLED"

EVENTS = ("UPDATE_RELEASED", "EVENT_STARTED", "BALANCE_CHANGE",
          "MAINTENANCE", "IMPORTANT_NOTICE")


def clean_image_url(url: Optional[str]) -> Optional[str]:
    """Return a valid http(s) URL or None so invalid strings cannot fail DM embeds."""
    raw = str(url or "").strip()
    if not raw or len(raw) > 2048 or any(ch.isspace() for ch in raw):
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return raw
    return None


def create(*, event: str, title: str, body: str,
           priority: str = P.NORMAL,
           audience: Optional[dict] = None,
           image_url: Optional[str] = None,
           version: Optional[str] = None,
           scheduled_at: Optional[float] = None,
           created_by: Optional[int] = None,
           state: str = DRAFT,
           reward: Optional[dict] = None,
           fixed_reports: Optional[list[str]] = None,
           broadcast_mode: Optional[str] = None,
           scope: Optional[str] = None,
           sections: Optional[dict] = None) -> dict:
    """Write an update row. Nothing is queued or sent."""
    aud = dict(audience or {"kind": T.ALL})
    if reward:
        aud["reward"] = reward
    if fixed_reports:
        aud["fixed_reports"] = fixed_reports
    if sections:
        aud["sections"] = dict(sections)
    if broadcast_mode:
        aud["broadcast_mode"] = broadcast_mode
    else:
        aud.setdefault("broadcast_mode", "dms")
    if scope:
        aud["scope"] = scope
    else:
        aud.setdefault("scope", "private" if aud.get("kind") == T.USERS else "public")

    row = {
        "update_id": S.new_id("upd"),
        "version": version,
        "title": (title or "Untitled")[:250],
        "body": body or "",
        "priority": P.normalise(priority),
        "audience": aud,
        "image_url": clean_image_url(image_url),
        "event": str(event or "UPDATE_RELEASED").upper(),
        "created_by": str(created_by) if created_by else None,
        "created_at": time.time(),
        "scheduled_at": scheduled_at,
        "state": state,
    }
    S.put_update(row)
    return row


def queue(bot, update_id: str) -> dict:
    """Resolve the audience and put it on the queue.

    Idempotent by construction: enqueue is INSERT OR IGNORE against the
    ledger's composite key, so calling this twice — a double-clicked Send, a
    retry, a restart mid-send — adds nothing the second time and reports zero
    new rows.
    """
    upd = S.get_update(update_id)
    if not upd:
        raise LookupError(f"no such update: {update_id}")
    if upd.get("state") == CANCELLED:
        raise ValueError("Cannot send a cancelled update — create a new draft.")
    aud = dict(upd.get("audience") or {})
    b_mode = aud.get("broadcast_mode", "dms")

    # 1. Server channel broadcast
    if b_mode in ("guilds", "both"):
        aud["guild_broadcast"] = {"pending": True, "sent": 0, "failed": 0, "total": 0}
        S.put_update({**upd, "audience": aud})
        from . import worker as W
        W.broadcast_guilds(bot, update_id)

    # 2. DMs enqueue — deliver to reachable guild-cached players first so
    # unreachable DB rows cannot stall real players behind rate limits.
    added, targeted_len, dropped, total_before = 0, 0, 0, 0
    if b_mode in ("dms", "both"):
        res = T.resolve(bot, aud)
        ids = res["ids"]
        reach = T.reachable(bot, ids)
        if reach:
            ids = [u for u in ids if u in reach] + [u for u in ids if u not in reach]
        added = S.enqueue(update_id, ids)
        targeted_len = len(ids)
        dropped = res["dropped_no_beys"]
        total_before = res["total_before"]
        counts = S.counts(update_id) if ids else {}
        has_pending = any(counts.get(st, 0) > 0 for st in ("PENDING", "RETRY", "SENDING"))
        S.set_update_state(update_id, QUEUED if has_pending else DONE)
    else:
        # Guilds only: update is considered active
        S.set_update_state(update_id, DONE)

    # 3. Handle linked bug reports
    fixed_reports = aud.get("fixed_reports") or []
    if fixed_reports:
        from . import reports as R
        for rep_id in fixed_reports:
            rep = S.get_report(rep_id)
            if rep and rep.get("status") != R.FIXED:
                S.set_report_status(rep_id, R.FIXED, handled_by=str(upd.get("created_by") or "system"))
                if rep.get("user_id"):
                    try:
                        asyncio.create_task(notify_user(
                            bot, int(rep["user_id"]),
                            event="UPDATE_RELEASED",
                            title=f"Bug Fixed in {upd.get('version') or 'Latest Update'}",
                            body=(f"Your report (`{rep_id}`) has been marked as fixed in "
                                  f"**{upd.get('title')}**!\nThank you for helping improve Beycord!"),
                            priority=P.NORMAL))
                    except Exception:
                        pass

    log.info("[updates] %s queued: %d targeted, %d new rows, %d dropped "
             "(no blades)", update_id, targeted_len, added, dropped)
    return {"queued": added, "targeted": targeted_len,
            "dropped_no_beys": dropped,
            "total_before": total_before,
            "broadcast_mode": b_mode}


async def notify(bot, *, event: str, title: str, body: str,
                 priority: str = P.NORMAL,
                 audience: Optional[dict] = None,
                 image_url: Optional[str] = None,
                 version: Optional[str] = None,
                 scheduled_at: Optional[float] = None,
                 created_by: Optional[int] = None) -> str:
    """Compose, queue and wake the worker. Returns the update id."""
    row = create(event=event, title=title, body=body, priority=priority,
                 audience=audience, image_url=image_url, version=version,
                 scheduled_at=scheduled_at, created_by=created_by,
                 state=DRAFT)
    if not scheduled_at or scheduled_at <= time.time():
        queue(bot, row["update_id"])
        wake(bot)
    return row["update_id"]


async def notify_user(bot, user_id, *, event: str, title: str, body: str,
                      priority: str = P.NORMAL,
                      image_url: Optional[str] = None) -> str:
    """One player. Used by the report system to answer a reporter.

    Deliberately the same path as a broadcast rather than a bare
    `user.send()`: a reply that rides the queue inherits the retries, the rate
    limit and the ledger, so an answer to someone with DMs closed is recorded
    as BLOCKED instead of disappearing.
    """
    return await notify(bot, event=event, title=title, body=body,
                        priority=priority, image_url=image_url,
                        audience={"kind": T.USERS, "ids": [int(user_id)],
                                  "skip_no_beys": False, "scope": "private",
                                  "broadcast_mode": "dms"})


def cancel(update_id: str) -> int:
    """Stop a send. Rows already delivered stay in the ledger."""
    dropped = S.drop_pending(update_id)
    S.set_update_state(update_id, CANCELLED)
    return dropped


def wake(bot) -> None:
    """Nudge the worker, if the cog is loaded. Never raises."""
    try:
        cog = bot.get_cog("Notifications")
        if cog is not None:
            cog.wake()
    except Exception:                                    # noqa: BLE001
        log.debug("[updates] could not wake the worker", exc_info=True)
