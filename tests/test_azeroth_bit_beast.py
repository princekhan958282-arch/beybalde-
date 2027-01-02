"""Azeroth's authored card, private pairing and actual normal battle skill effects."""
import copy

import pytest

from cogs.avatar.avatar_engine import avatar_engine
from cogs.avatar.avatar_utils import is_bit_beast
from cogs.battle import azeroth
from cogs.battle.purification import effective_stats, heal_amount
from cogs.battle.skill_views import BitBeastSkillPicker
from tools.sim_battle_ticks import build_pvp_session, play_round

A, B = "1001", "1002"


def make(bey="Azeroth Veyrath"):
    avatar_engine.load()
    s, _, _, _ = build_pvp_session(bey, "Victory Valkyrie")
    s.bit_beast_cards[A] = copy.deepcopy(avatar_engine.get_avatar(azeroth.BEAST_ID))
    s.moves = {A: "defense", B: "defense"}
    s.hp[A] = s.max_hp_per_player[A] = 10000
    s.hp[B] = s.max_hp_per_player[B] = 10000
    return s, s.skills_manager


def cast(s, mgr, slot, energy=100):
    st = mgr._state_for(A)
    st.bit_beast_energy = energy
    st.last_charged_turn = s.round
    ok, message = mgr.select_bit_beast_skill(A, slot)
    assert ok, message
    logs = []
    mgr.begin_round(logs)
    return st, logs


def test_registry_card_public_costs_and_pairing_identity():
    s, mgr = make()
    card = s.bit_beast_cards[A]
    assert card["name"] == "Azeroth"
    assert card["rarity"] == "Ultimate" and is_bit_beast(card)
    assert [sk["cost"] for sk in card["skills"]] == [25, 50, 100]
    assert [sk["cost"] for sk in mgr.get_bit_beast_skills(A)] == [13, 25, 50]
    assert "Conquest" not in str(card["skills"])
    assert card["base_stats_v1"]["total"] == 550
    s.blades[A]["custom"] = True
    assert [sk["cost"] for sk in mgr.get_bit_beast_skills(A)] == [25, 50, 100]
    s2, mgr2 = make("Victory Valkyrie")
    assert [sk["cost"] for sk in mgr2.get_bit_beast_skills(A)] == [25, 50, 100]
    s2.blades[A]["name"] = "Azeroth Veyrath"  # name is not an identity
    assert [sk["cost"] for sk in mgr2.get_bit_beast_skills(A)] == [25, 50, 100]
    s.bit_beast_cards[A] = avatar_engine.get_avatar("avatar_bb_wolborg")
    assert [sk["cost"] for sk in mgr.get_bit_beast_skills(A)] == [25, 50, 100]


def test_authority_grants_one_native_stack_and_three_turn_attack_buff():
    s, mgr = make()
    old = effective_stats(s, A)["attack"]
    st, logs = cast(s, mgr, 1, energy=13)
    assert st.bit_beast_energy == 0
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 1
    assert effective_stats(s, A)["attack"] > old * 1.30
    assert mgr.stat_multiplier(A, "attack") == pytest.approx(1.30)
    assert not mgr.can_activate_bit_beast_skill(A, 1)[0]
    assert "13⚡" not in " ".join(logs)
    for r in (2, 3):
        s.round = r
        assert mgr.stat_multiplier(A, "attack") == pytest.approx(1.30)
    s.round = 4
    assert mgr.stat_multiplier(A, "attack") == 1


def test_ultimate_uses_native_counter_caps_and_does_not_damage_or_overfill():
    s, mgr = make()
    engine = s.ability
    for _ in range(5):
        engine._fire("on_attack_win", A, B, s.blades[A], "attack", "win", 1, 0, [])
    assert engine.counters[(A, azeroth.CONQUEST_COUNTER)] == 5
    base = s.status.get_buff_bonus(A, "attack")
    s.stamina_manager.stamina[A] = 1
    s.stability_manager.stability[A] = 25
    old_hp = dict(s.hp)
    st, logs = cast(s, mgr, 3, energy=50)
    assert s.hp == old_hp
    assert st.bit_beast_energy == 0
    assert s.stamina_manager.stamina[A] == min(11, s.stamina_manager.cap_for(A))
    assert s.stability_manager.stability[A] == min(85, s.stability_manager.max[A])
    assert engine.counters[(A, azeroth.CONQUEST_COUNTER)] == 10
    assert s.status.get_buff_bonus(A, "attack") - base == 5 * round(s.blades[A]["stats"]["attack"] * .04)
    assert engine.crit_chance_bonus.get(A, 0) == 0
    assert azeroth.conquest_crit_bonus(s, A) == pytest.approx(.60)
    assert "50⚡" not in " ".join(logs)
    s.round = 2
    mgr.end_round([])
    s.round = 3
    old_bonus = s.status.get_buff_bonus(A, "attack")
    cast(s, mgr, 3, energy=50)
    assert engine.counters[(A, azeroth.CONQUEST_COUNTER)] == 10
    assert s.status.get_buff_bonus(A, "attack") == old_bonus


def test_ultimate_unpaired_no_conquest_and_full_cost():
    s, mgr = make("Victory Valkyrie")
    mgr._state_for(A).bit_beast_energy = 50
    assert not mgr.can_activate_bit_beast_skill(A, 3)[0]
    st, _ = cast(s, mgr, 3)
    assert st.bit_beast_energy == 0
    assert (A, azeroth.CONQUEST_COUNTER) not in s.ability.counters


