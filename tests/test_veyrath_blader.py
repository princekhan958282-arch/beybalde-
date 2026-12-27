"""Permanent Veyrath gameplay and hidden paired costs through real battle paths."""
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.avatar.avatar_engine import avatar_engine, AvatarBonuses
from cogs.avatar.avatar_utils import build_avatar_embed, is_bit_beast
from cogs.battle import azeroth, veyrath
from cogs.battle.avatar_combat import absorb_incoming
from cogs.battle.skill_views import BladerSkillPicker
from tools.sim_battle_ticks import build_pvp_session, play_round, BattleSession, FakeChannel, FakePlayer

A, B = "1001", "1002"


def make(bey="Azeroth Veyrath", *, beast=False, plain=False):
    avatar_engine.load()
    if plain:
        blade = {"id": "TEST_PLAIN", "name": "Plain", "type": "Balance",
                 "stats": {"hp": 500, "attack": 100, "defense": 100, "stamina": 100, "special": 100},
                 "abilities": []}
        s = BattleSession(None, FakeChannel(), FakePlayer(1001, "A"), FakePlayer(1002, "B"),
                          copy.deepcopy(blade), dict(copy.deepcopy(blade), id="TEST_OTHER"), payout=False)
    else:
        s, _, _, _ = build_pvp_session(bey, "Victory Valkyrie")
    s.avatar_cards[A] = copy.deepcopy(avatar_engine.get_avatar(veyrath.BLADER_ID))
    if beast:
        s.bit_beast_cards[A] = copy.deepcopy(avatar_engine.get_avatar(azeroth.BEAST_ID))
    s.hp[A] = s.max_hp_per_player[A] = 10000
    s.hp[B] = s.max_hp_per_player[B] = 10000
    s.moves = {A: "defense", B: "defense"}
    s.type_gimmicks.rng = lambda: .99
    return s, s.skills_manager


def cast(s, mgr, slot):
    ok, reason = mgr.select_blader_skill(A, slot)
    assert ok, reason
    logs = []
    mgr.begin_round(logs)
    return logs


def assert_sealed(card, rendered):
    rendered = str(rendered).casefold()
    for skill in card["skills"]:
        assert skill["name"].casefold() not in rendered
        assert skill["description"].casefold() not in rendered


