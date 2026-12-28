"""Free-first story, reward ledger, boss full kit and defense immunity."""
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.avatar.avatar_engine import avatar_engine
from cogs.battle import azeroth, veyrath
from cogs.battle.fallen_empire_rules import imperial_armor
from cogs.battle.purification import effective_stats
from cogs.story import fallen_empire as F
from utils import fallen_empire as E, corruption_progress as P, bey_components as BC
from utils.character_registry import REGISTRY
from tests.test_unknown_corruption import profile_with, mature
from tools.sim_battle_ticks import FakeChannel, FakePlayer, BattleSession, get_beyblade, play_round

A = "1001"
B = str(F.BOSS_ID)


def test_ledger_passes_clone_rewards_abort_and_duplicate_settlement():
    p = {}
    E.grant_vote(p)
    assert E.passes(p) == 2 and not E.story_seen(p)
    assert E.free_available(p)
    assert E.reserve(p, "first", now=100) == "free"
    assert E.passes(p) == 2 and E.story_seen(p) and not E.free_available(p)
    with pytest.raises(E.EmpireError):
        E.reserve(p, "second", now=101)
    assert E.renew(p, "first", now=102)
    assert E.settle(p, "first", "win")
    assert not E.settle(p, "first", "win")
    assert E.clones(p) == 1
    assert E.reserve(p, "second", now=200) == "pass"
    assert E.settle(p, "second", "loss")
    assert E.passes(p) == 1 and E.clones(p) == 1
    assert E.reserve(p, "third", now=201) == "pass"
    assert E.settle(p, "third", "loss")
    assert E.passes(p) == 0
    with pytest.raises(E.EmpireError, match="/vote"):
        E.reserve(p, "fourth", now=202)
    E.grant_vote(p)
    E.reserve(p, "fourth", now=300)
    assert E.settle(p, "fourth", "abort")
    assert E.passes(p) == 2
    assert not E.settle(p, "fourth", "abort")
    E.reserve(p, "crash", now=400)
    assert not E.recover_expired(p, now=401)
    assert E.recover_expired(p, now=400 + E.LEASE_SECONDS)
    assert E.passes(p) == 2
    assert not E.recover_expired(p, now=10000)
    assert not E.settle(p, "crash", "win")


def test_free_entry_abort_and_expired_lease_restore_only_free_attempt():
    p = {}
    assert E.reserve(p, "free", now=1) == "free"
    assert E.passes(p) == 0 and not E.free_available(p)
    assert E.settle(p, "free", "abort")
    assert E.free_available(p) and E.story_seen(p) and E.passes(p) == 0
    assert not E.settle(p, "free", "win")
    assert E.reserve(p, "crash", now=2) == "free"
    assert E.recover_expired(p, now=2+E.LEASE_SECONDS)
    assert E.free_available(p) and E.passes(p) == 0
    assert E.reserve(p, "retry", now=1000) == "free"
    assert E.settle(p, "retry", "loss")
    assert not E.free_available(p) and E.passes(p) == 0 and E.clones(p) == 0
    with pytest.raises(E.EmpireError, match="/vote"):
        E.reserve(p, "retry2", now=1001)


def test_legacy_paid_profile_does_not_gain_second_free_attempt():
    p = {E.KEY: {"passes": 1, "clones": 0, "story_seen": True}}
    assert not E.free_available(p)
    assert E.reserve(p, "paid", now=1) == "pass"
    assert E.passes(p) == 0
    assert E.settle(p, "paid", "abort")
    assert E.passes(p) == 1 and not E.free_available(p)


