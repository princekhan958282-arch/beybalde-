"""
cogs/story/story_reader.py — Interactive Visual Story Mode player & battle runner.
"""

from __future__ import annotations

from utils.render_workers import render_card as _render_worker

import asyncio
import logging
from typing import Optional

import discord

from utils import story_card as SCARD
from utils.database import grant_xp, mutate_user

from . import story_match as SM
from . import story_store as SS

log = logging.getLogger("beyblade_bot.story.reader")

_TYPE_ACCENTS = {
    "attack": "#EF4444",
    "defense": "#3B82F6",
    "stamina": "#F59E0B",
    "balance": "#A855F7",
}


async def _resolve_avatar_url(bot, url: Optional[str]) -> Optional[str]:
    if not url or not bot:
        return url
    try:
        from utils.avatar_info_card import resolve_avatar_image_url
        return await resolve_avatar_image_url(bot, url)
    except Exception:
        return url


async def resolve_speaker_payload(bot, speaker_type: str, ref: Optional[str],
                                  user) -> Optional[dict]:
    """Turn a scene speaker reference into a dict for `story_card.render_story_scene_card`."""
    stype = str(speaker_type or "none")
    if stype == "none":
        return None
    if stype == "player":
        avatar = getattr(user, "display_avatar", None)
        return {
            "name": getattr(user, "display_name", "Player"),
            "accent": "#3B82F6",
            "avatar_url": str(avatar.url) if avatar else None,
        }
    if stype == "npc":
        char = SS.get_character(ref or "")
        if not char:
            return {"name": "NPC", "accent": "#64748B"}
        asset = SS.get_asset(char.get("asset_id") or "")
        img_url = (asset.get("image_url") or None) if asset else None
        if img_url:
            img_url = await _resolve_avatar_url(bot, img_url)
        return {
            "name": char.get("name") or "NPC",
            "accent": char.get("accent_color") or "#3B82F6",
            "image_bytes": (asset.get("data") or None) if asset else None,
            "avatar_url": img_url,
        }
    if stype == "avatar":
        from cogs.avatar.avatar_engine import avatar_engine
        card = avatar_engine.get_avatar(ref or "")
        if not card:
            return {"name": str(ref or "Blader"), "accent": "#A855F7"}
        url = await _resolve_avatar_url(bot, card.get("image"))
        accent = _TYPE_ACCENTS.get(str(card.get("type") or "").lower(), "#A855F7")
        return {
            "name": card.get("name") or card.get("id") or "Blader",
            "accent": accent,
            "avatar_url": url,
        }
    if stype == "bey":
        from utils import database as DB
        blade = DB.get_beyblade(ref or "")
        if not blade:
            return {"name": str(ref or "Beyblade"), "accent": "#F59E0B"}
        accent = _TYPE_ACCENTS.get(str(blade.get("type") or "").lower(), "#F59E0B")
        return {
            "name": blade.get("name") or "Beyblade",
            "accent": accent,
            "blade_name": blade.get("name"),
            "avatar_url": blade.get("image_url"),
        }
    return None


async def render_scene_file(bot, user, chapter: dict, scene: dict,
                            scene_idx: int, total_scenes: int) -> Optional[discord.File]:
    left = await resolve_speaker_payload(
        bot, scene.get("left_type", "none"), scene.get("left_ref"), user
    )
    right = await resolve_speaker_payload(
        bot, scene.get("right_type", "none"), scene.get("right_ref"), user
    )
    bg_asset = SS.get_asset(scene.get("bg_asset_id") or "")
    bg_bytes = (bg_asset.get("data") or None) if bg_asset else None
    bg_url = (bg_asset.get("image_url") or None) if bg_asset else None
    if bg_url:
        bg_url = await _resolve_avatar_url(bot, bg_url)
    battle = scene.get("battle_json") if isinstance(scene.get("battle_json"), dict) else None
    battle_label = ""
    if battle and battle.get("blade"):
        opp = battle.get("opponent_name") or battle.get("blade")
        battle_label = f"{opp} ({battle.get('blade')})"

    buf = await _render_worker(
        SCARD.render_story_scene_card,
        chapter_title=chapter.get("title") or "Story Mode",
        scene_index=scene_idx,
        total_scenes=total_scenes,
        dialogue=scene.get("dialogue") or "",
        active_side=scene.get("active_side") or "left",
        left_speaker=left,
        right_speaker=right,
        speaker_override=scene.get("speaker_override") or "",
        bg_bytes=bg_bytes,
        bg_url=bg_url,
        battle_label=battle_label,
    )
    if buf is None:
        return None
    return discord.File(buf, filename="story_scene.jpg")