@pytest.mark.asyncio
async def test_registry_pairing_private_picker_and_public_secrecy():
    s, mgr = make()
    card = s.avatar_cards[A]
    assert card["name"] == "Veyrath"
    assert card["rarity"] == "Ultimate" and not is_bit_beast(card)
    assert [sk["energy_cost"] for sk in card["skills"]] == [25, 50, 100]
    assert [sk["cost"] for sk in mgr.get_blader_skills(A)] == [13, 25, 50]
    assert_sealed(card, build_avatar_embed(card, owned=True).to_dict())
    picker = BladerSkillPicker(s, A)
    assert "13⚡" in picker.children[0].label
    assert card["skills"][0]["name"] in picker.children[0].label
    spectator = SimpleNamespace(user=SimpleNamespace(id=int(B)),
                                 response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    await picker.children[0].callback(spectator)
    assert "another player" in spectator.response.send_message.call_args.args[0]
    assert mgr.get_blader_energy(A) == 100
    owner = SimpleNamespace(user=SimpleNamespace(id=int(A)),
                             response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    await picker.children[0].callback(owner)
    assert card["skills"][0]["name"] in owner.response.edit_message.call_args.kwargs["content"]
    assert mgr.get_blader_energy(A) == 87
    assert_sealed(card, s.skill_label(A))
    assert "Blader Sealed" in s.skill_label(A)
    assert_sealed(card, s._status_embed().to_dict())
    logs = []
    mgr.begin_round(logs)
    assert_sealed(card, logs)
    assert "sealed skill" in " ".join(logs)
    other, othmgr = make("Victory Valkyrie")
    assert [sk["cost"] for sk in othmgr.get_blader_skills(A)] == [25, 50, 100]
    assert not othmgr.can_activate_blader_skill(A, 2)[0]


def test_raven_omen_crit_both_permanent_and_gauge_drain_not_stacking():
    s, mgr = make()
    s.stamina_manager.gauge[B] = 150
    cast(s, mgr, 1)
    assert s.stamina_manager.gauge[B] == 60
    assert veyrath.crit_bonus(s, A) == .30
    assert veyrath.crit_bonus(s, B) == 0
    specs, per_hit = s.attack_manager._crit_specs_for(A, s.blades[A], "attack")
    assert max(x["chance"] for x in specs + per_hit) == pytest.approx(.35)
    s.type_gimmicks.rng = lambda: .34
    s.type_gimmicks.begin_round({A: "attack", B: "defense"})
    assert s.type_gimmicks.critical_applies(A, "attack")
    s.type_gimmicks.rng = lambda: .36
    s.type_gimmicks.begin_round({A: "attack", B: "defense"})
    assert not s.type_gimmicks.critical_applies(A, "attack")
    mgr.end_round([])
    s.round = 100
    assert veyrath.crit_bonus(s, A) == .30
    s.stamina_manager.gauge[B] = 50
    cast(s, mgr, 1)
    assert s.stamina_manager.gauge[B] == 20
    assert s.type_gimmicks.critical_strike_grants[A] == .30


def test_raven_omen_grants_non_attack_type_crit_without_global_change():
    s, mgr = make(plain=True)
    cast(s, mgr, 1)
    specs, _ = s.attack_manager._crit_specs_for(A, s.blades[A], "attack")
    assert specs[0]["chance"] == .30
    assert not s.attack_manager._crit_specs_for(B, s.blades[B], "attack")[0]
    s.type_gimmicks.rng = lambda: .29
    s.type_gimmicks.begin_round({A: "attack", B: "attack"})
    assert s.type_gimmicks.critical_applies(A, "attack")
    assert not s.type_gimmicks.critical_applies(B, "attack")


def test_dominion_and_bit_beast_use_same_permanent_counter_and_cap():
    s, mgr = make(beast=True)
    n = azeroth.CONQUEST_COUNTER
    eng = s.ability
    for _ in range(6):
        eng._fire("on_attack_win", A, B, s.blades[A], "attack", "win", 0, 0, [])
    assert eng.counters[(A, n)] == 6
    cast(s, mgr, 2)
    assert eng.counters[(A, n)] == 16
    assert azeroth.conquest_limit(s, A, n, 10) == 30
    azeroth.grant_conquest(s, A, B, 6)
    assert eng.counters[(A, n)] == 22
    for _ in range(20):
        eng._fire("on_attack_win", A, B, s.blades[A], "attack", "win", 0, 0, [])
    assert eng.counters[(A, n)] == 30
    assert eng.crit_chance_bonus.get(A, 0) == 0
    assert azeroth.conquest_crit_bonus(s, A) == 1.0
    buffs = [b for b in s.status.active_buffs[A] if b.get("source") == f"stack:{n}"]
    assert len(buffs) == 30
    assert sum(b["amount"] for b in buffs) == 30 * round(s.blades[A]["stats"]["attack"] * .04)
    mgr.end_round([])
    s.round = 100
    assert azeroth.conquest_limit(s, A, n, 10) == 30
    new, _ = make(beast=True)
    assert azeroth.conquest_limit(new, A, n, 10) == 10
    azeroth.grant_conquest(new, A, B, 20)
    assert new.ability.counters[(A, n)] == 10


def attack_project(s, value=200, move="attack"):
    return s.ability.apply(A, B, s.blades[A], s.blades[B], move, "win", value, 0)[0]


def test_ultimate_converts_not_adds_and_shields_only_ordinary_half():
    s, mgr = make(plain=True)
    cast(s, mgr, 3)
    assert veyrath.true_fraction(s, A, "attack") == .5
    assert veyrath.true_fraction(s, A, "special") == 0
    assert veyrath.true_fraction(s, B, "attack") == 0
    # No mitigation: same original 200 damage, no extra damage.
    assert attack_project(s) == 200
    assert s.ability.partial_true_attack[A] == 100
    s.status.add_shield(B, 500)
    assert attack_project(s) == 100
    assert s.status.get_shield(B) == 400
    assert s.ability.partial_true_attack[A] == 100
    mgr.end_round([])
    s.round = 100
    assert veyrath.true_fraction(s, A, "attack") == .5
    assert not mgr.can_activate_blader_skill(A, 3)[0]
    # Specials never convert or retain the previous Attack's true portion.
    attack_project(s, move="special")
    assert not s.ability.partial_true_attack.get(A)


def test_true_damage_reaches_defensive_hooks_when_shield_blocks_normal_half():
    s, mgr = make(plain=True)
    cast(s, mgr, 3)
    s.status.add_shield(B, 500)

    with patch.object(s.ability, "_fire", wraps=s.ability._fire) as fire:
        assert attack_project(s) == 100

    triggers = [call.args[0] for call in fire.call_args_list]
    assert "on_defend" in triggers
    assert "on_take_damage" in triggers
    assert s.status.get_shield(B) == 400
    assert s.ability.partial_true_attack[A] == 100


def test_ultimate_respects_invulnerability_and_evasion_once():
    s, mgr = make(plain=True)
    cast(s, mgr, 3)
    s.status.invulnerable_turns[B] = 2
    assert attack_project(s) == 0
    assert not s.ability.partial_true_attack.get(A)
    s.status.invulnerable_turns[B] = 0
    with patch.object(s.ability.damage_filter, "_step3b_evasion", return_value=(True, ["EVADED"])) as evasion:
        assert attack_project(s) == 0
        assert evasion.call_count == 1
        assert not s.ability.partial_true_attack.get(A)


def test_mixed_attack_resistance_and_avatar_dodge_apply_once():
    s, mgr = make(plain=True)
    cast(s, mgr, 3)
    result = attack_project(s)
    assert result == 200
    s.avatar_bonuses[B] = AvatarBonuses(resistance_damage_percent=.5)
    damage, true_part = s.attack_manager._incoming_attack_parts(A, B, "attack", result, [])
    assert true_part == 100
    total, _, _ = absorb_incoming(s, B, A, damage, true_part=true_part)
    assert total == 150
    s.avatar_bonuses[B] = AvatarBonuses(dodge_chance=1, resistance_damage_percent=.5)
    with patch.object(AvatarBonuses, "roll_dodge", return_value=True):
        total, _, _ = absorb_incoming(s, B, A, damage, true_part=true_part)
    assert total == 0


@pytest.mark.asyncio
async def test_real_battle_all_three_paired_skills_and_beast_recovery():
    s, mgr = make(beast=True)
    s.stamina_manager.gauge[B] = 100
    assert mgr.select_blader_skill(A, 1)[0]
    await play_round(s, "defense", "defense")
    assert veyrath.crit_bonus(s, A) == .30
    assert mgr.select_blader_skill(A, 2)[0]
    await play_round(s, "defense", "defense")
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 10
    assert mgr.select_blader_skill(A, 3)[0]
    mgr._state_for(A).bit_beast_energy = 50
    assert mgr.select_bit_beast_skill(A, 3)[0]
    await play_round(s, "defense", "defense")
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 16
    assert mgr.get_blader_energy(A) == 12
    assert veyrath.true_fraction(s, A, "attack") == .5
    assert not s.finished
    await play_round(s, "attack", "charge")
    assert not s.ability.partial_true_attack.get(A)  # consumed exactly once at commit


def test_legacy_boss_adapter_does_not_offer_unsupported_partial_skill_execution():
    from cogs.battle.boss.original_generation_adapter import project
    s, _ = make()
    assert project(None, SimpleNamespace(avatar_card=s.avatar_cards[A]), None, {}) is None


@pytest.mark.asyncio
async def test_azeroth_conquest_grants_both_dedicated_critical_rolls_only():
    s, mgr = make(beast=True)
    n = azeroth.CONQUEST_COUNTER
    # Ten real Attack-win stacks: +60 percentage points to both dedicated rolls.
    for _ in range(10):
        s.ability._fire("on_attack_win", A, B, s.blades[A], "attack", "win", 0, 0, [])
    assert s.ability.counters[(A, n)] == 10
    assert s.ability.crit_chance_bonus.get(A, 0) == 0  # no third generic roll
    specs, per_hit = s.attack_manager._crit_specs_for(A, s.blades[A], "attack")
    assert max(x["chance"] for x in specs + per_hit) == pytest.approx(.65)
    spec, per_hit = s.attack_manager._crit_specs_for(A, s.blades[A], "special")
    assert max(x["chance"] for x in spec + per_hit) == pytest.approx(.65)
    assert azeroth.conquest_crit_bonus(s, B) == 0
    # Through the real round entry point, even before Veyrath uses Raven Omen.
    s.type_gimmicks.rng = lambda: .64
    await play_round(s, "attack", "charge")
    assert s.type_gimmicks.critical_applies(A, "attack")
    s.type_gimmicks.rng = lambda: .66
    await play_round(s, "attack", "charge")
    assert not s.type_gimmicks.critical_applies(A, "attack")
    # Raven Omen adds to the same existing dedicated chances.
    assert mgr.select_blader_skill(A, 1)[0]
    mgr.begin_round([])
    specs, _ = s.attack_manager._crit_specs_for(A, s.blades[A], "attack")
    assert max(x["chance"] for x in specs) == pytest.approx(.95)
    s.type_gimmicks.rng = lambda: .94
    s.type_gimmicks.begin_round({A: "attack", B: "defense"},
                                crit_chance_bonuses={A: azeroth.conquest_crit_bonus(s, A)})
    assert s.type_gimmicks.critical_applies(A, "attack")
    # No changes to other Beys, even counters with matching names.
    other, _ = make("Victory Valkyrie")
    other.ability.counters[(A, n)] = 10
    assert azeroth.conquest_crit_bonus(other, A) == 0


def test_dominion_high_stacks_clamp_both_chances_to_probability_cap():
    s, mgr = make(beast=True)
    cast(s, mgr, 2)
    azeroth.grant_conquest(s, A, B, 30)
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 30
    specs, per_hit = s.attack_manager._crit_specs_for(A, s.blades[A], "attack")
    assert max(x["chance"] for x in specs + per_hit) == 1.0
    s.type_gimmicks.rng = lambda: .9999
    s.type_gimmicks.begin_round({A: "attack", B: "defense"},
                                crit_chance_bonuses={A: azeroth.conquest_crit_bonus(s, A)})
    assert s.type_gimmicks.critical_applies(A, "attack")
    s.status.silence(A, 1)
    assert azeroth.conquest_crit_bonus(s, A) == 0
