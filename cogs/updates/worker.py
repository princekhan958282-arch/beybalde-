"""
cogs/updates/worker.py — claim a batch, send it, record what happened.

The delivery half of the notification system, and the only thing in it that
touches Discord.

Why a worker and not a loop over the registry
---------------------------------------------
A broadcast to a few thousand players cannot be a `for` loop inside a command:
it would hold the interaction open for the length of the send, lose everything
on a restart, and hit the DM rate limit at full speed. Instead the queue lives
in a table and this walks it a batch at a time, so a send survives a reboot,
can be cancelled halfway, and paces itself.

The five states, and which of them come back
--------------------------------------------
    SENT      delivered
    BLOCKED   terminal — DMs closed, account gone, or opted out
    RETRY     transient — rate limited, a 5xx, a dropped connection
    FAILED    retried MAX_ATTEMPTS times and never got through
    PENDING   waiting; SENDING while a batch holds it

BLOCKED never retries. That is the requirement stated plainly: a player with
DMs closed is not a temporary failure, and hammering them every tick would burn
the rate limit that everyone else's delivery needs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

import discord

from . import prefs as P
from . import service as SV
from . import store as S

log = logging.getLogger("beyblade_bot.updates.worker")

# ── Pacing ───────────────────────────────────────────────────────────────────
# Deliberately slow. Discord does not publish a DM rate limit, and opening a
# channel with someone the bot has never DMed is the expensive half, so the
# safe assumption is roughly two a second and the default sits well under it.
# Every value is overridable from config.json — see `tune()`.
BATCH_SIZE = 25
DELAY_BETWEEN = 0.6          # seconds between individual DMs
TICK_SECONDS = 5.0           # how often the loop looks for work
MAX_ATTEMPTS = 3             # RETRY this many times, then FAILED
BACKOFF_CAP = 300.0          # never sleep longer than this on a 429

PENDING, SENDING = "PENDING", "SENDING"
SENT, FAILED, BLOCKED, RETRY = "SENT", "FAILED", "BLOCKED", "RETRY"


def tune() -> dict:
    """Pacing from config.json's `notifications` block, with defaults.

    Read on every batch rather than cached at import, so an admin can slow a
    send down while it is running instead of restarting the bot to do it.
    """
    out = {"batch": BATCH_SIZE, "delay": DELAY_BETWEEN,
           "tick": TICK_SECONDS, "attempts": MAX_ATTEMPTS}
    try:
        from utils.database import load_config
        cfg = (load_config() or {}).get("notifications") or {}
        for key, name in (("batch", "batch_size"), ("delay", "delay_seconds"),
                          ("tick", "tick_seconds"), ("attempts",
                                                     "max_attempts")):
            if name in cfg:
                out[key] = type(out[key])(cfg[name])
    except Exception:                                    # noqa: BLE001
        pass
    out["batch"] = max(1, min(100, int(out["batch"])))
    out["delay"] = max(0.0, min(10.0, float(out["delay"])))
    out["attempts"] = max(1, min(10, int(out["attempts"])))
    return out


SECTION_META = {
    "FEATURES": ("✨", "Features"),
    "BALANCE":  ("⚖️", "Balance"),
    "FIXES":    ("🐛", "Fixes"),
}

_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,3}\s*|\*{2})?(?:[✨⚖️🐛📜🎉🔥]+\s*)?"
    r"(features?|new\s+features?|balance(?:\s+changes?)?|fixes?|bug\s+fixes?)"
    r"(?:\*{2})?\s*:?\s*$",
    re.IGNORECASE,
)


def _heading_key(raw: str) -> str:
    low = raw.strip().lower()
    if "feature" in low:
        return "FEATURES"
    if "balance" in low:
        return "BALANCE"
    return "FIXES"


def parse_sections(upd: dict) -> dict[str, str]:
    """Extract SUMMARY / FEATURES / BALANCE / FIXES text from audience or body headings."""
    aud = (upd or {}).get("audience") or {}
    explicit = aud.get("sections") or {}
    out: dict[str, str] = {"SUMMARY": "", "FEATURES": "", "BALANCE": "", "FIXES": ""}
    if isinstance(explicit, dict) and any(str(explicit.get(k) or "").strip() for k in ("FEATURES", "BALANCE", "FIXES")):
        for k in ("SUMMARY", "FEATURES", "BALANCE", "FIXES"):
            val = str(explicit.get(k) or "").strip()
            if val:
                out[k] = val
        return out

    body = str((upd or {}).get("body") or "")
    current = "SUMMARY"
    buckets: dict[str, list[str]] = {"SUMMARY": [], "FEATURES": [], "BALANCE": [], "FIXES": []}
    for line in body.splitlines():
        m = _SECTION_HEADING_RE.match(line)
        if m:
            current = _heading_key(m.group(1))
            continue
        buckets[current].append(line)
    for k, lines in buckets.items():
        text = "\n".join(lines).strip()
        if text:
            out[k] = text
    return out


def compose_body_from_sections(summary: str, sections: dict[str, str]) -> str:
    """Render structured sections back into a readable patch-notes markdown body."""
    parts: list[str] = []
    clean_sum = (summary or "").strip()
    if clean_sum:
        parts.append(clean_sum)
    for key in ("FEATURES", "BALANCE", "FIXES"):
        val = str((sections or {}).get(key) or "").strip()
        if val:
            emoji, label = SECTION_META[key]
            parts.append(f"## {emoji} {label}\n{val}")
    return "\n\n".join(parts).strip()


def build_embed(upd: dict, *, filter_cat: str = "ALL") -> discord.Embed:
    """The update embed a player or server channel receives."""
    emoji, label, colour = P.PRIORITY_LABEL.get(
        P.normalise(upd.get("priority")), P.PRIORITY_LABEL[P.NORMAL])
    title = f"{emoji} {upd.get('title') or 'Beycord'}"

    cat = str(filter_cat or "ALL").upper()
    if cat in SECTION_META:
        secs = parse_sections(upd)
        cat_emoji, cat_label = SECTION_META[cat]
        sec_text = secs.get(cat, "").strip()
        has_any_section = any(secs.get(k) for k in SECTION_META)
        if sec_text:
            desc = f"{cat_emoji} **{cat_label}**\n\n{sec_text}"
        elif cat == "BALANCE" and str(upd.get("event") or "").upper() == "BALANCE_CHANGE" and not has_any_section:
            desc = str(upd.get("body") or "")
        else:
            desc = f"*No {cat_label.lower()} entries in this update — switch to 📜 **All** to view the full notes.*"
    else:
        desc = str(upd.get("body") or "")

    e = discord.Embed(title=title[:250],
                      description=desc[:4000],
                      colour=colour)
    clean_img = SV.clean_image_url(upd.get("image_url"))
    if clean_img:
        e.set_image(url=clean_img)
    reward = (upd.get("audience") or {}).get("reward")
    if reward:
        r_parts = []
        if reward.get("coins"):
            r_parts.append(f"🪙 **+{int(reward['coins']):,} Coins**")
        if reward.get("exp"):
            r_parts.append(f"⚡ **+{int(reward['exp']):,} EXP**")
        if r_parts:
            e.add_field(name="🎁 Update Reward",
                        value=" · ".join(r_parts) + "\n*Tap [Claim Reward] below!*",
                        inline=False)
    foot = ["Beycord"]
    if upd.get("version"):
        foot.append(str(upd["version"]))
    if not P.overrides_optout(upd.get("priority")):
        foot.append(";notifications to change what you receive")
    e.set_footer(text=" · ".join(foot)[:2048])
    return e


class UpdateDMButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r"beyupdate:(?P<uid>\d+):(?P<update>[A-Za-z0-9_]+):(?P<act>off|interested)"):
    """Persistent actions attached to every update DM."""

    def __init__(self, user_id: int, update_id: str, action: str, *,
                 row: Optional[int] = None) -> None:
        self.user_id = int(user_id)
        self.update_id = str(update_id)
        self.action = action
        if action == "off":
            label, emoji, style = "Turn Off Notifications", "🔕", discord.ButtonStyle.secondary
        else:
            label, emoji, style = "Interested", "⭐", discord.ButtonStyle.success
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, style=style, row=row,
            custom_id=f"beyupdate:{self.user_id}:{self.update_id}:{action}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match["uid"]), match["update"], match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "These update buttons belong to the player who received this DM.",
                ephemeral=True)

        from utils.database import mutate_user

        if self.action == "off":
            def turn_off(profile):
                P.set_switch(profile, P.K_UPDATES, False)
                P.set_switch(profile, P.K_EVENTS, False)
            await mutate_user(self.user_id, turn_off)
            return await interaction.response.send_message(
                "🔕 Notifications are now off. You can turn them back on with `;notifications`.",
                ephemeral=True)

        def mark_interested(profile):
            interests = profile.setdefault("update_interests", [])
            if self.update_id in interests:
                return False
            interests.append(self.update_id)
            return True

        added = await mutate_user(self.user_id, mark_interested)
        await interaction.response.send_message(
            "⭐ Interest saved!" if added else "⭐ You're already marked as interested.",
            ephemeral=True)


class UpdateVerifyButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r"beyverify:(?P<update>[A-Za-z0-9_]+)"):
    """Persistent Verify button attached to outgoing update DMs."""

    def __init__(self, update_id: str, *, row: Optional[int] = None) -> None:
        self.update_id = str(update_id)
        super().__init__(discord.ui.Button(
            label="Verify", emoji="✅", style=discord.ButtonStyle.primary, row=row,
            custom_id=f"beyverify:{self.update_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["update"])

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if not upd or upd.get("state") in (SV.DRAFT, SV.CANCELLED):
            return await interaction.response.send_message(
                "This update is no longer active.", ephemeral=True)
        fresh = S.verify_update(self.update_id, str(interaction.user.id))
        if fresh:
            await interaction.response.send_message(
                "✅ **Verified!** Thank you for checking this update.",
                ephemeral=True)
        else:
            await interaction.response.send_message(
                "✅ You have already verified this update.",
                ephemeral=True)


class UpdateClaimButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"beyclaim:(?P<update>[A-Za-z0-9_]+)"):
    """Persistent claim button for update rewards."""

    def __init__(self, update_id: str, *, row: Optional[int] = None) -> None:
        self.update_id = str(update_id)
        super().__init__(discord.ui.Button(
            label="Claim Reward", emoji="🎁", style=discord.ButtonStyle.success, row=row,
            custom_id=f"beyclaim:{self.update_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["update"])

    async def callback(self, interaction: discord.Interaction) -> None:
        upd = S.get_update(self.update_id)
        if not upd or upd.get("state") in (SV.DRAFT, SV.CANCELLED):
            return await interaction.response.send_message(
                "That update is not available to claim.", ephemeral=True)
        sched = upd.get("scheduled_at")
        if sched is not None and float(sched) > time.time():
            return await interaction.response.send_message(
                "That update has not released yet.", ephemeral=True)
        aud = upd.get("audience") or {}
        if aud.get("scope") == "private" and aud.get("kind") == "users":
            allowed_ids = {str(x) for x in (aud.get("ids") or [])}
            if str(interaction.user.id) not in allowed_ids:
                return await interaction.response.send_message(
                    "This reward is not for your account.", ephemeral=True)
        reward = aud.get("reward")
        if not reward:
            return await interaction.response.send_message(
                "No reward is attached to this update.", ephemeral=True)

        claimed = S.claim_reward(self.update_id, str(interaction.user.id))
        if not claimed:
            return await interaction.response.send_message(
                "🎁 You have already claimed this update's reward!", ephemeral=True)

        from utils.database import grant_xp, mutate_user

        coins_gained = int(reward.get("coins", 0) or 0)
        exp_gained = int(reward.get("exp", 0) or 0)

        if coins_gained > 0:
            def grant_coins(profile):
                profile["coins"] = profile.get("coins", 0) + coins_gained
            await mutate_user(interaction.user.id, grant_coins)

        leveled_msg = ""
        if exp_gained > 0:
            new_level, _total_xp, leveled_up = await asyncio.to_thread(
                grant_xp, interaction.user.id, exp_gained, False)
            if leveled_up:
                leveled_msg = f" 🎉 **Level Up! Now Level {new_level}!**"

        gains = []
        if coins_gained > 0:
            gains.append(f"🪙 **{coins_gained:,} Coins**")
        if exp_gained > 0:
            gains.append(f"⚡ **{exp_gained:,} EXP**")

        await interaction.response.send_message(
            f"🎁 **Reward Claimed!** You received {' and '.join(gains) or 'your rewards'}.{leveled_msg}",
            ephemeral=True)


class UpdateRatingButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r"beyrate:(?P<update>[A-Za-z0-9_]+):(?P<val>loved|good|issues)"):
    """Persistent community feedback buttons."""

    LABELS = {
        "loved": ("Loved it", "🔥", discord.ButtonStyle.secondary),
        "good": ("Good", "⚖️", discord.ButtonStyle.secondary),
        "issues": ("Issues", "⚠️", discord.ButtonStyle.secondary),
    }

    def __init__(self, update_id: str, val: str, *, row: Optional[int] = None) -> None:
        self.update_id = str(update_id)
        self.val = str(val).lower()
        label, emoji, style = self.LABELS.get(self.val, ("Feedback", "💬", discord.ButtonStyle.secondary))
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, style=style, row=row,
            custom_id=f"beyrate:{self.update_id}:{self.val}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["update"], match["val"])

    async def callback(self, interaction: discord.Interaction) -> None:
        S.record_feedback(self.update_id, str(interaction.user.id), self.val)
        summary = S.feedback_summary(self.update_id)
        label = self.LABELS.get(self.val, (self.val,))[0]
        await interaction.response.send_message(
            f"Thanks for your feedback! (Recorded: **{label}** · Total feedback: {summary.get('total', 1):,})",
            ephemeral=True)


def update_view(user_id: Optional[int], update_id: str, is_dm: bool = True,
                *, upd: Optional[dict] = None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    row_data = upd if upd is not None else (S.get_update(update_id) or {})
    reward = (row_data.get("audience") or {}).get("reward")
    if is_dm:
        view.add_item(UpdateVerifyButton(update_id, row=0))
        if reward:
            view.add_item(UpdateClaimButton(update_id, row=0))
        if user_id:
            view.add_item(UpdateDMButton(user_id, update_id, "off", row=0))
        view.add_item(UpdateRatingButton(update_id, "loved", row=1))
        view.add_item(UpdateRatingButton(update_id, "good", row=1))
        view.add_item(UpdateRatingButton(update_id, "issues", row=1))
    else:
        if reward:
            view.add_item(UpdateClaimButton(update_id, row=0))
        view.add_item(UpdateRatingButton(update_id, "loved", row=0))
        view.add_item(UpdateRatingButton(update_id, "good", row=0))
        view.add_item(UpdateRatingButton(update_id, "issues", row=0))
    return view


def update_dm_view(user_id: int, update_id: str,
                   *, upd: Optional[dict] = None) -> discord.ui.View:
    return update_view(user_id, update_id, is_dm=True, upd=upd)


_BG_TASKS: set[asyncio.Task] = set()


async def broadcast_guilds_async(bot, update_id: str) -> dict:
    from utils.database import get_announce_channel
    upd = S.get_update(update_id)
    if not upd:
        return {"sent": 0, "failed": 0, "total": 0}
    embed = build_embed(upd)
    view = update_view(None, update_id, is_dm=False, upd=upd)
    sent, failed = 0, 0
    for guild in getattr(bot, "guilds", []):
        cid = get_announce_channel(guild.id)
        if not cid:
            continue
        channel = guild.get_channel(cid) or bot.get_channel(cid)
        if channel:
            try:
                await channel.send(embed=embed, view=view)
                sent += 1
            except Exception as exc:
                failed += 1
                log.warning("[updates] guild broadcast failed in %s (%s): %s",
                            getattr(guild, "id", "?"), cid, exc)
            await asyncio.sleep(0.25)
        else:
            failed += 1
    fresh = S.get_update(update_id)
    if fresh:
        aud = dict(fresh.get("audience") or {})
        aud["guild_broadcast"] = {
            "pending": False,
            "sent": sent,
            "failed": failed,
            "total": sent + failed,
            "finished_at": time.time(),
        }
        S.put_update({**fresh, "audience": aud})
    log.info("[updates] broadcast %s to %d server channels (%d failed)", update_id, sent, failed)
    return {"sent": sent, "failed": failed, "total": sent + failed}


def broadcast_guilds(bot, update_id: str) -> None:
    def _schedule() -> None:
        task = asyncio.create_task(broadcast_guilds_async(bot, update_id))
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)

    try:
        asyncio.get_running_loop()
        _schedule()
    except RuntimeError:
        loop = getattr(bot, "loop", None)
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(_schedule)
        else:
            log.exception("[updates] could not schedule guild broadcast for %s", update_id)
    except Exception:
        log.exception("[updates] could not schedule guild broadcast for %s", update_id)


class DeliveryWorker:
    """Walks the queue. One instance, owned by the cog."""

    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()       # one batch in flight at a time
        self._wake = asyncio.Event()
        self.last_run: Optional[float] = None
        self.sent_total = 0
        self.current: Optional[str] = None

    def wake(self) -> None:
        self._wake.set()

    async def _sleep_rate_limit(self, exc: BaseException, where: str) -> tuple[str, str]:
        wait = min(BACKOFF_CAP, float(getattr(exc, "retry_after", 5.0) or 5.0))
        log.warning("[updates] %s rate limited, sleeping %.1fs", where, wait)
        await asyncio.sleep(wait)
        return RETRY, "rate limited"

    # ── One delivery ─────────────────────────────────────────────────────────
    async def _send_one(self, upd: dict, user_id: str) -> tuple[str, str]:
        """`(state, note)` for one player. Never raises."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return BLOCKED, "invalid user id"

        # Read-only preference check: avoids _users_lock contention and never
        # creates phantom profiles for unknown IDs.
        try:
            from utils import database as DB
            profile = await asyncio.to_thread(DB.USER_STORE.get_one, str(uid))
            ok, why = P.wants(profile or {}, event=upd.get("event"),
                              priority=upd.get("priority"))
            if not ok:
                return BLOCKED, why
        except Exception:                                # noqa: BLE001
            pass                                          # fail open: deliver

        try:
            user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
        except discord.NotFound:
            return BLOCKED, "no such user"
        except discord.RateLimited as exc:
            return await self._sleep_rate_limit(exc, "fetch_user")
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) == 429:
                return await self._sleep_rate_limit(exc, "fetch_user")
            return RETRY, f"fetch failed: {exc}"
        except Exception as exc:                         # noqa: BLE001
            return RETRY, f"fetch error: {type(exc).__name__}: {exc}"

        if getattr(user, "bot", False):
            return BLOCKED, "bot account"

        try:
            await user.send(embed=build_embed(upd),
                            view=update_dm_view(uid, upd["update_id"], upd=upd))
            return SENT, ""
        except discord.Forbidden:
            # DMs closed, or no shared server. Terminal: retrying cannot
            # change either, and trying costs everyone else throughput.
            return BLOCKED, "DMs closed"
        except discord.NotFound:
            return BLOCKED, "no such user"
        except discord.RateLimited as exc:
            return await self._sleep_rate_limit(exc, "user.send")
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) == 429:
                return await self._sleep_rate_limit(exc, "user.send")
            return RETRY, f"http {getattr(exc, 'status', '?')}"
        except Exception as exc:                         # noqa: BLE001
            return RETRY, f"{type(exc).__name__}: {exc}"

    # ── One batch ────────────────────────────────────────────────────────────
    async def run_batch(self, update_id: str) -> dict:
        cfg = tune()
        upd = S.get_update(update_id)
        if not upd:
            return {"claimed": 0}
        if upd.get("state") == SV.CANCELLED:
            return {"claimed": 0, "cancelled": True}

        claimed = S.claim(update_id, cfg["batch"])
        if not claimed:
            return {"claimed": 0}

        tally = {SENT: 0, BLOCKED: 0, RETRY: 0, FAILED: 0}
        for user_id in claimed:
            try:
                state, note = await self._send_one(upd, user_id)
            except Exception as exc:                     # noqa: BLE001
                log.exception("[updates] unexpected failure sending %s to %s",
                              update_id, user_id)
                state, note = RETRY, f"{type(exc).__name__}: {exc}"
            if state == RETRY:
                # Exhausted retries stop being retries. Without this a player
                # the bot can never reach would be tried forever.
                if S.attempts(update_id, user_id) + 1 >= cfg["attempts"]:
                    state = FAILED
            S.mark(update_id, user_id, state, note or None)
            tally[state] = tally.get(state, 0) + 1
            if state == SENT:
                self.sent_total += 1
            if cfg["delay"]:
                await asyncio.sleep(cfg["delay"])
        return {"claimed": len(claimed), **tally}

    # ── The loop ─────────────────────────────────────────────────────────────
    async def tick(self) -> dict:
        """One pass over everything with work left. Never raises."""
        if self._lock.locked():
            return {"busy": True}
        async with self._lock:
            self.last_run = time.time()
            done = {}
            try:
                for update_id in S.pending_updates():
                    upd = S.get_update(update_id)
                    if not upd or upd.get("state") == SV.CANCELLED:
                        S.drop_pending(update_id)
                        continue
                    sched = upd.get("scheduled_at")
                    if sched and float(sched) > time.time():
                        continue          # not yet — the whole scheduler
                    self.current = update_id
                    res = await self.run_batch(update_id)
                    done[update_id] = res
                    left = S.counts(update_id)
                    if not (left.get(PENDING) or left.get(RETRY)
                            or left.get(SENDING)):
                        S.set_update_state(update_id, SV.DONE)
            except Exception:                            # noqa: BLE001
                log.exception("[updates] worker tick failed")
                try:
                    from utils import errorlog
                    errorlog.record("updates.worker", RuntimeError("tick"))
                except Exception:                        # noqa: BLE001
                    pass
            finally:
                self.current = None
            return done

    def recover(self) -> int:
        """Un-claim anything a previous process died holding."""
        try:
            n = S.reset_stuck()
            if n:
                log.info("[updates] recovered %d stranded deliveries", n)
            return n
        except Exception:                                # noqa: BLE001
            log.exception("[updates] recovery failed")
            return 0
