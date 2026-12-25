"""High-IQ anti-stall policy tests, including real Story session projection."""
from unittest.mock import patch

import pytest

from cogs.battle.boss import boss_ai
from cogs.core.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
from cogs.story import story_ai
from test_unknown_antistall import make_session


@pytest.mark.parametrize("tier", ["nightmare", "grandmaster"])
@pytest.mark.parametrize("history,expected,streak", [
    ([MOVE_STAMINA] * 5, MOVE_ATTACK, 0),
    ([MOVE_DEFENSE] * 5, MOVE_CHARGE, 0),
    ([MOVE_DEFENSE] * 5, MOVE_ATTACK, 2),
    ([MOVE_STAMINA, MOVE_DEFENSE] * 3, MOVE_ATTACK, 0),
    ([MOVE_DEFENSE, MOVE_STAMINA] * 3, MOVE_CHARGE, 0),
])
def test_high_iq_reacts_to_stall_patterns(tier, history, expected, streak):
    import random
    model = boss_ai.OpponentModel()
    for move in history:
        model.observe(move)
    npc = boss_ai.Fighter("npc", 1500, 1500, 200, 160, 100,
                          sp=12, gauge=20, level=100, bey_type="Attack",
                          defense_break_streak=streak)
    player = boss_ai.Fighter("player", 1500, 1500, 180, 180, 140,
                             sp=12, gauge=20, level=100, bey_type="Defense")
    before = (list(model.history), dict(model.counts), npc.hp, npc.sp, player.hp, player.sp)
    move, values = boss_ai.choose_move(npc, player, model, difficulty=tier, rng=random.Random(4))
    assert move == expected and values
    assert before == (model.history, model.counts, npc.hp, npc.sp, player.hp, player.sp)
    # Once the Special is actually available, the normal spending rule remains.
    npc.gauge = 150
    assert boss_ai.choose_move(npc, player, model, difficulty=tier)[0] == MOVE_SPECIAL


def test_stall_reader_changes_with_public_history_and_respects_defense_locks():
    from dataclasses import replace
    p = boss_ai.Fighter("player", 1500, 1500, 180, 180, 140, sp=12, gauge=20)
    baseline = boss_ai.OpponentModel(history=[MOVE_STAMINA, MOVE_DEFENSE] * 3)
    model = replace(baseline, stall_read=.85)
    assert model.is_stalling()
    assert model.predict(p)[MOVE_STAMINA] > .85
    assert baseline.stall_prediction(p) == {}  # lower tiers keep old predictor
    # The second ply predicts the next turn of the alternating sequence.
    future = model.after_prediction(MOVE_STAMINA)
    assert future.predict(p)[MOVE_DEFENSE] > .85
    assert model.history == baseline.history
    p.defense_lock_turns = 1
    assert MOVE_DEFENSE not in future.predict(p)
    assert p.clone().defense_lock_turns == 1
    model.observe(MOVE_ATTACK)
    assert not model.is_stalling()  # don't keep punishing an abandoned pattern
    assert model.stall_prediction(p) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("trial", [True, False])
async def test_high_iq_live_projection_respects_locks_and_human_move_is_blind(monkeypatch, tmp_path, trial):
    s, store = await make_session(monkeypatch, tmp_path, 1, "Victory Valkyrie", trial=trial)
    pk, nk = "55", "9017"
    try:
        s.round = 7
        ctrl = s.npc_controller
        assert ctrl.iq in (5, 6)
        ctrl.model.history = [MOVE_DEFENSE, MOVE_STAMINA] * 3
        ctrl._last_seen_round = s.round
        s.defense_locked_turns[pk] = 1
        s.defense_locked_turns[nk] = 1
        s.atk_vs_def_streak[nk, pk] = 2
        s.stamina_manager.stamina[nk] = s.stamina_manager.cap_for(nk)
        s.moves = {pk: MOVE_ATTACK, nk: None}
        calls = []
        real = boss_ai.choose_move
        def record(me, foe, model, **kw):
            calls.append((me, foe))
            return real(me, foe, model, **kw)
        with patch.object(boss_ai, "choose_move", side_effect=record):
            first = await ctrl.choose(s)
            s.moves[pk] = MOVE_STAMINA
            second = await ctrl.choose(s)
        assert len(calls) == 2 and first == second
        assert first in story_ai.legal_moves(s, nk) and first != MOVE_DEFENSE
        me, foe = calls[0]
        assert me.defense_break_streak == 2
        assert MOVE_DEFENSE not in me.legal_moves() and MOVE_DEFENSE not in foe.legal_moves()
    finally:
        store.close()


@pytest.mark.parametrize("tier", ["nightmare", "grandmaster"])
def test_stall_response_never_invents_unaffordable_attack(tier):
    npc = boss_ai.Fighter("npc", 100, 1000, 200, 160, 100, sp=.1, gauge=0)
    player = boss_ai.Fighter("player", 1500, 1500, 180, 180, 140, sp=12, gauge=20)
    model = boss_ai.OpponentModel(history=[MOVE_STAMINA] * 5)
    move, values = boss_ai.choose_move(npc, player, model, difficulty=tier)
    assert move == MOVE_STAMINA and list(values) == [MOVE_STAMINA]
