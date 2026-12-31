"""Bound expensive card rendering independently of database/network workers.

A burst of cold remote artwork or Pillow encoding must not occupy the default
asyncio executor that every profile/transaction depends on. Battle cards have
their own small pool so ordinary info/profile requests cannot delay rounds.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

_card_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="bey-card")
_battle_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bey-battle-card")


async def render_card(fn, /, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        _card_pool, partial(fn, *args, **kwargs))


async def render_battle_card(fn, /, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        _battle_pool, partial(fn, *args, **kwargs))
