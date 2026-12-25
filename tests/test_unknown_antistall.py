"""Regression coverage for Unknown-only anti-stall and IQ 6 Pro."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.battle import unknown_rules as U, purification
from cogs.battle.boss import boss_ai
from cogs.battle.session import BattleSession
from cogs.core.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
from cogs.story import unknown, story_ai
from cogs.story.story_match import NPCFighter
from utils import database as DB
from utils.userstore import UserStore


async def make_session(monkeypatch, tmp_path, phase, source_name="Dranzer V2", *, trial=False):
    store = UserStore(str(tmp_path / "anti.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    profile = DB._default_profile("55")
    profile.update(inventory=[source_name], active_beyblade=source_name)
    store.put_one("55", profile)
    source = DB.get_beyblade(source_name)
    boss, gain = (DB.get_beyblade("Void Longinus"), 0) if trial else unknown.original_bey(phase, source)
    npc = NPCFighter(9017, boss["name"])
    cls = story_ai.LeagueOpponent if trial else story_ai.UnknownOpponent
    ctrl = cls(npc, boss, difficulty="nightmare", level=100, hp_gain=gain)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False)
    session = await BattleSession.create(
        bot=SimpleNamespace(dispatch=lambda *a: None),
        channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc,
        blade1=source, blade2=boss, npc_controller=ctrl,
        payout=False, avatars_enabled=False)
    return session, store


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [1, 2])
async def test_turn_11_seals_hp_but_not_stamina_or_unknown_healing(monkeypatch, tmp_path, phase):
    s, store = await make_session(monkeypatch, tmp_path, phase)
    pk, nk = "55", "9017"
    try:
        for turn in (10, 11, 25):
            s.round = turn
            locked = turn > 10
            assert U.healing_locked(s, pk) == locked
            assert not U.healing_locked(s, nk)
            s.hp[pk] = 500
            s.ability._heal(pk, 100, [], "Test heal")
            assert s.hp[pk] == (500 if locked else 600)
            s.ability.pending_lifesteal_hits[pk] = [(100, 50)]
            s.ability.commit_lifesteal(pk, 100, [])
            assert s.hp[pk] == (500 if locked else 650)
            s.original_generation.heal(pk, 25, [], "Avatar/Bit Beast heal")
            assert s.hp[pk] == (500 if locked else 675)
            before = s.hp[pk]
            s.stamina_manager.stamina[pk] = 1.0
            s.stamina_manager.apply_stamina_action(pk, s.hp, s.type_mods[pk],
                max_hp=s.max_hp_per_player[pk], gimmicks=s.type_gimmicks,
                no_hp_heal=U.stamina_heal_blocked(s, pk),
                heal_block_reason=U.stamina_heal_block_reason(s, pk))
            assert (s.hp[pk] == before) == locked
            assert s.stamina_manager.stamina[pk] > 1.0
            s.hp[nk] = s.max_hp_per_player[nk] - 500
            before = s.hp[nk]
            U.special_cast(s, nk, pk, [])
            assert s.hp[nk] == before + 299
            # The old three-turn Stamina-only lock refreshes separately; clear
            # it here to isolate the permanent turn-11 rule in the next loop.
            s._unknown_stamina_heal_until.clear()
        assert purification.heal_amount(s, pk, 90) == 0
        # Both generic DSL resurrection and Dranzer V2's native rebirth are
        # HP restoration, not lethal-damage prevention; neither bypasses it.
        s.ability.revive_pool[pk] = 100
        s.hp[pk] = 10
        assert not s.ability._check_revive(pk, s.blades[pk], 20)
        assert s.hp[pk] == 10
        s.hp[pk] = 0
        s.ability.dranzer.after_incoming(pk, [])
        assert s.hp[pk] == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_preliminary_trial_healing_unaffected(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, 1, trial=True)
    try:
        s.round = 50
        assert purification.heal_amount(s, "55", 100) == 100
        assert not U.stamina_heal_blocked(s, "55")
        s.hp["55"] = 0
        s.ability.dranzer.after_incoming("55", [])
        assert s.hp["55"] > 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_prime_whisper_awakening_stats_without_healing_after_cutoff(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, 1, "Prime Whisper")
    try:
        s.round = 11
        s.hp["55"] = int(s.max_hp_per_player["55"] * .30)
        before = s.hp["55"]
        s.channel = None  # headless awakening path; no Discord prompt needed
        await s._check_corruption_intercept([])
        assert s.hp["55"] == before
        assert s.status.get_buff_bonus("55", "attack") >= 100
    finally:
        store.close()


@pytest.mark.asyncio
async def test_live_round_transition_and_pro_projection(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, 1)
    pk,nk = "55","9017"
    try:
        assert s.npc_controller.iq == 6 and s.npc_controller.iq_label == "Grandmaster Pro"
        assert s.npc_controller.guards_stability
        s.round = 11
        s.hp[pk] = 500
        s.hp[nk] = s.max_hp_per_player[nk]-500
        player = story_ai.project(s, pk, nk)
        npc = story_ai.project(s, nk, pk)
        assert player.hp_heal_locked and player.clone().hp_heal_locked
        assert not npc.hp_heal_locked and npc.special_damage == 280
        # Native Dranzer passive copy must not try to substitute its Special
        # formula in the AI simulation (that raised KeyError previously).
        projected = boss_ai.resolve(npc.clone(), player.clone(), MOVE_SPECIAL, MOVE_STAMINA, simulate=True)
        assert projected["heal_b"] == 0
        assert projected["heal_a"] == 299
        assert projected["dmg_to_b"] > 0

        # Strongest truly legal safe move wins, not the sampled lower-ranked
        # move or an unavailable Special/Defense.
        s.stamina_manager.stamina[nk] = s.stamina_manager.cap_for(nk)
        s.stamina_manager.gauge[nk] = 0
        s.defense_locked_turns[nk] = 1
        with patch.object(s.stability_manager, "is_effects_active", return_value=True):
            s.stability_manager.stability[nk] = 100
            values={MOVE_SPECIAL:99, MOVE_DEFENSE:80, MOVE_ATTACK:5, MOVE_CHARGE:2, MOVE_STAMINA:1}
            assert s.npc_controller.select_move(s,pk,MOVE_STAMINA,values) == MOVE_ATTACK
            s.stability_manager.stability[nk] = 1
            assert s.npc_controller.select_move(s,pk,MOVE_ATTACK,values) == MOVE_CHARGE
        # Verify actual controller calls the IQ 6 search and observes the
        # previous move rather than the player's current hidden choice.
        s.stability_manager.stability[nk] = 100
        s.moves={pk:MOVE_STAMINA,nk:None}
        s.last_moves={pk:MOVE_DEFENSE}
        with patch.object(boss_ai,"choose_move",return_value=(MOVE_STAMINA,values)) as choose:
            assert await s.npc_controller.choose(s) == MOVE_ATTACK
            assert choose.call_args.kwargs["difficulty"] == "grandmaster"
            assert s.npc_controller.model.history[-1] == MOVE_DEFENSE

        # Run a real normal round through the existing BattleSession resolver.
        monkeypatch.setattr(BattleSession,"_battle_card_file",AsyncMock(return_value=None))
        s.npc_controller.choose=AsyncMock(return_value=MOVE_STAMINA)
        s.moves={pk:MOVE_STAMINA,nk:MOVE_STAMINA}
        s.hp[pk]=500
        s.stamina_manager.stamina[pk]=1
        await s._resolve_round()
        assert s.round == 12 and not s.finished
        assert s.hp[pk] == 500 and s.stamina_manager.stamina[pk] > 1
    finally:
        store.close()


def test_pro_model_learns_transitions():
    fighter=boss_ai.Fighter("opponent",500,1000,100,100,100)
    history=[MOVE_DEFENSE,MOVE_ATTACK,MOVE_DEFENSE,MOVE_ATTACK,MOVE_DEFENSE]
    normal=boss_ai.OpponentModel(history=history)
    pro=story_ai.UnknownProModel(history=history)
    assert pro.predict(fighter)[MOVE_ATTACK] > normal.predict(fighter)[MOVE_ATTACK]



@pytest.mark.asyncio
async def test_pro_runs_real_grandmaster_search_with_copied_native_kit(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, 2, "Dranzer G")
    pk, nk = "55", "9017"
    try:
        s.round = 11
        s.moves = {pk: None, nk: None}
        s.last_moves = {pk: MOVE_DEFENSE}
        s.npc_controller.model.history = [MOVE_DEFENSE, MOVE_STAMINA] * 3
        s.stamina_manager.gauge[nk] = 100
        s.stamina_manager.stamina[nk] = s.stamina_manager.cap_for(nk)
        real = boss_ai.choose_move
        result = []
        def choose(*args, **kwargs):
            answer = real(*args, **kwargs)
            result.append(answer)
            return answer
        with patch.object(boss_ai, "choose_move", side_effect=choose):
            move = await s.npc_controller.choose(s)
        assert result and result[0][1], "Grandmaster search must complete, not fall back after an exception"
        assert move in story_ai.legal_moves(s, nk)
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [1, 2])
async def test_siphon_uses_round_boundary_and_exact_stamina(monkeypatch, tmp_path, phase):
    s, store = await make_session(monkeypatch, tmp_path, phase, "Victory Valkyrie")
    pk, nk = "55", "9017"
    sm = s.stamina_manager
    try:
        sm.max_stamina[nk] = 15.0
        for turn in (1, 2, 3, 4, 5, 6, 9):
            s.round = turn
            sm.stamina[pk], sm.stamina[nk] = 10.0, 5.0
            logs = []
            U.end_round_siphon(s, nk, pk, logs)
            U.end_round_siphon(s, nk, pk, logs)  # duplicate dispatch cannot double-steal
            expected = 3 if turn % 3 == 0 else 0
            assert (sm.stamina[pk], sm.stamina[nk]) == (10 - expected, 5 + expected)
            assert len(logs) == bool(expected)
        s.round = 12
        sm.stamina[pk], sm.stamina[nk] = 1.25, 14.5
        U.end_round_siphon(s, nk, pk, [])
        assert (sm.stamina[pk], sm.stamina[nk]) == (0, 15)
        s.round = 15
        sm.stamina[pk], sm.stamina[nk] = 5, 15
        U.end_round_siphon(s, nk, pk, [])
        assert (sm.stamina[pk], sm.stamina[nk]) == (2, 15)
        s.round = 18
        sm.stamina[pk], sm.stamina[nk] = 5, 0
        U.end_round_siphon(s, nk, pk, [])
        assert (sm.stamina[pk], sm.stamina[nk]) == (5, 0)
        s.round = 21
        sm.stamina[nk] = 5
        s.hp[nk] = 0
        U.end_round_siphon(s, nk, pk, [])
        assert (sm.stamina[pk], sm.stamina[nk]) == (5, 5)
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [1, 2])
async def test_siphon_can_end_live_normal_battle_by_spin_finish(monkeypatch, tmp_path, phase):
    s, store = await make_session(monkeypatch, tmp_path, phase, "Victory Valkyrie")
    pk, nk = "55", "9017"
    try:
        monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
        s.round = 3
        s.stamina_manager.stamina[pk] = 2
        s.stamina_manager.max_stamina[pk] = 2
        s.stamina_manager.stamina[nk] = 5
        s.moves = {pk: MOVE_CHARGE, nk: MOVE_CHARGE}
        await s._resolve_round()
        assert s.finished and s.winner_id == 9017
        assert s.finish_for(pk) == "survival"
        assert s.stamina_manager.stamina[pk] == 0
        assert s._unknown_siphon_turn == 3
        sent = " ".join(str(c.kwargs["embed"].to_dict()) for c in s.channel.send.call_args_list
                        if c.kwargs.get("embed"))
        assert U.SIPHON_NAME in sent
    finally:
        store.close()


@pytest.mark.asyncio
async def test_iq6_models_siphon_but_trials_do_not(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, 1, "Victory Valkyrie")
    pk, nk = "55", "9017"
    try:
        s.round = 3
        s.stamina_manager.stamina[pk] = 8
        s.stamina_manager.stamina[nk] = 5
        npc = story_ai.project(s, nk, pk)
        player = story_ai.project(s, pk, nk)
        baseline_n, baseline_p = npc.clone(), player.clone()
        # Isolate the siphon from ordinary charge/regeneration.
        with patch.object(U, "siphon_values", side_effect=lambda turn, own, enemy, cap: (own, enemy, 0, 0)):
            boss_ai.resolve(baseline_n, baseline_p, MOVE_CHARGE, MOVE_CHARGE, simulate=True)
        n, p = npc.clone(), player.clone()
        boss_ai.resolve(n, p, MOVE_CHARGE, MOVE_CHARGE, simulate=True)
        assert p.sp == pytest.approx(baseline_p.sp - 3, abs=.01)
        assert n.sp == pytest.approx(min(n.sp_max, baseline_n.sp + 3), abs=.01)
        # A preliminary trial is a normal opponent, not the siphoning boss.
        s.blades[nk] = DB.get_beyblade("Void Longinus")
        s.stamina_manager.stamina[nk] = 5
        s.stamina_manager.stamina[pk] = 8
        logs = []
        U.end_round_siphon(s, nk, pk, logs)
        assert not logs and s.stamina_manager.stamina[pk] == 8
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [1, 2])
async def test_unknown_true_special_and_defense_break(monkeypatch, tmp_path, phase):
    s, store = await make_session(monkeypatch, tmp_path, phase, "Victory Valkyrie")
    pk, nk = "55", "9017"
    try:
        s.round = 4
        s.blades[nk]["abilities"] = []
        s.status.set_invulnerable(pk, 5)
        s.status.shield_hp[pk] = 1000
        s.hp[nk] = s.max_hp_per_player[nk] - 500
        s.moves = {nk: MOVE_SPECIAL, pk: MOVE_DEFENSE}
        original_def = purification.effective_stats(s, pk)["defense"]
        assert s.blades[nk]["special_move"]["true_damage"]
        before_player = story_ai.project(s, pk, nk)
        before_boss = story_ai.project(s, nk, pk)
        assert before_boss.special_true_damage
        assert not before_player.special_true_damage
        simulated_boss, simulated_player = before_boss.clone(), before_player.clone()
        report = boss_ai.resolve(simulated_boss, simulated_player, MOVE_SPECIAL, MOVE_DEFENSE, simulate=True)
        assert report["dmg_to_b"] > 0
        assert simulated_player.eff_defense == pytest.approx(before_player.eff_defense * .5)
        assert simulated_player.unknown_defense_break_until == 7
        assert U.defense_break_until(s, pk) == 0
        damage, _, _, logs = s.attack_manager.resolve_pair(
            nk, pk, MOVE_SPECIAL, MOVE_DEFENSE, s.blades[nk], s.blades[pk],
            purification.effective_stats(s, nk), purification.effective_stats(s, pk))
        assert damage > 0
        assert s.status.get_shield(pk) == 1000
        assert any("50%" in line and "DEF" in line for line in logs)
        assert s.hp[nk] == s.max_hp_per_player[nk] - 201
        assert U.defense_break_until(s, pk) == 7
        for turn in (5, 6, 7, 8):
            s.round = turn
            factor = .5 if turn < 8 else 1
            assert purification.effective_stats(s, pk)["defense"] == pytest.approx(original_def * factor)
            projected = story_ai.project(s, pk, nk)
            assert projected.eff_defense == pytest.approx(original_def * factor)
        # Recast refreshes rather than stacking.
        s.round = 8
        U.special_cast(s, nk, pk, [])
        s.round = 9
        U.special_cast(s, nk, pk, [])
        assert U.defense_break_until(s, pk) == 12
        assert purification.effective_stats(s, pk)["defense"] == pytest.approx(original_def * .5)
        assert U.defense_break_factor(s, nk) == 1
    finally:
        store.close()
