"""Galactic Astral's encounter-local pressure policy on the live battle engine."""
import random
from unittest.mock import AsyncMock, patch

import pytest

from cogs.battle.session import BattleSession
from cogs.core.constants import MOVE_ATTACK, MOVE_CHARGE, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
from cogs.story import story_ai
from test_galactic_mastery_special import make_session


@pytest.mark.asyncio
async def test_defense_dominant_iq_scores_cannot_stall_astral(monkeypatch, tmp_path):
    s, store = await make_session(monkeypatch, tmp_path, npc=True, trial=True)
    p, n = "55", "9017"
    try:
        ctrl = s.npc_controller
        assert ctrl.iq == 5 and ctrl.decision_difficulty == "nightmare"
        # Reproduce the reported evaluation even if the seed/model changes.
        values = {MOVE_DEFENSE: 100, MOVE_STAMINA: 90, MOVE_ATTACK: 2, MOVE_CHARGE: 1}
        with patch.object(story_ai.ai, "choose_move", return_value=(MOVE_DEFENSE, values)):
            for gauge, expected in [(0, MOVE_ATTACK), (100, MOVE_CHARGE), (150, MOVE_SPECIAL)]:
                s.stamina_manager.gauge[n] = gauge
                s.stamina_manager.stamina[n] = s.stamina_manager.cap_for(n)
                for human_move in [MOVE_DEFENSE, MOVE_ATTACK, MOVE_STAMINA]:
                    s.moves = {p: human_move, n: None}
                    await s._prime_npc_move()
                    assert s.moves[n] == expected
                    assert expected in story_ai.legal_moves(s, n)
            # Preserve the loaded meteor while immune, then fire immediately.
            s.status.set_invulnerable(p, 1)
            s.moves[n] = None
            await s._prime_npc_move()
            assert s.moves[n] == MOVE_STAMINA
            s.status.decrement_invulnerable(p)
            s.moves[n] = None
            await s._prime_npc_move()
            assert s.moves[n] == MOVE_SPECIAL
            # A charged but unaffordable special must not self-KO.
            s.stamina_manager.stamina[n] = .1
            s.moves[n] = None
            await s._prime_npc_move()
            assert s.moves[n] == MOVE_STAMINA
            # Recover stability instead of attacking oneself off the ring.
            s.stamina_manager.gauge[n] = 0
            s.stamina_manager.stamina[n] = s.stamina_manager.cap_for(n)
            s.stability_manager.stability[n] = 1
            monkeypatch.setattr(s.stability_manager, "is_effects_active", lambda *a: True)
            s.moves[n] = None
            await s._prime_npc_move()
            assert s.moves[n] == MOVE_STAMINA
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("human_move", [MOVE_DEFENSE, MOVE_STAMINA, MOVE_ATTACK])
async def test_actual_rounds_pressure_and_meteor(monkeypatch, tmp_path, human_move):
    s, store = await make_session(monkeypatch, tmp_path, npc=True, trial=True)
    p, n = "55", "9017"
    try:
        ctrl = s.npc_controller
        ctrl.rng = random.Random(7)
        monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
        # Long enough to watch gauge build and be spent, not an instant KO.
        s.hp[p] = s.max_hp_per_player[p] = 20000
        s.hp[n] = s.max_hp_per_player[n] = 20000
        s.moves = {p: None, n: None}
        choices = []
        for _ in range(10):
            if s.finished:
                break
            await s._prime_npc_move()
            choice = s.moves[n]
            assert choice in story_ai.legal_moves(s, n)
            choices.append(choice)
            s.moves[p] = human_move
            s.stamina_manager.stamina[p] = s.stamina_manager.cap_for(p)
            await s._resolve_round()
        assert MOVE_DEFENSE not in choices
        assert MOVE_CHARGE in choices and MOVE_SPECIAL in choices
        assert sum(m in (MOVE_ATTACK, MOVE_CHARGE, MOVE_SPECIAL) for m in choices) > len(choices) / 2
    finally:
        store.close()
