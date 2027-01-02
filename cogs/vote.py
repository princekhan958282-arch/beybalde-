"""Automatic Top.gg vote rewards using the authenticated v1 vote history.

The bot polls the project's vote feed every minute, including votes cast
directly on Top.gg. A durable paginated checkpoint catches up after restarts;
the profile's last vote instant makes overlapping pages safe. No public
webhook server, new host port, or second /vote command is needed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import database as DB
from utils.database import get_user, load_projected_profiles, mutate_user
from utils.secrets import get as get_secret
from utils.vote_rewards import (
    COIN_REWARD, WINTER_BOX_REWARD, SURGE_REWARD_SECONDS, CLAIM_WINDOW_SECONDS,
    K_LAST_CLAIM, K_LAST_VOTE_CREATED, K_REMINDER_AT, K_REMINDER_SENT,
    K_REWARDS_COUNT, K_WINTER_TOTAL, K_PENDING_RECEIPTS, parse_vote_time,
)
from utils.xp_boost import K_SURGE_UNTIL

log = logging.getLogger("beyblade_bot.vote")
BOT_ID = 1423193032810823820
VOTE_URL = f"https://top.gg/bot/{BOT_ID}/vote"
TOPGG_V1_VOTES_URL = "https://top.gg/api/v1/projects/@me/votes"
VOTE_COMMAND_DESCRIPTION = "Vote: 20k coins, 3h Surge, 2 Azeroth Battle Passes + 2 Winter Boxes (Winter Event)"
WINTER_BOX_REWARD_COPY = "🎁 **+2 Winter Boxes during the Winter Event**"
EMPIRE_PASS_REWARD_COPY = "🎟️ **+2 Azeroth Boss Battle Passes**"
VOTE_POLL_SECONDS = 60
REMINDER_POLL_SECONDS = 5 * 60
SCAN_OVERLAP_SECONDS = 300
MAX_SCAN_PAGES = 10
MAX_HISTORY_SECONDS = 364 * 24 * 60 * 60
SCAN_KEY = "topgg_vote_scan_v1"
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=10)


class VoteServiceError(RuntimeError):
    """Top.gg could not be queried safely."""


class CursorExpired(VoteServiceError):
    """Restart the scan from its durable date if a cursor is rejected."""


def _now() -> int:
    return int(time.time())


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_topgg_time(value: str) -> int:
    try:
        return int(parse_vote_time(value).timestamp())
    except (TypeError, ValueError, OverflowError) as exc:
        raise VoteServiceError("Top.gg returned an invalid vote timestamp.") from exc


def _claim(profile: dict[str, Any], now: int, vote_created_at: str,
           vote_expires_at: int) -> dict[str, Any]:
    """Atomically grant once for a verified vote, including a durable DM receipt."""
    created = parse_vote_time(vote_created_at)
    last_vote = str(profile.get(K_LAST_VOTE_CREATED, "") or "")
    last_claim = int(profile.get(K_LAST_CLAIM, 0) or 0)
    # A replay may be older than the last paid vote, not merely equal to it.
    # For legacy v0 claims without an exact identifier, never repay a vote
    # which was already cast when the historical claim occurred.
    already_paid = (created <= parse_vote_time(last_vote) if last_vote else
                    bool(last_claim and int(created.timestamp()) <= last_claim))
    if already_paid:
        return {"granted": False, "next_claim": int(profile.get(K_REMINDER_AT, vote_expires_at)),
                "coins": int(profile.get("coins", 0) or 0),
                "surge_until": int(profile.get(K_SURGE_UNTIL, 0) or 0)}

    coins = int(profile.get("coins", 0) or 0) + COIN_REWARD
    surge_until = max(now, int(profile.get(K_SURGE_UNTIL, 0) or 0)) + SURGE_REWARD_SECONDS
    # Grant the event boxes in the same transaction. If this fails, the
    # entire payout rolls back and the scanner retries the same page.
    from cogs.events import christmas_core as xmas
    state = xmas.load_event_state()
    winter_boxes = (xmas.grant_presents(profile, WINTER_BOX_REWARD, now=now)
                    if xmas.is_shop_open(now, override=state.get("override_phase")) else 0)

    from utils.fallen_empire import grant_vote
    empire_passes = grant_vote(profile)
    profile["coins"] = coins
    profile[K_SURGE_UNTIL] = surge_until
    profile[K_LAST_CLAIM] = now
    profile[K_LAST_VOTE_CREATED] = vote_created_at
    profile[K_REMINDER_AT] = vote_expires_at
    profile[K_REMINDER_SENT] = vote_expires_at <= now
    profile[K_REWARDS_COUNT] = int(profile.get(K_REWARDS_COUNT, 0)) + 1
    profile[K_WINTER_TOTAL] = int(profile.get(K_WINTER_TOTAL, 0)) + winter_boxes
    receipt = {"granted": True, "vote_created_at": vote_created_at,
               "next_claim": vote_expires_at, "coins": coins,
               "surge_until": surge_until, "winter_boxes": winter_boxes,
               "azeroth_passes": empire_passes}
    profile.setdefault(K_PENDING_RECEIPTS, []).append(receipt)
    return receipt


def _remove_receipt(profile, vote_created_at):
    pending = profile.get(K_PENDING_RECEIPTS) or []
    profile[K_PENDING_RECEIPTS] = [r for r in pending if r["vote_created_at"] != vote_created_at]


def _mark_reminder_sent(profile: dict[str, Any], expected_at: int) -> bool:
    reminder_at = int(profile.get(K_REMINDER_AT, 0) or 0)
    if reminder_at != expected_at or bool(profile.get(K_REMINDER_SENT, False)):
        return False
    profile[K_REMINDER_SENT] = True
    return True


def _load_scan(now: int) -> dict:
    raw = DB.USER_STORE.community_config_get(SCAN_KEY)
    state = json.loads(raw) if raw else {"start": now - CLAIM_WINDOW_SECONDS}
    if not isinstance(state, dict) or not isinstance(state.get("start"), int):
        raise VoteServiceError("Invalid saved Top.gg scan checkpoint.")
    # Top.gg only accepts startDate within the past year.
    if state["start"] < now - MAX_HISTORY_SECONDS:
        state = {"start": now - MAX_HISTORY_SECONDS}
    return state


def _save_scan(state: dict) -> None:
    DB.USER_STORE.community_config_put(SCAN_KEY, json.dumps(state))


def _record(raw: Any, now: int) -> tuple[int, str, int]:
    if not isinstance(raw, dict):
        raise VoteServiceError("Invalid Top.gg vote record.")
    # user_id is Top.gg's internal ID. Only platform_id is a Discord ID.
    uid = raw.get("platform_id")
    if not isinstance(uid, str) or not uid.isascii() or not uid.isdecimal():
        raise VoteServiceError("Top.gg vote missing a Discord platform ID.")
    uid = int(uid)
    if not 0 < uid < 2**64:
        raise VoteServiceError("Invalid Discord platform ID.")
    created = str(raw.get("created_at") or "")
    created_at = _parse_topgg_time(created)
    expires = _parse_topgg_time(raw.get("expires_at"))
    if expires <= created_at or created_at > now + 300:
        raise VoteServiceError("Invalid Top.gg vote time range.")
    return uid, created, expires


class VoteCog(commands.Cog, name="Vote"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        self._retry_at = 0
        self._dm_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self._session = aiohttp.ClientSession(timeout=HTTP_TIMEOUT)
        self.vote_worker.start()
        self.reminder_worker.start()

    async def cog_unload(self) -> None:
        self.vote_worker.cancel()
        self.reminder_worker.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    async def _vote_page(self, params: dict) -> dict:
        token = str(get_secret("TOPGG_API_TOKEN") or get_secret("TOPGG_TOKEN") or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            raise VoteServiceError("TOPGG_API_TOKEN is not configured.")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=HTTP_TIMEOUT)
        try:
            async with self._session.get(TOPGG_V1_VOTES_URL, params=params,
                                         headers={"Authorization": f"Bearer {token}"}) as response:
                if response.status == 429:
                    try:
                        delay = float(response.headers.get("Retry-After", VOTE_POLL_SECONDS))
                    except (TypeError, ValueError):
                        delay = VOTE_POLL_SECONDS
                    self._retry_at = _now() + max(VOTE_POLL_SECONDS, delay)
                    raise VoteServiceError("Top.gg is rate-limiting vote scans.")
                if response.status in (400, 422) and "cursor" in params:
                    raise CursorExpired("Top.gg rejected the stored scan cursor.")
                if response.status != 200:
                    raise VoteServiceError(f"Top.gg vote history returned HTTP {response.status}.")
                data = await response.json(content_type=None)
                if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                    raise VoteServiceError("Invalid Top.gg vote history response.")
                if data["data"] and not isinstance(data.get("cursor"), str):
                    raise VoteServiceError("Top.gg vote history omitted its pagination cursor.")
                return data
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
            raise VoteServiceError("Top.gg vote history could not be read.") from exc

    async def _scan_votes(self) -> None:
        now = _now()
        if now < self._retry_at:
            return
        state = await asyncio.to_thread(_load_scan, now)
        if "started" not in state:
            state["started"] = now
            await asyncio.to_thread(_save_scan, state)
        for _ in range(MAX_SCAN_PAGES):
            cursor = state.get("cursor")
            params = {"cursor": cursor} if cursor else {"startDate": _iso(state["start"])}
            try:
                page = await self._vote_page(params)
            except CursorExpired:
                state.pop("cursor", None)
                await asyncio.to_thread(_save_scan, state)
                return
            if not page["data"]:
                # Advance only after all pages and database credits succeeded.
                # Overlap captures freshly indexed votes near the scan edge.
                await asyncio.to_thread(_save_scan, {
                    "start": max(state["start"], state["started"] - SCAN_OVERLAP_SECONDS)})
                return
            next_cursor = page["cursor"]
            if not next_cursor or next_cursor == cursor:
                raise VoteServiceError("Top.gg returned a repeated vote cursor.")
            for raw in page["data"]:
                try:
                    uid, created, expires = _record(raw, now)
                except VoteServiceError as exc:
                    log.warning("Skipping invalid Top.gg record: %s", exc)
                    continue
                if _parse_topgg_time(created) < state["start"]:
                    continue
                receipt = await mutate_user(uid, lambda p: _claim(p, _now(), created, expires),
                                            touch=False)
                if receipt["granted"]:
                    await self._deliver_receipt(uid, receipt["vote_created_at"])
            state["cursor"] = next_cursor
            await asyncio.to_thread(_save_scan, state)

    @tasks.loop(seconds=VOTE_POLL_SECONDS)
    async def vote_worker(self) -> None:
        try:
            await self._scan_votes()
        except VoteServiceError as exc:
            log.warning("Automatic vote scan deferred: %s", exc)
        except Exception:
            log.exception("Automatic vote scan failed; checkpoint retained")

    @vote_worker.before_loop
    async def before_vote_worker(self) -> None:
        await self.bot.wait_until_ready()

    @staticmethod
    def _vote_view() -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(label="Vote on Top.gg", emoji="🗳️",
                                      style=discord.ButtonStyle.link, url=VOTE_URL))
        return view

    @app_commands.command(name="vote", description=VOTE_COMMAND_DESCRIPTION)
    async def vote(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(title="🗳️ Vote for Beycord", description=(
            "Vote on Top.gg and your rewards will be credited automatically. "
            "You'll receive a DM when the vote has been verified (normally within a minute).\n\n"
            f"🪙 **{COIN_REWARD:,} Beycoins**\n⚡ **3 hours EXP Surge**\n"
            f"{WINTER_BOX_REWARD_COPY}\n{EMPIRE_PASS_REWARD_COPY}\n\nNo need to run **/vote** again."
        ), color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, view=self._vote_view())

    async def _deliver_receipt(self, uid: int, vote_created_at: str) -> None:
        # Both the minute scanner and periodic pending-receipt retry can see a
        # receipt. Serialize sends and re-read the durable entry before sending.
        async with self._dm_lock:
            profile = await get_user(uid)
            receipt = next((r for r in profile.get(K_PENDING_RECEIPTS, [])
                            if r["vote_created_at"] == vote_created_at), None)
            if receipt is None:
                return
            boxes = int(receipt.get("winter_boxes", 0))
            winter_line = f"🎁 **+{boxes} Winter Boxes**\n" if boxes else ""
            empire = int(receipt.get("azeroth_passes", 0))
            empire_line = f"🎟️ **+{empire} Azeroth Boss Battle Passes**\n" if empire else ""
            embed = discord.Embed(title="✅ Vote verified — rewards delivered", description=(
                f"Thank you for voting! Your rewards have been added automatically.\n\n"
                f"🪙 **+{COIN_REWARD:,} Beycoins**\n⚡ **+3 hours EXP Surge**\n"
                f"{winter_line}{empire_line}\nNext vote: <t:{receipt['next_claim']}:R>"
            ), color=discord.Color.green())
            embed.add_field(name="Beycoin balance at payout", value=f"🪙 **{receipt['coins']:,}**")
            embed.add_field(name="EXP Surge active until", value=f"<t:{receipt['surge_until']}:R>")
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                await user.send(embed=embed, view=self._vote_view())
            except (discord.Forbidden, discord.NotFound):
                # Closed DMs never withhold or duplicate an already-paid reward.
                log.debug("Vote reward DM unavailable for %s", uid)
            except Exception:
                log.exception("Vote reward DM will retry for %s", uid)
                return
            await mutate_user(uid, lambda p: _remove_receipt(p, vote_created_at), touch=False)

    @tasks.loop(seconds=REMINDER_POLL_SECONDS)
    async def reminder_worker(self) -> None:
        try:
            profiles = await asyncio.to_thread(load_projected_profiles, K_PENDING_RECEIPTS, K_REMINDER_AT, K_REMINDER_SENT,
                                               required_fields=(K_PENDING_RECEIPTS, K_REMINDER_AT))
        except Exception:
            log.exception("Could not load profiles for vote reminders")
            return

        for raw_uid, profile in profiles.items():
            try:
                uid = int(raw_uid)
                for receipt in profile.get(K_PENDING_RECEIPTS, []):
                    await self._deliver_receipt(uid, receipt["vote_created_at"])
                reminder_at = int(profile.get(K_REMINDER_AT, 0) or 0)
                if not (0 < reminder_at <= _now()) or profile.get(K_REMINDER_SENT):
                    continue
                marked = await mutate_user(uid, lambda p: _mark_reminder_sent(p, reminder_at),
                                            touch=False)
                if not marked:
                    continue
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                embed = discord.Embed(title="🗳️ You can vote for Beycord again", description=(
                    f"Your vote reward is ready again:\n🪙 **{COIN_REWARD:,} Beycoins**\n"
                    f"⚡ **3 hours EXP Surge**\n{WINTER_BOX_REWARD_COPY}\n{EMPIRE_PASS_REWARD_COPY}\n\n"
                    "Vote on Top.gg and your rewards will arrive automatically."
                ), color=discord.Color.blurple())
                await user.send(embed=embed, view=self._vote_view())
            except (discord.Forbidden, discord.NotFound):
                log.debug("Vote reminder DM unavailable for %s", raw_uid)
            except Exception:
                log.exception("Vote reminder or receipt retry failed for %s", raw_uid)

    @reminder_worker.before_loop
    async def before_reminder_worker(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoteCog(bot))
