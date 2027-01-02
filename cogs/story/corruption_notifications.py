"""Private Corruption receipts; persisted in the owner profile across restarts."""
from __future__ import annotations

import asyncio
import logging

import discord

from utils import corruption_progress as P
from utils.database import get_user, load_projected_profiles, mutate_user

log = logging.getLogger(__name__)
POLL_SECONDS = 60


def rejection_embed(notice):
    return discord.Embed(
        title=f"🌑 {notice['name']} — Corruption Rejected",
        description=f"{notice['dialogue']}\n\n**Unknown was defeated.** Your Bey survives, but it refuses to inherit Corruption.",
        colour=0x452758)


class CorruptionNotifications:
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()

    async def _send(self, uid, embed, recipient=None):
        try:
            user = recipient or self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            await user.send(embed=embed)
        except (discord.Forbidden, discord.NotFound):
            # A private notification never changes the player's actual reward.
            return "unavailable"
        except Exception:
            log.exception("Corruption DM will retry for %s", uid)
            return None
        return "sent"

    async def deliver_fusion(self, uid, iid):
        async with self._lock:
            profile = await get_user(uid)
            state = P.owned_record(profile, iid)
            if not P.ready(state) or state.get(P.FUSION_NOTICE_STATUS):
                return
            entry = P.instance(profile, iid)
            deadline = P.fusion_ready_at(state)
            embed = discord.Embed(
                title="🌑 Corruption fusion complete",
                description=f"**{entry['name']}** has fully fused with Corruption. "
                            f"Your **{P.form(state).code}** form is ready.\n"
                            "Equip this Bey and use `;info` or `;corruption` to view its private progression.",
                colour=0x79001D)
            status = await self._send(uid, embed)
            if status:
                await mutate_user(uid, lambda p: P.finish_fusion_notice(
                    p, iid, state["bey_id"], deadline, status), touch=False)

    async def deliver_rejection(self, uid, token, recipient=None):
        async with self._lock:
            profile = await get_user(uid)
            notice = (profile.get(P.REJECTION_NOTICES) or {}).get(token)
            if not notice:
                return
            status = await self._send(uid, rejection_embed(notice), recipient)
            if status:
                await mutate_user(uid, lambda p: P.finish_rejection_notice(p, token), touch=False)

    async def poll(self):
        try:
            profiles = await asyncio.to_thread(load_projected_profiles, P.KEY, P.REJECTION_NOTICES, "bey_instances",
                                               required_fields=(P.KEY, P.REJECTION_NOTICES))
        except Exception:
            log.exception("Could not scan Corruption notices")
            return
        for raw_uid, profile in profiles.items():
            try:
                uid = int(raw_uid)
                for token in (profile.get(P.REJECTION_NOTICES) or {}):
                    await self.deliver_rejection(uid, token)
                for iid in P.pending_fusion_notices(profile):
                    await self.deliver_fusion(uid, iid)
            except Exception:
                log.exception("Could not process Corruption notices for %s", raw_uid)