def test_clone_cs_ascension_materials_not_collectibles_and_atomic_sacrifice():
    p, iid = profile_with()
    st = mature(p, iid, now=0)
    st["form"] = 7
    st["exclusive_wins"] = list(P.exclusive_roster())
    E.grant_vote(p)
    for i in range(2):
        E.reserve(p, str(i))
        assert E.settle(p, str(i), "win")
    p["inventory"] += ["Azeroth Veyrath"] * 3
    BC.reconcile(p)
    q = P.azeroth_sacrifice_quote(p, iid)
    assert q["use_clones"] == 2 and q["use_originals"] == 3
    assert REGISTRY.find_bey("Azeroth Clone") is None
    assert "Azeroth Clone" not in p["inventory"]
    before = copy.deepcopy(p)
    with pytest.raises(P.CorruptionError):
        P.ascension(p, iid, now=P.FUSION_SECONDS + 1, expected_clones=5)
    assert p == before
    assert P.ascension(p, iid, now=P.FUSION_SECONDS + 1, expected_clones=2)
    assert E.clones(p) == 0 and "Azeroth Veyrath" not in p["inventory"]
    with pytest.raises(P.CorruptionError):
        P.ascension(p, iid, now=P.FUSION_SECONDS + 1)


def test_five_clones_prefer_materials_and_keep_original():
    p, iid = profile_with()
    st = mature(p, iid, now=0)
    st["form"] = 7
    st["exclusive_wins"] = list(P.exclusive_roster())
    for i in range(5):
        E.grant_vote(p)
        E.reserve(p, str(i))
        E.settle(p, str(i), "win")
    p["inventory"] += ["Azeroth Veyrath"]
    BC.reconcile(p)
    assert P.ascension(p, iid, now=P.FUSION_SECONDS + 1)
    assert E.clones(p) == 0 and "Azeroth Veyrath" in p["inventory"]


@pytest.mark.asyncio
async def test_stale_profile_cannot_restore_spent_pass_or_clone(tmp_path, monkeypatch):
    from utils import database as DB
    from utils.userstore import UserStore
    store = UserStore(str(tmp_path / "empire.db"))
    monkeypatch.setattr(DB, "USER_STORE", store)
    try:
        await DB.mutate_user(123, E.grant_vote)
        stale = await DB.get_user(123)
        assert await DB.mutate_user(123, lambda p: E.reserve(p, "free")) == "free"
        await DB.mutate_user(123, lambda p: E.settle(p, "free", "loss"))
        await DB.update_user(123, stale)
        assert not E.free_available(await DB.get_user(123))
        stale = await DB.get_user(123)
        assert await DB.mutate_user(123, lambda p: E.reserve(p, "battle")) == "pass"
        await DB.mutate_user(123, lambda p: E.settle(p, "battle", "win"))
        await DB.update_user(123, stale)
        current = await DB.get_user(123)
        assert E.passes(current) == 1 and E.clones(current) == 1
        stale = copy.deepcopy(current)
        await DB.mutate_user(123, lambda p: E.consume_clones(p, 1))
        await DB.update_user(123, stale)
        assert E.clones(await DB.get_user(123)) == 0
    finally:
        store.close()


def make_boss():
    avatar_engine.load()
    npc, blade, controller = F.build_vessel()
    player = FakePlayer(int(A), "Challenger")
    s = BattleSession(None, FakeChannel(), player, npc, copy.deepcopy(get_beyblade("Victory Valkyrie")),
                      blade, npc_controller=controller, payout=False)
    s.hp[A] = s.max_hp_per_player[A] = 100000
    s.hp[B] = s.max_hp_per_player[B] = 100000
    return s


