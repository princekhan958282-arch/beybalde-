"""Public latency diagnostics for BEYCBOT."""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import time

import discord
from discord.ext import commands
from utils.buildinfo import VERSION

log = logging.getLogger("beyblade_bot.performance")


class PingCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._loop_delays = deque(maxlen=120)
        self._lag_task = None

    async def cog_load(self):
        self._lag_task = asyncio.create_task(self._monitor_loop())

    async def cog_unload(self):
        if self._lag_task:
            self._lag_task.cancel()
            await asyncio.gather(self._lag_task, return_exceptions=True)

    async def _monitor_loop(self):
        """Low-cost 500ms heartbeat; rate-limit useful live lag warnings."""
        loop = asyncio.get_running_loop()
        last_warning = loop.time() - 30
        while True:
            due = loop.time() + 0.5
            await asyncio.sleep(0.5)
            now = loop.time()
            delay = max(0.0, (now - due) * 1000)
            self._loop_delays.append(delay)
            if delay >= 250 and now - last_warning >= 30:
                log.warning("Discord event loop stalled %.0f ms (render/DB load or host CPU pressure)", delay)
                last_warning = now

    @commands.command(name="ping")
    @commands.cooldown(1, 5.0, commands.BucketType.user)
    async def ping(self, ctx: commands.Context) -> None:
        """Measure gateway heartbeat plus a real Discord message round trip."""
        websocket_ms = max(0.0, self.bot.latency * 1000.0)

        started = time.perf_counter()
        message = await ctx.send("🏓 Measuring latency…")
        api_ms = (time.perf_counter() - started) * 1000.0

        embed = discord.Embed(title="🏓 Pong!", color=discord.Color.green())
        embed.add_field(name="Discord WebSocket", value=f"{websocket_ms:.0f} ms", inline=True)
        embed.add_field(name="Message / API", value=f"{api_ms:.0f} ms", inline=True)
        if self._loop_delays:
            ordered = sorted(self._loop_delays)
            p95 = ordered[max(0, (len(ordered) * 95 + 99) // 100 - 1)]
            embed.add_field(name="Bot processing delay (last minute)",
                            value=f"P95 {p95:.0f} ms · peak {max(ordered):.0f} ms", inline=False)
        embed.add_field(name="BEYCBOT Version", value=VERSION, inline=True)
        embed.set_footer(text="Message/API includes the bot → Discord request round trip.")
        await message.edit(content=None, embed=embed)

    @ping.error
    async def ping_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(f"⏱️ Try ;ping again in {error.retry_after:.1f}s.", delete_after=3)
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PingCog(bot))
