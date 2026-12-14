"""Standalone Pokémon-style Bit Beast battle cog package."""

from __future__ import annotations

from discord.ext import commands

from .cog import BitBeastBattleCog


async def setup(bot: commands.Bot) -> None:
    """Register the BitBeastBattleCog with the Discord bot."""
    await bot.add_cog(BitBeastBattleCog(bot))