def test_boss_identity_full_set_level_and_immunity():
    s = make_boss()
    assert s.npc_controller.iq == 5 and s.npc_controller.iq_label == "OG IQ 5"
    assert s.npc_controller.difficulty == "nightmare"
    assert s.bey_levels[B] == 100 and s.blades[B]["id"] == "BB041"
    assert veyrath.paired(s, B) and azeroth.paired(s, B)
    assert imperial_armor(s, B) and not imperial_armor(s, A)
    assert [sk["cost"] for sk in s.skills_manager.get_blader_skills(B)] == [13, 25, 50]
    assert [sk["cost"] for sk in s.skills_manager.get_bit_beast_skills(B)] == [13, 25, 50]
    old = effective_stats(s, B)["defense"]
    s.status.add_buff(B, "defense", -200, 2)
    assert effective_stats(s, B)["defense"] == old
    s.ability._run_ops({"do": [{"op":"enemy_debuff_pct", "stat":"defense", "pct":50, "turns":3},
                              {"op":"shatter","stat":"defense","pct":30}]},
                       "Guard Breaker", A, B, "attack", 0, 0, [])
    assert effective_stats(s, B)["defense"] == old
    assert s.status.shatter_stacks.get(B, 0) == 0
    from cogs.battle.unknown_rules import shred_stats
    assert shred_stats(s, B, {"defense": old}, .9)["defense"] == old
    # Dedicated Critical Hit penetration remains valid.
    lowered = s.attack_manager._apply_def_ignore_to_ostats(B, {"defense": old}, .60)
    assert lowered["defense"] == pytest.approx(old * .4)
    s.status.add_buff(A, "defense", -10, 2)
    assert s.status.get_buff_bonus(A, "defense") == -10
    # Markers don't protect a normal player's original.
    s.blades[A] = copy.deepcopy(get_beyblade("Azeroth Veyrath"))
    assert not imperial_armor(s, A)


@pytest.mark.asyncio
async def test_boss_balance_and_corruption_restrictions():
    from cogs.story.story_match import build_opponent_blade
    from cogs.battle import corruption as C
    from utils import bey_levels as L

    avatar_engine.load()
    npc, vessel, controller = F.build_vessel()
    spriggan, _ = build_opponent_blade("Storm Spriggan", 100)
    profile = {P.CS_PLUS_KEY: True, "bey_progress": {"Storm Spriggan": {"xp": L.xp_for_level(100)}}}
    with patch.object(C, "has_corruption_access", lambda key: str(key) == A):
        s = BattleSession(None, FakeChannel(), FakePlayer(int(A), "Challenger"), npc, spriggan, vessel,
                          npc_controller=controller, payout=False,
                          _prefetch={A: {"profile": profile, "stat_mult": 1,
                                        "effective_special": spriggan["stats"]["special"]}})
        assert C.state_for(s, A) is None
        assert not C.can_activate_stage1(s, A)
        assert C.active_button_for(s) is None
        s.type_gimmicks.rng = lambda: .99
        await play_round(s, "defense", "stamina")
        assert s.skills_manager.effect(B, "veyrath_knight_dominion")
        assert azeroth.defense_pierce(s, B, A) == pytest.approx(.5)
        assert azeroth.conquest_limit(s, B, azeroth.CONQUEST_COUNTER, 10) == 10
        assert s.ability.counters[(B, azeroth.CONQUEST_COUNTER)] == 10
        assert s.attack_manager._crit_specs_for(B, s.blades[B], "attack") == ([], [])
        assert s.attack_manager._crit_specs_for(B, s.blades[B], "special") == ([], [])
        # The same collectible on the player's side retains its normal critical hits.
        s.blades[A] = copy.deepcopy(get_beyblade("Azeroth Veyrath"))
        assert any(s.attack_manager._crit_specs_for(A, s.blades[A], "attack"))


@pytest.mark.asyncio
async def test_prime_whisper_corruption_cannot_awaken_against_boss():
    avatar_engine.load()
    npc, vessel, controller = F.build_vessel()
    whisper = copy.deepcopy(get_beyblade("Prime Whisper"))
    s = BattleSession(None, FakeChannel(), FakePlayer(int(A), "Challenger"), npc,
                      whisper, vessel, npc_controller=controller, payout=False)
    s.hp[A] = int(s.max_hp_per_player[A] * .3)
    await s._check_corruption_intercept([])
    s.ability.check_awakening_thresholds([])
    assert not s.blades[A].get("has_awakened")
    assert not s.blades[A].get("is_awakened")
    assert s.status.get_buff_bonus(A, "attack") == 0