def claim_chapter_rewards(user_id: int, chapter: dict) -> dict:
    """Atomically record chapter clear and grant one-time rewards.

    Returns dict with keys:
      first_clear: bool
      coins: int
      xp: int
      blade: Optional[str]
      blade_full: bool
      avatar_name: Optional[str]
    """
    cid = str(chapter["chapter_id"])
    coins = max(0, int(chapter.get("reward_coins") or 0))
    xp = max(0, int(chapter.get("reward_xp") or 0))
    reward_blade = chapter.get("reward_blade") or None
    reward_avatar_id = chapter.get("reward_avatar_id") or None
    if reward_blade and SS.is_restricted_reward_blade(reward_blade):
        if not SS.is_restricted_reward_blade_approved(
            cid, reward_blade, created_by=chapter.get("created_by")
        ):
            log.warning(
                "[story] skipping unapproved restricted reward_blade %r on chapter %s",
                reward_blade, cid,
            )
            reward_blade = None

    outcome = {
        "first_clear": False,
        "coins": 0,
        "xp": 0,
        "blade": None,
        "blade_full": False,
        "avatar_name": None,
    }

    def apply(profile: dict):
        campaigns = profile.setdefault(SS.K_CAMPAIGNS, {})
        entry = dict(campaigns.get(cid) or {})
        already_claimed = bool(entry.get("reward_claimed"))
        entry["cleared"] = True

        if not already_claimed:
            outcome["first_clear"] = True
            if coins > 0:
                profile["coins"] = int(profile.get("coins", 0)) + coins
                outcome["coins"] = coins
            if reward_blade:
                from utils import database as DB
                from utils.inventory import can_add
                from utils.bey_components import reconcile
                blade = DB.get_beyblade(reward_blade)
                if blade:
                    if can_add(profile):
                        profile.setdefault("inventory", []).append(blade["name"])
                        if profile.get("active_beyblade") is None:
                            profile["active_beyblade"] = blade["name"]
                        reconcile(profile)
                        outcome["blade"] = blade["name"]
                    else:
                        outcome["blade_full"] = True
            if reward_avatar_id:
                try:
                    from cogs.avatar.avatar_engine import avatar_engine
                    from cogs.avatar.avatar_rewards import enqueue
                    card = avatar_engine.get_avatar(reward_avatar_id)
                    if card:
                        enqueue(profile, reward_avatar_id,
                                reward_id=f"story_campaign:{cid}")
                        outcome["avatar_name"] = card.get("name") or reward_avatar_id
                except Exception:
                    log.exception("[story] avatar reward enqueue failed for %s", cid)
            entry["reward_claimed"] = True

        campaigns[cid] = entry
        return dict(outcome)

    from utils import database as DB
    res = DB._mutate_user_sync(int(user_id), apply)
    if res["first_clear"] and xp > 0:
        try:
            grant_xp(int(user_id), xp)
            res["xp"] = xp
        except Exception:
            log.exception("[story] grant_xp failed for %s", user_id)
    return res


async def save_scene_progress(user_id: int, chapter_id: str, scene_idx: int,
                              *, won_scene_id: Optional[str] = None) -> None:
    def apply(profile: dict):
        campaigns = profile.setdefault(SS.K_CAMPAIGNS, {})
        entry = dict(campaigns.get(str(chapter_id)) or {})
        entry["scene_idx"] = max(0, int(scene_idx))
        won = list(entry.get("battles_won") or [])
        if won_scene_id and won_scene_id not in won:
            won.append(won_scene_id)
        entry["battles_won"] = won
        campaigns[str(chapter_id)] = entry
        return None

    await mutate_user(int(user_id), apply)


