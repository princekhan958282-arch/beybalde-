"""Use real AbilityEngine and BattleSession to verify both winter Bey kits."""
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.battle.session import BattleSession
from cogs.core.constants import MOVE_ATTACK, MOVE_SPECIAL, MOVE_STAMINA
from cogs.story import unknown
from cogs.story.story_ai import LeagueOpponent
from cogs.story.story_match import NPCFighter
from utils import database as DB
from utils.userstore import UserStore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,counter,atk_pct,flat,pierce,recoil,attack_cost,special_cost,burn",
    [
        ("Soar Phoenix", "ember_stack", 12, 60, 35, 110, 0, 0, 140),
        ("Beat Tyranno", "apex_stack", 15, 70, 40, 120, 4, 12, 0),
    ],
)
@pytest.mark.parametrize("copied", [False, True])
async def test_winter_kit_real_engine_and_unknown_copy(
        monkeypatch, tmp_path, name, counter, atk_pct, flat, pierce,
        recoil, attack_cost, special_cost, burn, copied):
    monkeypatch.setattr(random, "random", lambda: 1.0)
    store = UserStore(str(tmp_path / "winter.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    source = DB.get_beyblade(name)
    assert source["ability"] == source["abilities"][0]
    assert source["special_move"]["total_damage"] == 180
    profile = DB._default_profile("55")
    profile["inventory"] = [name]
    profile["active_beyblade"] = name
    store.put_one("55", profile)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False)
    npc = NPCFighter(9017, "Unknown" if copied else "Opponent")
    neutral = DB.get_beyblade("Victory Valkyrie")
    neutral["abilities"] = []
    neutral.pop("ability", None)
    opponent, gain = unknown.original_bey(1, source) if copied else (neutral, 0)
    try:
        s = await BattleSession.create(
            bot=SimpleNamespace(dispatch=lambda *a: None),
            channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc,
            blade1=source, blade2=opponent,
            npc_controller=LeagueOpponent(npc, opponent, difficulty="nightmare", level=100, hp_gain=gain),
            payout=False, avatars_enabled=False)
        actor, target = ("9017", "55") if copied else ("55", "9017")
        blade, enemy = s.blades[actor], s.blades[target]
        eng = s.ability
        s.defer_landed_hit_effects = True
        s.moves = {actor: MOVE_ATTACK, target: MOVE_STAMINA}
        s.stamina_manager.stamina[actor] = 10.0

        def attack(actual):
            damage, _, logs = eng.apply(actor, target, blade, enemy, MOVE_ATTACK, "win", 100, 0)
            assert damage > 0
            # The ability must not credit a hit until HP damage is committed.
            eng.commit_landed_effects(actor, actual, logs)
            return logs

        # A dodged hit grants neither stack, stat buff nor self-resource cost.
        attack(0)
        assert eng.counters.get((actor, counter), 0) == 0
        assert s.status.get_buff_bonus(actor, "attack") == 0
        assert s.stamina_manager.stamina[actor] == 10.0
        expected_stamina = 10.0
        expected_buff = round(blade["stats"]["attack"] * atk_pct / 100)
        for idx in range(4):
            s.round = idx + 1
            s.ability.damage_filter._step1_tick(actor, [])
            s.damage_status_round = s.round
            attack(50)
            expected_stamina = round(expected_stamina * (1-attack_cost/100), 2)
            assert eng.counters[(actor, counter)] == min(idx+1, 3)
            assert s.status.get_buff_bonus(actor, "attack") == expected_buff
            assert s.stamina_manager.stamina[actor] == expected_stamina
        # The nonstacking ATK buff lasts both full following turns.
        for _ in range(2):
            s.status.tick_buffs(actor, [])
            assert s.status.get_buff_bonus(actor, "attack") == expected_buff
        s.status.tick_buffs(actor, [])
        assert s.status.get_buff_bonus(actor, "attack") == 0

        # Each stack is consumed once, on the last hit, with no invented
        # 290/320 extra Attack damage or change to the source's base Special.
        s.moves = {actor: MOVE_SPECIAL, target: MOVE_STAMINA}
        before_hp = s.hp[actor]
        hits = blade["special_move"]["hits"]
        final_logs = []
        with patch.object(s.type_gimmicks, "mitigate", wraps=s.type_gimmicks.mitigate) as mitigation:
            for hit in range(hits):
                _, _, logs = eng.apply(actor, target, blade, enemy, MOVE_SPECIAL, "win", 60, 0,
                    is_first_hit=(hit == 0), is_last_hit=(hit == hits-1))
                final_logs.extend(logs)
                expected_pierce = pierce if hit == hits-1 and not copied else 0
                assert mitigation.call_args.kwargs["pierce_pct"] == expected_pierce
                assert eng.counters[(actor, counter)] == (0 if hit == hits-1 else 3)
        assert any(f"+{flat*3} damage" in line for line in final_logs)

        if copied:
            # The stack-based ability is copied and spendable, but the
            # source's signature-Special burn/recoil/stamina cost is not.
            assert blade["name"] == "Unknown"
            assert blade["special_move"]["name"] == "Abyssal Restoration"
            assert s.hp[actor] == before_hp
            assert s.status.burn_stacks.get(target, 0) == 0
            assert s.status.get_buff_bonus(target, "attack") == 0
        else:
            assert s.hp[actor] == before_hp - recoil
            expected_stamina = round(expected_stamina * (1-special_cost/100), 2)
            if burn:
                assert s.status.burn_dmg[target] == burn
                assert s.status.burn_duration[target] == 2
            else:
                loss = round(enemy["stats"]["attack"] * .20)
                assert s.status.get_buff_bonus(target, "attack") == -loss
                s.status.tick_buffs(target, [])
                assert s.status.get_buff_bonus(target, "attack") == -loss
                s.status.tick_buffs(target, [])
                assert s.status.get_buff_bonus(target, "attack") == 0
        assert s.stamina_manager.stamina[actor] == expected_stamina
    finally:
        store.close()