@pytest.mark.asyncio
async def test_boss_uses_exact_blader_schedule_and_holds_recovery_energy():
    s = make_boss()
    mgr = s.skills_manager
    s.type_gimmicks.rng = lambda: .99
    assert mgr.get_bit_beast_energy(B) == 10
    await play_round(s, "defense", "charge")
    assert mgr.effect(B, "veyrath_knight_dominion")
    assert not mgr.effect(B, "veyrath_raven_omen")
    assert not mgr.effect(B, "veyrath_fallen_emperor")
    assert mgr.get_blader_energy(B) == 75
    assert mgr.get_bit_beast_energy(B) == 15  # next round charge; Execution spent 25
    await play_round(s, "defense", "charge")
    assert mgr.effect(B, "veyrath_raven_omen")
    assert not mgr.effect(B, "veyrath_fallen_emperor")
    assert mgr.get_blader_energy(B) == 62
    await play_round(s, "defense", "charge")
    assert not mgr.effect(B, "veyrath_fallen_emperor")
    assert mgr.get_blader_energy(B) == 62
    await play_round(s, "defense", "charge")
    assert mgr.effect(B, "veyrath_fallen_emperor")
    assert mgr.get_blader_energy(B) == 12
    assert azeroth.conquest_limit(s, B, azeroth.CONQUEST_COUNTER, 10) == 10
    # No emergency: do not spend a charged Fallen Knight before round 11.
    s.stamina_manager.stamina[B] = s.stamina_manager.cap_for(B)
    s.stability_manager.stability[B] = s.stability_manager.max[B]
    before = s.ability.counters[(B, azeroth.CONQUEST_COUNTER)]
    await play_round(s, "defense", "charge")
    assert s.ability.counters[(B, azeroth.CONQUEST_COUNTER)] == before
    assert mgr.get_blader_energy(B) == 12


def test_og5_uses_charged_skills_after_round_10():
    s = make_boss()
    mgr = s.skills_manager
    st = mgr.states[B]

    s.round = 11
    st.blader_energy = 100
    st.bit_beast_energy = 100
    s.npc_controller.select_signature_skills(mgr, B)
    assert st.blader_pending == 2
    assert st.bit_beast_pending == 3  # Fallen Knight takes late-game priority.

    # At Conquest cap, Dominion is no longer useful; the AI spends the
    # available Blader energy on Raven's Omen instead.
    s.round = 12
    st.blader_pending = None
    st.bit_beast_pending = None
    st.blader_used_round = 11
    st.bit_beast_used_round = 11
    st.blader_energy = 100
    st.bit_beast_energy = 100
    s.ability.counters[(B, azeroth.CONQUEST_COUNTER)] = 10
    s.npc_controller.select_signature_skills(mgr, B)
    assert st.blader_pending == 1
    assert st.bit_beast_pending == 3


@pytest.mark.asyncio
async def test_og5_reacts_only_after_human_choice_and_uses_correct_special_gate():
    s = make_boss()
    sm = s.stamina_manager
    from cogs.battle import special_gate
    for player_move, response in (("attack", "attack"), ("defense", "stamina"),
                                  ("stamina", "attack"), ("charge", "attack"),
                                  ("special", "defense")):
        s.moves = {A: None, B: None}
        sm.stamina[B] = sm.cap_for(B)
        sm.gauge[B] = 0
        await s._prime_npc_move()
        assert s.moves[B] is None
        s.moves[A] = player_move
        await s._prime_npc_move()
        assert s.moves[B] == response
        # A second prime does not replace the locked reaction.
        await s._prime_npc_move()
        assert s.moves[B] == response
    s.moves = {A: "special", B: None}
    sm.gauge[B] = special_gate.gauge_cost(s.blades[B])
    await s._prime_npc_move()
    assert s.moves[B] == "special"
    s.moves = {A: "special", B: None}
    sm.gauge[B] = 0
    s.defense_locked_turns[B] = 2
    await s._prime_npc_move()
    assert s.moves[B] == "stamina"