class StoryReaderView(discord.ui.View):
    """Interactive visual story reader with scene navigation, choices, and battles."""

    def __init__(self, cog, user: discord.Member, chapter: dict,
                 scenes: list[dict], *, start_idx: int = 0,
                 battles_won: Optional[list[str]] = None,
                 already_cleared: bool = False) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.user = user
        self.chapter = chapter
        self.scenes = scenes
        self.idx = max(0, min(int(start_idx), max(0, len(scenes) - 1)))
        self.battles_won: set[str] = set(battles_won or [])
        self.already_cleared = already_cleared
        self._busy = False
        self._build_controls()

    def current_scene(self) -> dict:
        return self.scenes[self.idx]

    def _battle_cfg(self) -> Optional[dict]:
        sc = self.current_scene()
        b = sc.get("battle_json")
        return b if isinstance(b, dict) and b.get("blade") else None

    def _battle_cleared_here(self) -> bool:
        sc = self.current_scene()
        return sc["scene_id"] in self.battles_won

    def _choices(self) -> list[dict]:
        sc = self.current_scene()
        raw = sc.get("choices_json")
        if not isinstance(raw, list):
            return []
        return [c for c in raw if isinstance(c, dict) and c.get("label")][:3]

    def _build_controls(self) -> None:
        self.clear_items()
        sc = self.current_scene()
        battle = self._battle_cfg()
        battle_pending = bool(battle) and not self._battle_cleared_here()
        choices = self._choices()
        is_last = self.idx >= len(self.scenes) - 1

        # Row 0: Navigation
        back_btn = discord.ui.Button(
            label="Back", emoji="◀️", style=discord.ButtonStyle.secondary,
            disabled=(self.idx <= 0), row=0,
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

        if not is_last:
            next_btn = discord.ui.Button(
                label="Next", emoji="▶️", style=discord.ButtonStyle.primary,
                disabled=(battle_pending or bool(choices)), row=0,
            )
            next_btn.callback = self._on_next
            self.add_item(next_btn)
        else:
            finish_btn = discord.ui.Button(
                label=("Complete" if not self.already_cleared else "Finish"),
                emoji="🏁", style=discord.ButtonStyle.success,
                disabled=battle_pending, row=0,
            )
            finish_btn.callback = self._on_finish
            self.add_item(finish_btn)

            if self.already_cleared and len(self.scenes) > 1:
                replay_btn = discord.ui.Button(
                    label="Replay", emoji="🔄", style=discord.ButtonStyle.secondary,
                    row=0,
                )
                replay_btn.callback = self._on_replay
                self.add_item(replay_btn)

        chapters_btn = discord.ui.Button(
            label="Chapters", emoji="📖", style=discord.ButtonStyle.secondary, row=0,
        )
        chapters_btn.callback = self._on_chapters
        self.add_item(chapters_btn)

        # Row 1: Battle Checkpoint (if any)
        if battle:
            blade_name = str(battle.get("blade"))
            b_label = (f"Battle: {blade_name}" if battle_pending
                       else f"Rematch: {blade_name}")[:80]
            b_style = (discord.ButtonStyle.danger if battle_pending
                       else discord.ButtonStyle.secondary)
            b_btn = discord.ui.Button(
                label=b_label, emoji="⚔️", style=b_style, row=1,
            )
            b_btn.callback = self._on_battle
            self.add_item(b_btn)

        # Row 2: Branching choices (if any)
        if choices and not battle_pending:
            for c_idx, choice in enumerate(choices):
                c_btn = discord.ui.Button(
                    label=str(choice["label"])[:80],
                    style=discord.ButtonStyle.primary,
                    row=2,
                )
                target = choice.get("target_order")
                c_btn.callback = self._make_choice_cb(target, c_idx)
                self.add_item(c_btn)

    def fallback_embed(self) -> discord.Embed:
        sc = self.current_scene()
        e = discord.Embed(
            title=f"📖 {self.chapter.get('title', 'Story Mode')} "
                  f"({self.idx + 1}/{len(self.scenes)})",
            description=sc.get("dialogue") or "...",
            colour=0x3498DB,
        )
        battle = self._battle_cfg()
        if battle:
            status = "✅ Cleared" if self._battle_cleared_here() else "⚔️ Win to continue!"
            e.add_field(
                name=f"Battle Checkpoint — {battle.get('blade')}",
                value=f"Level {battle.get('level', 100)} · {status}",
                inline=False,
            )
        return e

    async def render_payload(self) -> tuple[Optional[discord.File], Optional[discord.Embed]]:
        f = await render_scene_file(
            self.cog.bot, self.user, self.chapter,
            self.current_scene(), self.idx, len(self.scenes),
        )
        if f is not None:
            return f, None
        return None, self.fallback_embed()

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                "That isn't your story session — run `;story` yourself.",
                ephemeral=True,
            )
            return False
        if self._busy:
            await interaction.response.send_message(
                "Please wait a moment…", ephemeral=True,
            )
            return False
        return True

    async def _update_message(self, interaction: discord.Interaction) -> None:
        self._build_controls()
        file, embed = await self.render_payload()
        await save_scene_progress(self.user.id, self.chapter["chapter_id"], self.idx)
        kwargs: dict = {"view": self}
        if file is not None:
            kwargs["attachments"] = [file]
            kwargs["embed"] = None
            kwargs["content"] = None
        else:
            kwargs["attachments"] = []
            kwargs["embed"] = embed
            kwargs["content"] = None
        await interaction.edit_original_response(**kwargs)

    async def _navigate(self, interaction: discord.Interaction, new_idx: int) -> None:
        self._busy = True
        try:
            await interaction.response.defer()
            self.idx = max(0, min(len(self.scenes) - 1, new_idx))
            await self._update_message(interaction)
        finally:
            self._busy = False

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self._navigate(interaction, self.idx - 1)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self._navigate(interaction, self.idx + 1)

    async def _on_replay(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self._navigate(interaction, 0)

    def _make_choice_cb(self, target_order, choice_idx: int):
        async def _cb(interaction: discord.Interaction) -> None:
            if not await self._guard(interaction):
                return
            next_idx = self.idx + 1
            if target_order is not None:
                try:
                    want = int(target_order)
                    for i, s in enumerate(self.scenes):
                        if int(s.get("scene_order", i)) == want:
                            next_idx = i
                            break
                except (TypeError, ValueError):
                    pass
            await self._navigate(interaction, next_idx)
        return _cb

    async def _on_chapters(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        self._busy = True
        try:
            await interaction.response.defer()
            view = self.cog.picker(self.user)
            await interaction.edit_original_response(
                content=None, embed=view.embed(), view=view, attachments=[]
            )
        finally:
            self._busy = False

    async def _on_finish(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        self._busy = True
        try:
            await interaction.response.defer()
            res = await asyncio.to_thread(claim_chapter_rewards, self.user.id, self.chapter)
            self.already_cleared = True
        finally:
            self._busy = False

        lines = [f"You completed **{self.chapter.get('title', 'Chapter')}**!"]
        if res["first_clear"]:
            parts = []
            if res["coins"]:
                parts.append(f"🪙 **{res['coins']:,}** Beycoins")
            if res["xp"]:
                parts.append(f"✨ **{res['xp']:,}** Trainer XP")
            if res["blade"]:
                parts.append(f"🌀 Beyblade: **{res['blade']}**")
            if res["avatar_name"]:
                parts.append(f"🃏 Blader Card: **{res['avatar_name']}** (check your avatar rewards!)")
            if parts:
                lines.append("\n**Rewards Earned:**\n" + "\n".join(f"• {p}" for p in parts))
            if res["blade_full"]:
                lines.append("\n⚠️ Your Beyblade inventory is full — free a slot to receive the blade reward.")
        else:
            lines.append("\n*Already cleared — replays award no extra payout.*")

        e = discord.Embed(
            title="🏆 Chapter Complete!",
            description="\n".join(lines),
            colour=0x2ECC71,
        )
        await interaction.followup.send(embed=e, ephemeral=False)

    async def _on_battle(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        self._busy = True
        battle_started = False
        try:
            battle = self._battle_cfg()
            if not battle:
                return await interaction.response.send_message(
                    "No battle configured for this scene.", ephemeral=True
                )
            if int(self.user.id) in self.cog._active:
                return await interaction.response.send_message(
                    "You're already in a Story Mode battle.", ephemeral=True
                )
            from cogs.battle.boss.boss_copy import has_equipped_blade
            if not await has_equipped_blade(self.user.id):
                return await interaction.response.send_message(
                    "You need a Beyblade equipped — `;equip <name>`.", ephemeral=True
                )

            self.cog._active.add(int(self.user.id))
            battle_started = True
            await interaction.response.defer()
            asyncio.get_running_loop().create_task(
                self._run_battle_task(interaction, battle)
            )
        except Exception:
            if battle_started:
                self.cog.release(self.user.id)
            raise
        finally:
            self._busy = False

    async def _run_battle_task(self, interaction: discord.Interaction,
                               battle: dict) -> None:
        from cogs.story.story_cog import player_blade
        channel = interaction.channel
        try:
            blade_name = str(battle.get("blade"))
            level = int(battle.get("level") or 100)
            built_opp = SM.build_opponent_blade(blade_name, level=level)
            if built_opp is None:
                await channel.send(f"⚠️ **{blade_name}** isn't in the Beyblade roster.")
                return
            opponent_blade, hp_gain = built_opp

            built_player = await player_blade(self.user.id)
            if built_player is None:
                await channel.send("❌ You need a Beyblade equipped.")
                return
            p_blade, _copy = built_player

            scene = self.current_scene()
            opp_name = battle.get("opponent_name") or blade_name
            diff = str(battle.get("difficulty") or "elite")
            vp_target = int(battle.get("victory_target") or 3)
            avatar_id = battle.get("avatar_id") or None

            await channel.send(embed=discord.Embed(
                title=f"⚔️ Story Battle — {opp_name}",
                description=(
                    f"Chapter: **{self.chapter.get('title', 'Story')}**\n"
                    f"Opponent Blade: **{blade_name}** (Lv. {level})\n"
                    f"First to **{vp_target}** Victory Points wins."
                ),
                colour=0xE67E22,
            ))
            try:
                from cogs.battle.skill_prompt import resolve_avatar_skills_solo
                await resolve_avatar_skills_solo(channel, self.user)
            except Exception:                            # noqa: BLE001
                log.exception("[story] skill prompt failed for %s", self.user.id)

            match = SM.StoryBattleMatch(
                self.cog.bot,
                channel,
                self.user,
                p_blade,
                title=self.chapter.get("title") or "Story Battle",
                opponent_name=opp_name,
                opponent_blade_name=blade_name,
                level=level,
                difficulty=diff,
                avatar_id=avatar_id,
                victory_target=vp_target,
            )
            won = await match.run(opponent_blade, hp_gain=hp_gain)
            await channel.send(embed=match.result_embed())

            if won:
                self.battles_won.add(scene["scene_id"])
                await save_scene_progress(
                    self.user.id, self.chapter["chapter_id"], self.idx,
                    won_scene_id=scene["scene_id"],
                )
                # Refresh the story reader message so Next/Finish unlocks right away
                self._build_controls()
                file, embed = await self.render_payload()
                try:
                    if file is not None:
                        await interaction.message.edit(
                            content=None, embed=None, view=self, attachments=[file]
                        )
                    else:
                        await interaction.message.edit(
                            content=None, embed=embed, view=self, attachments=[]
                        )
                except Exception:
                    # Fallback: post a fresh reader card if the original message aged out
                    f2, e2 = await self.render_payload()
                    if f2 is not None:
                        await channel.send(file=f2, view=self)
                    else:
                        await channel.send(embed=e2, view=self)
        except Exception:                                # noqa: BLE001
            log.exception("[story] campaign battle failed")
            try:
                await channel.send("⚠️ That story battle ended unexpectedly.")
            except Exception:                            # noqa: BLE001
                pass
        finally:
            self.cog.release(self.user.id)
