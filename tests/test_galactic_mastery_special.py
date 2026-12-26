"""The hidden max-mastery Special is owner-scoped and uses split damage."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs.battle.session import BattleSession
from cogs.battle.boss import boss_ai
from cogs.battle.purification import effective_stats
from cogs.story import story_ai
from cogs.story.story_match import NPCFighter
from cogs.extras import mastery
from utils import database as DB, mastery_special as M
from utils.userstore import UserStore


def test_mastery_unlock_and_private_preview():
    base = DB.get_beyblade("Galactic Astral")
    snapshot = deepcopy(base)
    xp = mastery.xp_for_level(mastery.MAX_MASTERY_LEVEL)
    for value in (0, xp - 1, xp, xp + 100):
        profile = {"mastery": {base["name"]: {"xp": value}}}
        resolved = M.resolve(profile, base)
        if value < xp:
            assert resolved["special_move"]["name"] == "Galactic Rift Slash"
            assert not M.true_hits(resolved) and M.private_description(profile, base) is None
        else:
            assert resolved["special_move"]["name"] == "Galactic Meteor Shower"
            assert resolved["special_move"]["damage_per_hit"] == 120
            assert resolved["special_move"]["hits"] == 2
            assert M.true_hits(resolved) == (1000, 1000)
            assert "Meteor Shower" in M.private_description(profile, base)
        assert base == snapshot
    other = DB.get_beyblade("Victory Valkyrie")
    assert not M.true_hits(M.resolve(profile, other))


async def make_session(monkeypatch, tmp_path, *, npc=False, trial=False):
    store = UserStore(str(tmp_path / "meteor.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    # Same Bey, different ownership-specific mastery, with a threshold edge.
    for uid, xp in ((55, 6000), (56, 5999)):
        p = DB._default_profile(str(uid))
        p.update(inventory=["Galactic Astral"], active_beyblade="Galactic Astral",
                 mastery={"Galactic Astral": {"xp": xp}})
        store.put_one(str(uid), p)
    def member(uid):
        return SimpleNamespace(id=uid, display_name=str(uid), mention=f"<@{uid}>", bot=False)
    blade = DB.get_beyblade("Galactic Astral")
    opponent = NPCFighter(9017, "Trial of Will") if npc else member(56)
    foe_blade = M.for_abyssal_trial(blade) if trial else blade
    controller_cls = story_ai.GalacticTrialOpponent if trial else story_ai.LeagueOpponent
    controller = controller_cls(opponent, foe_blade, "nightmare") if npc else None
    s = await BattleSession.create(
        bot=SimpleNamespace(dispatch=lambda *a: None), channel=SimpleNamespace(send=AsyncMock()),
        p1=member(55), p2=opponent, blade1=blade, blade2=foe_blade, npc_controller=controller,
        avatars_enabled=False, payout=False)
    return s, store


@pytest.mark.asyncio
@pytest.mark.parametrize("npc", [False, True])
async def test_normal_match_unlock_scope_and_exact_true_damage(monkeypatch, tmp_path, npc):
    s, store = await make_session(monkeypatch, tmp_path, npc=npc)
    p, e = "55", "9017" if npc else "56"
    try:
        assert M.true_hits(s.blades[p]) == (1000, 1000)
        assert s.blades[e]["special_move"]["name"] == "Galactic Rift Slash"
        assert not M.true_hits(s.blades[e])
        s.hp[e] = s.max_hp_per_player[e] = 10000
        s.status.add_shield(e, 10000)
        s.status.set_invulnerable(e, 1)
        s.status.set_duration("true_damage_turns", p, 3)
        s.moves = {p: "special", e: "charge"}
        s.stamina_manager.gauge[p] = 150
        monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
        await s._resolve_round()
        assert s.hp[e] == 10000
        assert s.attack_manager.committed_damage[p] == 0
        assert s.attack_manager.committed_hits[p] == 0
        assert s.status.get_shield(e) == 10000
        # With the last invulnerability turn expired, shields still block
        # only the normal portion. The fixed true component lands twice.
        s.status.true_damage_turns[p] = 0
        s.moves = {p: "special", e: "charge"}
        s.stamina_manager.gauge[p] = 150
        s.stamina_manager.stamina[p] = s.stamina_manager.cap_for(p)
        await s._resolve_round()
        assert s.hp[e] == 8000
        assert 9000 < s.status.get_shield(e) < 10000
        assert s.attack_manager.committed_damage[p] == 2000
        assert s.attack_manager.committed_hits[p] == 2
        assert s.status.shatter_stacks[e] >= 1
        # Next non-special round does not charge any hidden rider.
        before = s.hp[e]
        s.moves = {p: "charge", e: "charge"}
        await s._resolve_round()
        assert s.hp[e] == before
        # The NPC/other player and the shared registry never gain the move.
        assert not M.true_hits(s.blades[e])
        assert DB.get_beyblade("Galactic Astral")["special_move"]["name"] == "Galactic Rift Slash"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_iq_projection_prices_both_true_hits(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path)
    try:
        p, e = "55", "56"
        s.hp[e] = s.max_hp_per_player[e] = 10000
        a, b = story_ai.project(s, p, e), story_ai.project(s, e, p)
        no_rider = a.clone()
        no_rider.ability_blade["special_move"]["name"] = "plain"
        b1, b2 = b.clone(), b.clone()
        base = boss_ai.resolve(no_rider, b1, "special", "charge", simulate=True)
        meteor = boss_ai.resolve(a, b2, "special", "charge", simulate=True)
        assert meteor["dmg_to_b"] - base["dmg_to_b"] == 2000
        assert b1.hp - b2.hp == 2000
        assert s.hp[e] == 10000
    finally:
        store.close()


@pytest.mark.asyncio
async def test_private_info_and_raid_loadout(monkeypatch, tmp_path):
    from cogs.economy import profile as profile_cog
    from cogs.battle.boss.boss_battle import _player_fighter
    from unittest.mock import MagicMock
    s, store = await make_session(monkeypatch, tmp_path)
    try:
        base = DB.get_beyblade("Galactic Astral")
        rendered = AsyncMock(return_value=None)
        monkeypatch.setattr(profile_cog.info_card, "render_info_card", rendered)
        monkeypatch.setattr(profile_cog, "_viewer_parts", AsyncMock(return_value={}))
        monkeypatch.setattr(profile_cog, "build_beypedia_embed", AsyncMock(return_value=None))
        for uid in (55, 56):
            author = SimpleNamespace(id=uid, send=AsyncMock())
            ctx = SimpleNamespace(author=author, typing=MagicMock(), send=AsyncMock())
            ctx.typing.return_value.__aenter__ = AsyncMock()
            ctx.typing.return_value.__aexit__ = AsyncMock()
            await profile_cog.ProfileCog._send_bey_card(SimpleNamespace(), ctx, deepcopy(base))
            assert rendered.await_args.args[0]["special_move"]["name"] == "Galactic Rift Slash"
            if uid == 55:
                assert "Galactic Meteor Shower" in author.send.await_args.args[0]
            else:
                author.send.assert_not_awaited()
            fighter, blade = await _player_fighter(uid)
            if uid == 55:
                assert fighter.special_hits == 2
                assert fighter.special_damage >= 240
                assert M.true_hits(blade) == (1000, 1000)
            else:
                assert fighter.special_hits == 4 and not M.true_hits(blade)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_abyssal_trial_npc_uses_meteor_and_respects_immunity(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, npc=True, trial=True)
    p, e = "55", "9017"
    try:
        assert s.npc_controller.iq == 5
        assert s.npc_controller.difficulty == "nightmare"
        assert M.true_hits(s.blades[e]) == (1000, 1000)
        # NPC snapshot uses its authored Special, not a human profile.
        s.hp[p] = s.max_hp_per_player[p] = 10000
        s.status.add_shield(p, 10000)
        s.status.set_invulnerable(p, 1)
        npc, player = story_ai.project(s, e, p), story_ai.project(s, p, e)
        assert player.invulnerable_turns == 1
        result = boss_ai.resolve(npc, player, "special", "charge", simulate=True)
        assert result["dmg_to_b"] == 0 and player.hp == 10000
        assert player.invulnerable_turns == 0
        result = boss_ai.resolve(npc, player, "special", "charge", simulate=True)
        assert result["dmg_to_b"] >= 2000
        # Real round: the trial fighter can use the move with no mastery.
        monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
        s.moves = {p: "charge", e: "special"}
        s.stamina_manager.gauge[e] = 150
        await s._resolve_round()
        assert s.hp[p] == 10000
        s.moves = {p: "charge", e: "special"}
        s.stamina_manager.gauge[e] = 150
        s.stamina_manager.stamina[e] = s.stamina_manager.cap_for(e)
        await s._resolve_round()
        assert s.hp[p] == 8000
        assert s.attack_manager.committed_hits[e] == 2
    finally:
        store.close()


def test_raid_argus_aegis_blocks_meteor_true_hits():
    from cogs.battle.boss.argus import ArgusState
    blade = M.for_abyssal_trial(DB.get_beyblade("Galactic Astral"))
    attacker = boss_ai.Fighter("Galactic Astral", 10000, 10000, 176, 88, 120,
                               ability_blade=blade, special_damage=240)
    foe = boss_ai.Fighter("Argus", 10000, 10000, 100, 100, 100, state=ArgusState())
    foe.state.aegis_turns = 1
    first = boss_ai.resolve(attacker, foe, "special", "charge", simulate=True)
    assert first["dmg_to_b"] == 0 and foe.hp == 10000
    second = boss_ai.resolve(attacker, foe, "special", "charge", simulate=True)
    assert second["dmg_to_b"] >= 2000