@pytest.mark.asyncio
@pytest.mark.parametrize("player_move", ["attack", "defense", "stamina", "charge", "special"])
async def test_og5_prioritizes_attack_after_round_four(player_move):
    s = make_boss()
    s.round = 5
    s.moves = {A: player_move, B: None}
    s.stamina_manager.stamina[B] = s.stamina_manager.cap_for(B)
    await s._prime_npc_move()
    assert s.moves[B] == "attack"


@pytest.mark.asyncio
@pytest.mark.parametrize("slot, expected", [(1, "attack"), (2, "attack"), (3, "defense")])
async def test_og5_defends_against_argus_deathless_selection(slot, expected):
    s = make_boss()
    s.round = 5
    s.avatar_cards[A] = copy.deepcopy(avatar_engine.get_avatar("avatar_x002"))
    s.skills_manager._state_for(A).blader_energy = 100
    assert s.skills_manager.select_blader_skill(A, slot)[0]
    s.moves = {A: "attack", B: None}
    await s._prime_npc_move()
    assert s.moves[B] == expected


@pytest.mark.asyncio
async def test_og5_deathless_defense_falls_back_when_locked():
    s = make_boss()
    s.round = 5
    s.avatar_cards[A] = copy.deepcopy(avatar_engine.get_avatar("avatar_x002"))
    s.skills_manager._state_for(A).blader_energy = 100
    assert s.skills_manager.select_blader_skill(A, 3)[0]
    s.moves = {A: "attack", B: None}
    s.defense_locked_turns[B] = 1
    await s._prime_npc_move()
    assert s.moves[B] == "stamina"


@pytest.mark.asyncio
async def test_og5_attack_falls_back_when_unaffordable():
    s = make_boss()
    s.round = 5
    s.moves = {A: "defense", B: None}
    s.stamina_manager.stamina[B] = 0.5
    s.skills_manager._state_for(B).bit_beast_energy = 0
    await s._prime_npc_move()
    assert s.moves[B] == "stamina"


@pytest.mark.asyncio
async def test_actual_submit_move_acknowledges_then_locks_reactive_move():
    import asyncio
    s = make_boss()
    await s._prime_npc_move()
    assert s.moves[B] is None
    async def ack(*args, **kwargs):
        assert s.moves[A] == "defense" and s.moves[B] is None
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock(side_effect=ack)))
    with patch.object(s, "_resolve_round", AsyncMock()) as resolve:
        await s.submit_move(interaction, s.players[0], "defense")
        await asyncio.sleep(0)
        assert s.moves[B] == "stamina"
        resolve.assert_awaited_once_with(expected_round=1)


@pytest.mark.asyncio
async def test_reactive_boss_timeout_forfeits_only_human():
    from cogs.battle.session import _InChannelControlPanel
    s = make_boss()
    v = _InChannelControlPanel(s)
    s._current_view = v
    s.moves = {A: None, B: None}
    boss_hp = s.hp[B]
    with patch.object(s, "_end_battle", AsyncMock()), patch.object(s, "_send_battle_notice", AsyncMock()):
        await v.on_timeout()
    assert s.hp[A] == 0 and s.hp[B] == boss_hp
    assert s.corruption_forfeit


@pytest.mark.parametrize("round_no, stamina, stability, energy, expected", [
    (5, 5, 80, 50, True),
    (5, 5.01, 80, 50, False),
    (5, 8, 25, 50, True),
    (5, 8, 26, 50, False),
    (10, 8, 80, 50, False),
    (11, 8, 80, 50, True),
    (12, 8, 80, 49, False),
])
def test_urgent_and_post_round10_fallen_knight(round_no, stamina, stability, energy, expected):
    s = make_boss()
    s.round = round_no
    mgr = s.skills_manager
    st = mgr._state_for(B)
    st.bit_beast_energy = energy
    st.last_charged_turn = round_no
    s.stamina_manager.stamina[B] = stamina
    s.stability_manager.stability[B] = stability
    s.moves = {A: "attack", B: "attack"}
    before = s.ability.counters.get((B, azeroth.CONQUEST_COUNTER), 0)
    mgr.begin_round([])
    expected_cost = 50 if expected else (25 if round_no > 10 and energy >= 25 else 0)
    assert st.bit_beast_energy == energy - expected_cost
    expected_stacks = (6 if expected else 0) + (10 if round_no > 10 else 0)
    assert s.ability.counters.get((B, azeroth.CONQUEST_COUNTER), 0) == min(10, before + expected_stacks)
    if expected:
        assert s.stamina_manager.stamina[B] == min(stamina + 10, s.stamina_manager.cap_for(B))
        assert s.stability_manager.stability[B] == min(stability + 60, s.stability_manager.max[B])