def test_execution_damage_and_healing_lock_expires():
    s, mgr = make()
    old_hp = s.hp[B]
    st, logs = cast(s, mgr, 2, energy=25)
    assert st.bit_beast_energy == 0 and s.hp[B] < old_hp
    assert mgr.effect(B, "azeroth_heal_lock")
    assert heal_amount(s, B, 300) == 0
    assert heal_amount(s, A, 300) == 300
    s.round = 2
    assert heal_amount(s, B, 300) == 0
    s.round = 3
    assert heal_amount(s, B, 300) == 300


def test_execution_respects_invulnerability():
    s, mgr = make()
    s.status.invulnerable_turns[B] = 2
    old_hp = s.hp[B]
    cast(s, mgr, 2, energy=25)
    assert s.hp[B] == old_hp
    assert not mgr.effect(B, "azeroth_heal_lock")


@pytest.mark.asyncio
async def test_private_picker_prices_and_real_round_use_same_discounted_cost():
    s, mgr = make()
    s.round = 4
    mgr._state_for(A).bit_beast_energy = 50
    mgr._state_for(A).last_charged_turn = 4
    v = BitBeastSkillPicker(s, A)
    assert [child.label.rsplit(" · ", 1)[1] for child in v.children] == ["13⚡", "25⚡", "50⚡"]
    assert not v.children[2].disabled
    assert mgr.select_bit_beast_skill(A, 3)[0]
    assert mgr.get_bit_beast_energy(A) == 0
    await play_round(s, "defense", "defense")
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 6
    assert s.round == 5
    assert not s.finished


def assert_sealed(card, visible):
    visible = str(visible).casefold()
    for skill in card["skills"]:
        assert skill["name"].casefold() not in visible
        assert skill["description"].casefold() not in visible


@pytest.mark.asyncio
async def test_public_information_and_owner_progression_never_reveal_skill_details():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from cogs.avatar.avatar_shop import AvatarSkillsView
    from cogs.avatar.avatar_utils import build_avatar_embed
    from cogs.avatar.avatar_upgrade import build_skill_embed
    from cogs.avatar import avatar_collection as AC, avatar_progression_ui as UI

    s, mgr = make()
    card = s.bit_beast_cards[A]
    profile = AC.migrate({"coins": 100000, "equipped_bit_beast": card["id"]}, [card["id"]])
    for owned in (True, False):
        for compact in (True, False):
            e = build_avatar_embed(card, owned=owned, compact=compact)
            assert_sealed(card, e.to_dict())
            assert "sealed" in str(e.to_dict()).lower()
    assert_sealed(card, build_skill_embed(profile, card).to_dict())
    assert_sealed(card, UI.progression_embed(profile, card).to_dict())

    v = AvatarSkillsView(card)
    assert not any(getattr(c, "label", "") == "Skills" for c in v.children)
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await v.show_skills.callback(interaction)
    assert "sealed" in interaction.response.send_message.call_args.args[0].lower()
    owner = UI.ProgressionView(101, card, profile)
    owner.action = "skills"
    owner.rebuild_controls()
    assert_sealed(card, owner.to_components())
    assert any(getattr(c, "label", "") == "Skill Level Up" for c in owner.children)
    assert not any(getattr(c, "label", "") == "View Skill" for c in owner.children)
    await owner.view_skill.callback(interaction)
    assert "sealed" in interaction.response.send_message.call_args.args[0].lower()

    # Other cards retain their existing skill descriptions.
    wolborg = avatar_engine.get_avatar("avatar_bb_wolborg")
    assert wolborg["skills"][0]["name"] in str(build_avatar_embed(wolborg).to_dict())


def test_rendered_info_card_does_not_draw_skill_names_or_energy(monkeypatch):
    from PIL import Image, ImageDraw
    from utils import avatar_info_card as renderer
    s, mgr = make()
    card = s.bit_beast_cards[A]
    monkeypatch.setattr(renderer, "_FRAME", Image.new("RGBA", renderer.SIZE))
    monkeypatch.setattr(renderer, "_art", lambda *a, **k: None)
    original = ImageDraw.ImageDraw.text
    drawn = []
    def spy(self, position, text, *args, **kwargs):
        drawn.append(str(text))
        return original(self, position, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    for owned in (True, False):
        drawn.clear()
        assert renderer.render_avatar_info_card(card, owned=owned) is not None
        assert_sealed(card, " ".join(drawn))
        assert any("Signature skills sealed" in t for t in drawn)


@pytest.mark.asyncio
async def test_public_battle_hides_skill_identity_but_private_picker_keeps_actual_moves():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    s, mgr = make()
    card = s.bit_beast_cards[A]
    mgr._state_for(A).bit_beast_energy = 50
    mgr._state_for(A).last_charged_turn = s.round
    s.moves = {A: None, B: None}
    picker = BitBeastSkillPicker(s, A)
    assert card["skills"][2]["name"] in picker.children[2].label

    spectator = SimpleNamespace(user=SimpleNamespace(id=int(B)),
                                 response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    await picker.children[2].callback(spectator)
    assert "another player" in spectator.response.send_message.call_args.args[0]
    assert mgr.get_bit_beast_energy(A) == 50
    user = SimpleNamespace(user=SimpleNamespace(id=int(A)),
                            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))
    await picker.children[2].callback(user)
    assert card["skills"][2]["name"] in user.response.edit_message.call_args.kwargs["content"]
    assert mgr.get_bit_beast_energy(A) == 0
    assert_sealed(card, s.skill_label(A))
    assert_sealed(card, s._status_embed().to_dict())
    assert "Bit Beast Sealed" in s.skill_label(A)
    logs = []
    mgr.begin_round(logs)
    assert_sealed(card, logs)
    assert "sealed skill" in " ".join(logs)
    assert s.ability.counters[(A, azeroth.CONQUEST_COUNTER)] == 6
