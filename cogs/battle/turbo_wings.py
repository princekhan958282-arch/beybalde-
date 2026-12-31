"""Cho-Z launch wings: a physical 50% HP floor until a secret duel unlocks it.

Only the three official Turbo Beys may opt in. The floor belongs to a battle,
not a profile or an individual hit; resolve one challenge after each exchange.
"""
from __future__ import annotations

import asyncio
import math
import random
import discord

TURBO_IDS = frozenset(('BB011', 'BB093', 'BB097'))
CHOICE_SECONDS = 30


def initialize(session):
    session._turbo_wings = {
        key: True for key, blade in session.blades.items()
        if not blade.get('custom') and blade.get('id') in TURBO_IDS
        and any(a.get('turbo_wings') for a in blade.get('abilities', ())
                if isinstance(a, dict))
    }
    session._turbo_pending = set()
    for key in session._turbo_wings:
        session._setup_log.append(
            f"⚡ **{session.blades[key]['name']} — TURBO WINGS AWAKENED!**")


def active(session, key):
    return bool(getattr(session, '_turbo_wings', {}).get(key, False))


def floor(session, key):
    if not active(session, key):
        return 0
    return math.ceil(session.max_hp_per_player[key] * .5)


def tags(session, key):
    return ['⚡ TURBO WINGS AWAKENED · HP ≥50%'] if active(session, key) else []


def limit_damage(session, key, amount):
    """Cap actual HP loss, not raw calculated damage; no free healing.

    A hit which reaches the floor exactly also opens the challenge. Several
    contacts in the same exchange coalesce; HP costs do not trigger a duel.
    """
    current = session.hp.get(key, 0)
    if not active(session, key) or current <= 0 or amount <= 0:
        return amount
    available = max(0, current - floor(session, key))
    if amount >= available:
        session._turbo_pending.add(key)
        return min(amount, available)
    return amount


class WingChoice(discord.ui.View):
    """Both numbers are locked privately before either is revealed."""
    def __init__(self, keys, preselected=None):
        super().__init__(timeout=CHOICE_SECONDS)
        self.keys = frozenset(str(k) for k in keys)
        self.answers = dict(preselected or {})
        for number in (1, 2):
            button = discord.ui.Button(label=str(number), style=discord.ButtonStyle.primary)

            async def callback(interaction, value=number):
                key = str(interaction.user.id)
                if (key not in self.keys or key in self.answers or self.is_finished()):
                    return await interaction.response.send_message(
                        "This choice is not available to you.", ephemeral=True)
                # Record before awaiting; simultaneous clicks cannot change it.
                self.answers[key] = value
                try:
                    await interaction.response.send_message(
                        f"Your secret choice ({value}) is locked.", ephemeral=True)
                finally:
                    if self.complete:
                        self.stop()
            button.callback = callback
            self.add_item(button)

    @property
    def complete(self):
        return self.keys == self.answers.keys()


async def choose(session, key, other):
    keys = (key, other)
    # NPCs choose independently before the human sees any prompt. No account or
    # Discord interaction is needed for an NPC.
    preselected = {k: random.randint(1, 2) for k in keys if session._is_npc(k)}
    view = WingChoice(keys, preselected)
    if not view.complete:
        names = {str(p.id): p.display_name for p in session.players}
        embed = discord.Embed(
            title='⚡ TURBO WINGS — Break the Lock',
            description=(f"**{session.blades[key]['name']}** reached its 50% HP barrier.\n"
                         f"Defender: **{names[key]}** · Challenger: **{names[other]}**. Each must secretly choose **1** or **2**.\n"
                         "Matching numbers disable the wings. Different numbers keep them awakened.\n"
                         "Missing choices are picked randomly after 30 seconds."),
            colour=0xE7B629)
        try:
            msg = await session.channel.send(embed=embed, view=view)
        except Exception:
            view.stop()
            return None
        tasks = []
        try:
            if not view.complete:
                tasks = [asyncio.create_task(view.wait())]
                done_event = getattr(session, '_done_event', None)
                if done_event is not None:
                    tasks.append(asyncio.create_task(done_event.wait()))
                await asyncio.wait(tasks, timeout=CHOICE_SECONDS + 1,
                                   return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            view.stop()
            try:
                await msg.edit(view=None)
            except Exception:
                pass
    if session.finished:
        return None
    for k in keys:
        if k not in view.answers:
            view.answers[k] = random.randint(1, 2)
    return view.answers[key], view.answers[other]


async def resolve_pending(session, logs):
    pending = getattr(session, '_turbo_pending', None)
    if not pending:
        return
    # An actual Ring Out / Spin Finish / forfeit cannot be undone by wings.
    if session.finished:
        pending.clear()
        return
    for key in sorted(tuple(pending)):
        pending.discard(key)
        if not active(session, key) or session.hp.get(key, 0) <= 0:
            continue
        other = next(k for k in session.blades if k != key)
        if session.hp.get(other, 0) <= 0:
            # A raid life may be replaced after this lane completes.
            if getattr(session, '_org_raid', None) is not None:
                pending.add(key)
            continue
        result = await choose(session, key, other)
        if session.finished:
            pending.clear()
            return
        if result is None:
            logs.append("⚡ Turbo Wings remain awakened; choice unavailable. Retry on the next hit.")
            continue
        first, second = result
        matched = first == second
        if matched:
            session._turbo_wings[key] = False
        name = session.blades[key]['name']
        text = (f"⚡ **{name} — {first} vs {second}.** "
                + ("**TURBO WINGS DISABLED!** HP can now fall below 50%."
                   if matched else "**TURBO WINGS REMAIN AWAKENED!** The 50% HP barrier holds."))
        logs.append(text)
        # Publish immediately: compressed raid rounds and large result logs
        # can otherwise obscure the result of the secret choice.
        await session._send_battle_notice(text)