@pytest.mark.asyncio
async def test_emergency_recovery_makes_scripted_attack_affordable():
    s = make_boss()
    s.round = 8
    sm = s.stamina_manager
    mgr = s.skills_manager
    st = mgr._state_for(B)
    st.bit_beast_energy = 50
    st.last_charged_turn = s.round
    sm.stamina[B] = .5
    s.moves = {A: "attack", B: None}
    assert not sm.can_afford(B, "attack")
    await s._prime_npc_move()
    assert s.moves[B] == "attack"
    mgr.begin_round([])
    assert sm.can_afford(B, "attack")


@pytest.mark.asyncio
async def test_opening_bit_beast_skill_uses_actual_player_move():
    s = make_boss()
    mgr = s.skills_manager
    s.moves = {A: "attack", B: "attack"}
    mgr.begin_round([])
    assert mgr.effect(B, "azeroth_authority")
    assert s.ability.counters[(B, azeroth.CONQUEST_COUNTER)] == 10
    assert mgr.get_bit_beast_energy(B) == 12


@pytest.mark.asyncio
async def test_fallen_empire_scene_art_uses_refreshable_attachment_urls():
    # Each approved original attachment is reused without an expiring signature.
    approved = (
        "https://cdn.discordapp.com/attachments/1520321120123748432/1586794083060293683/15a53a2abd084ae5b8b1751a86e1846b.jpg",
        "https://cdn.discordapp.com/attachments/1520321120123748432/1586794091302359200/3806b2512197244d61631641f2acfee8.jpg",
        "https://cdn.discordapp.com/attachments/1520321120123748432/1586794097111474307/44680ba32734b9e59ecd0d980d3b15b3.jpg",
    )
    owner = SimpleNamespace(id=1001)
    for stage in range(4):
        view = F.FallenEmpireView(SimpleNamespace(), owner, {}, stage=stage)
        assert view.embed().image.url == approved[min(stage, 2)]
        assert "?" not in view.embed().image.url


@pytest.mark.asyncio
async def test_story_scene_transitions_owner_only_and_repeat_skip():
    p = {}
    E.grant_vote(p)
    owner = SimpleNamespace(id=1001)
    cog = SimpleNamespace()
    v = F.FallenEmpireView(cog, owner, p)
    assert v.children[0].label == "Enter the Empire"
    assert v.embed().image.url == F.SCENES[0][2]
    outsider = SimpleNamespace(user=SimpleNamespace(id=1002),
                               response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    await v.advance(outsider)
    outsider.response.send_message.assert_awaited_once()
    outsider.response.edit_message.assert_not_awaited()
    owner_interaction = SimpleNamespace(user=owner,
                        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()))
    await v.advance(owner_interaction)
    v2 = owner_interaction.response.edit_message.call_args.kwargs["view"]
    assert v2.children[0].label == "Explore Further"
    await v2.advance(owner_interaction)
    v3 = owner_interaction.response.edit_message.call_args.kwargs["view"]
    assert v3.children[0].label == "Challenge Veyrath"
    assert E.passes(p) == 2 and E.free_available(p)  # story navigation never spends
    assert "FREE" in next(f.value for f in v3.embed().fields if f.name == "Entry and reward")
    assert E.reserve(p, "battle") == "free"
    E.settle(p, "battle", "win")
    repeat = F.FallenEmpireView(cog, owner, p)
    assert repeat.stage == 3
    assert "FREE" not in next(f.value for f in repeat.embed().fields if f.name == "Entry and reward")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["win", "loss", "abort", "create_error"])
@pytest.mark.parametrize("free", [True, False])
async def test_encounter_entry_and_outcome_real_profile_ledger(monkeypatch, outcome, free):
    p = {} if free else {E.KEY: {"story_seen": True, "passes": 2, "clones": 0}}
    owner = SimpleNamespace(id=int(A))
    battle = SimpleNamespace(active_battles={}, pending_picks=set())
    cog = SimpleNamespace(bot=SimpleNamespace(get_cog=lambda _: battle), _active=set())
    cog.release = lambda uid: cog._active.discard(uid)
    session = SimpleNamespace(finished=False, winner_id=None, technical_abort=False, corruption_forfeit=False,
                              corruption_settled=SimpleNamespace(wait=AsyncMock()), panel_msg=None)
    async def run():
        assert E.passes(p) == (0 if free else 1)
        assert not E.free_available(p)
        if outcome == "abort":
            session.technical_abort = True
            session.finished = True
        else:
            session.finished = True
            session.winner_id = int(A) if outcome == "win" else F.BOSS_ID
    session.run = run
    async def mutate(uid, fn, **kwargs):
        return fn(p)
    async def read(uid):
        return copy.deepcopy(p)
    from cogs.story import story_cog, unknown
    from cogs.avatar import avatar_skills
    monkeypatch.setattr(F, "get_user", read)
    monkeypatch.setattr(F, "mutate_user", mutate)
    monkeypatch.setattr(story_cog, "player_blade", AsyncMock(return_value=(get_beyblade("Victory Valkyrie"), None)))
    monkeypatch.setattr(avatar_skills, "end_match_for", AsyncMock())
    avatar_engine.load()
    if outcome == "create_error":
        monkeypatch.setattr(BattleSession, "create", AsyncMock(side_effect=RuntimeError("fixture")))
    else:
        monkeypatch.setattr(BattleSession, "create", AsyncMock(return_value=session))
    interaction = SimpleNamespace(user=owner, channel=SimpleNamespace(send=AsyncMock()),
                       response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
    await F.run_encounter(cog, interaction)
    assert E.passes(p) == (0 if free else (2 if outcome in ("abort", "create_error") else 1))
    assert E.clones(p) == (1 if outcome == "win" else 0)
    assert E.free_available(p) == (free and outcome in ("abort", "create_error"))
    if free and outcome != "create_error":
        assert "first Azeroth challenge is free" in interaction.followup.send.await_args_list[0].args[0]
        result = interaction.channel.send.await_args_list[0].args[0]
        if outcome == "abort":
            assert "free challenge was restored" in result
        else:
            assert "`/vote`" in result
            # The next challenge is blocked before a session can be created.
            interaction.followup.send.reset_mock()
            BattleSession.create.reset_mock()
            await F.run_encounter(cog, interaction)
            BattleSession.create.assert_not_awaited()
            assert "/vote" in interaction.followup.send.await_args.args[0]
            assert E.clones(p) == (1 if outcome == "win" else 0)
    assert not battle.pending_picks and not battle.active_battles and not cog._active


@pytest.mark.asyncio
async def test_timeout_after_human_locked_resolves_reaction_not_npc_forfeit():
    from cogs.battle.session import _InChannelControlPanel
    s = make_boss()
    v = _InChannelControlPanel(s)
    s._current_view = v
    s.moves = {A: "defense", B: None}
    with patch.object(s, "_resolve_round_inner", AsyncMock()) as resolve, patch.object(s, "_end_battle", AsyncMock()) as end:
        await v.on_timeout()
    assert s.moves[B] == "stamina"
    resolve.assert_awaited_once()
    end.assert_not_awaited()
    assert not s.corruption_forfeit
