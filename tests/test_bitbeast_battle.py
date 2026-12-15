"""Tests for the standalone Pokémon-style Bit Beast battle system."""

from __future__ import annotations

import ast
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import utils.database as database
from cogs.bitbeast_battle import abilities, progression
from cogs.bitbeast_battle.cog import parse_team_tokens
from cogs.bitbeast_battle.engine import (
    BattleAction,
    BattleUnit,
    BitBeastBattle,
    SideState,
    choose_ai_action,
)
from cogs.bitbeast_battle.moves import MOVES
from cogs.bitbeast_battle.species import SPECIES, compute_stats, validate_species_catalog
from cogs.bitbeast_battle.types import TYPES, effectiveness
from cogs.bitbeast_battle.views import build_battle_embed, build_dex_embed, build_moveset_embed
from utils.database import UserStore, _default_profile


def _make_battle(
    u1: BattleUnit,
    u2: BattleUnit,
    *,
    u1_extra: list[BattleUnit] | None = None,
    u2_extra: list[BattleUnit] | None = None,
    is_ai: bool = False,
    seed: int = 42,
) -> BitBeastBattle:
    t1 = [u1] + (u1_extra or [])
    t2 = [u2] + (u2_extra or [])
    mode = "3v3" if (len(t1) > 1 or len(t2) > 1) else "1v1"
    return BitBeastBattle(
        SideState(player_id=101, display_name="P1", team=t1),
        SideState(player_id=202, display_name="P2", team=t2, is_ai=is_ai),
        mode=mode,
        rng=random.Random(seed),
    )


def test_species_stats_types_and_14_moves():
    validate_species_catalog()
    assert len(SPECIES) == 5

    expected = {
        "avatar_bb_dragoon": (("Dragon", "Flying"), (80, 160, 70, 180, 55, 98), "storm_sovereign"),
        "avatar_bb_dranzer": (("Fire", "Flying"), (105, 105, 99, 155, 99, 80), "crimson_rebirth"),
        "avatar_bb_driger": (("Electric", "Ice"), (85, 170, 130, 80, 89, 89), "static_fang"),
        "avatar_bb_wonder_valkyrie": (("Steel", "Fighting"), (90, 140, 100, 70, 90, 120), "victory_reboot"),
        "avatar_bb_omega_whisper": (("Dark", "Steel"), (110, 110, 110, 110, 110, 110), "void_armor"),
    }
    for aid, (types, stats, ab_key) in expected.items():
        sp = SPECIES[aid]
        assert sp.types == types
        assert (sp.hp, sp.atk, sp.def_, sp.spa, sp.spd, sp.spe) == stats
        assert sp.ability_key == ab_key
        assert len(sp.default_moves) == 4
        assert len(sp.learnset) == 14
        assert len(set(sp.learnset)) == 14
        assert all(m in MOVES for m in sp.learnset)


def test_type_chart_coverage_and_multipliers():
    assert len(TYPES) == 18
    assert effectiveness("Fighting", ("Dark", "Steel")) == 4.0
    assert effectiveness("Ice", ("Dragon", "Flying")) == 4.0
    assert effectiveness("Ground", ("Electric", "Ice")) == 2.0
    assert effectiveness("Grass", ("Dragon", "Flying")) == 0.25
    assert effectiveness("Ground", ("Dragon", "Flying")) == 0.0
    assert effectiveness("Electric", ("Ground",)) == 0.0
    assert effectiveness("Fighting", ("Ghost",)) == 0.0


def test_storm_sovereign_power_and_ko_speed_boost():
    dragoon = BattleUnit.from_species(SPECIES["avatar_bb_dragoon"], level=100, stars=15)
    assert abilities.modify_attack_power(dragoon, MOVES["dragon_claw"], 100.0) == pytest.approx(120.0)
    assert abilities.modify_attack_power(dragoon, MOVES["earthquake"], 100.0) == pytest.approx(100.0)

    frail_foe = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=50, stars=1)
    frail_foe.hp = 1
    battle = _make_battle(dragoon, frail_foe)
    battle.resolve_turn(BattleAction("move", 0), BattleAction("move", 0))
    assert frail_foe.fainted
    assert dragoon.stages["spe"] == 1


def test_crimson_rebirth_once_per_battle():
    dranzer = BattleUnit.from_species(SPECIES["avatar_bb_dranzer"], level=50, stars=1)
    dranzer.status = "paralyze"
    dragoon = BattleUnit.from_species(SPECIES["avatar_bb_dragoon"], level=100, stars=15)
    battle = _make_battle(dranzer, dragoon)

    # First lethal hit triggers Crimson Rebirth at 30% max HP and cures status
    battle._deal_damage(dranzer, 9999)
    assert not dranzer.fainted
    assert dranzer.hp == max(1, int(round(dranzer.max_hp * 0.30)))
    assert dranzer.status is None
    assert dranzer.ability_used is True

    # Second lethal hit faints normally
    battle._deal_damage(dranzer, 9999)
    assert dranzer.fainted


def test_static_fang_crit_and_paralysis():
    driger = BattleUnit.from_species(SPECIES["avatar_bb_driger"], level=50, stars=10)
    assert abilities.modify_crit_stage(driger, MOVES["thunder_slash_claw"], 0) == 1
    assert abilities.modify_crit_stage(driger, MOVES["glacier_roar"], 0) == 0

    target = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=50, stars=10)
    battle = _make_battle(driger, target, seed=1)
    battle.rng.random = lambda: 0.05  # guarantees <= 0.15 paralysis check
    abilities.on_after_hit(battle, driger, target, MOVES["thunder_slash_claw"])
    assert target.status == "paralyze"


def test_victory_reboot_low_hp_speed_and_stab():
    valk = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=50, stars=5)
    foe = BattleUnit.from_species(SPECIES["avatar_bb_dranzer"], level=50, stars=5)
    battle = _make_battle(valk, foe)
    assert valk.stages["spe"] == 0
    assert abilities.modify_attack_power(valk, MOVES["wonder_attack"], 90.0) == pytest.approx(90.0)

    valk.hp = (valk.max_hp // 2) - 5
    abilities.on_after_hit(battle, foe, valk, MOVES["flame_saber"])
    assert valk.stages["spe"] == 1
    assert abilities.modify_attack_power(valk, MOVES["wonder_attack"], 90.0) == pytest.approx(90.0 * 1.25)
    assert abilities.modify_attack_power(valk, MOVES["brave_bird"], 120.0) == pytest.approx(120.0)


def test_void_armor_blocks_crits_and_softens_super_effective():
    omega = BattleUnit.from_species(SPECIES["avatar_bb_omega_whisper"], level=50, stars=5)
    assert abilities.allow_crit(omega) is False

    dragoon = BattleUnit.from_species(SPECIES["avatar_bb_dragoon"], level=50, stars=5)
    battle = _make_battle(dragoon, omega)
    assert abilities.modify_incoming_damage(battle, omega, 4.0, 100) == 80
    assert abilities.modify_incoming_damage(battle, omega, 1.0, 100) == 100


def test_engine_statuses_stages_protect_sucker_punch_and_uturn():
    # Burn halves physical damage & Fire is immune to burn
    valk = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=50, stars=5)
    dranzer = BattleUnit.from_species(SPECIES["avatar_bb_dranzer"], level=50, stars=5)
    battle = _make_battle(valk, dranzer)
    dmg_normal, _, _ = battle._compute_damage(valk, dranzer, battle.side1, battle.side2, MOVES["wonder_attack"])
    valk.status = "burn"
    dmg_burned, _, _ = battle._compute_damage(valk, dranzer, battle.side1, battle.side2, MOVES["wonder_attack"])
    assert dmg_burned < dmg_normal
    assert battle.apply_status(dranzer, "burn") is False

    # Paralysis halves speed & Steel immune to Poison
    omega = BattleUnit.from_species(SPECIES["avatar_bb_omega_whisper"], level=50, stars=5)
    base_spe = omega.effective_speed()
    omega.status = "paralyze"
    assert omega.effective_speed() == max(1, int(base_spe * 0.5))
    assert battle.apply_status(omega, "poison") is False

    # Obsidian Barrier heals 25% HP when struck + Sucker Punch fails vs Status
    omega_hp_tester = BattleUnit.from_species(
        SPECIES["avatar_bb_omega_whisper"],
        level=100,
        stars=15,
        move_keys=["obsidian_barrier", "sucker_punch", "void_cataclysm", "nasty_plot"],
    )
    omega_hp_tester.hp = omega_hp_tester.max_hp // 2
    dragoon = BattleUnit.from_species(
        SPECIES["avatar_bb_dragoon"],
        level=100,
        stars=15,
        move_keys=["dragon_claw", "dragon_dance", "extreme_speed", "protect"],
    )
    b2 = _make_battle(omega_hp_tester, dragoon, seed=7)
    before_hp = omega_hp_tester.hp
    b2.resolve_turn(BattleAction("move", 0), BattleAction("move", 0))  # Obsidian Barrier vs Dragon Claw
    assert omega_hp_tester.hp > before_hp

    # Sucker Punch fails when Dragoon uses Dragon Dance (status)
    dmg_before = dragoon.hp
    b2.resolve_turn(BattleAction("move", 1), BattleAction("move", 1))
    assert dragoon.hp == dmg_before
    assert dragoon.stages["atk"] == 1 and dragoon.stages["spe"] == 1

    # U-turn pivots in 3v3 and forced switch works after KO
    dranzer_pivot = BattleUnit.from_species(
        SPECIES["avatar_bb_dranzer"],
        level=100,
        stars=15,
        move_keys=["u_turn", "flame_saber", "roost", "protect"],
    )
    bench_driger = BattleUnit.from_species(SPECIES["avatar_bb_driger"], level=100, stars=15)
    b3 = _make_battle(dranzer_pivot, omega_hp_tester, u1_extra=[bench_driger], is_ai=True)
    b3.resolve_turn(BattleAction("move", 0), choose_ai_action(b3, 2))
    assert b3.side1.active.avatar_id == "avatar_bb_driger"


@pytest.mark.asyncio
async def test_progression_persistence_and_embeds(tmp_path, monkeypatch):
    store = UserStore(str(tmp_path / "bb_test.db"), str(tmp_path / "users.json"))
    monkeypatch.setattr(database, "USER_STORE", store)
    prof = await database.get_user(555)
    assert prof["user_id"] == "555"

    # Invalid move / unowned bitbeast checks
    await database.mutate_user(
        555,
        lambda p: p.__setitem__(
            "avatar_inventory",
            ["avatar_bb_dragoon", "avatar_bb_dranzer", "avatar_bb_omega_whisper"],
        ),
    )
    prof = await database.get_user(555)
    with pytest.raises(ValueError):
        progression.set_moveset(prof, "avatar_bb_dragoon", ["wild_charge", "dragon_claw", "outrage", "roost"])
    with pytest.raises(ValueError):
        progression.set_team_ids(prof, ["avatar_bb_driger"])

    await database.mutate_user(
        555, lambda p: progression.set_team_ids(p, ["avatar_bb_omega_whisper", "avatar_bb_dragoon"])
    )
    await database.mutate_user(
        555,
        lambda p: progression.set_moveset(
            p, "avatar_bb_dragoon", ["draco_meteor", "dragon_dance", "earthquake", "roost"]
        ),
    )
    await database.mutate_user(
        555,
        lambda p: progression.record_battle_result(
            p, won=True, participant_ids=["avatar_bb_dragoon"], xp_gain=60
        ),
    )
    res = await database.get_user(555)

    assert progression.get_team_ids(res) == ["avatar_bb_omega_whisper", "avatar_bb_dragoon"]
    assert progression.get_moveset(res, "avatar_bb_dragoon") == ["draco_meteor", "dragon_dance", "earthquake", "roost"]
    lvl, _ = progression.get_level_info(res, "avatar_bb_dragoon")
    assert lvl == 51
    assert res["bitbeast_battle"]["wins"] == 1

    # Embed smoke checks & stat computation
    units = progression.build_battle_units(res, equal_lv100=True)
    assert all(u.level == 100 for u in units)
    stats_lv100 = compute_stats(SPECIES["avatar_bb_dragoon"], level=100, stars=15)
    assert stats_lv100["spa"] > stats_lv100["def"]

    dex_embed = build_dex_embed(SPECIES["avatar_bb_dragoon"], equipped=progression.get_moveset(res, "avatar_bb_dragoon"))
    move_embed = build_moveset_embed(SPECIES["avatar_bb_dragoon"], progression.get_moveset(res, "avatar_bb_dragoon"))
    battle_embed = build_battle_embed(_make_battle(units[0], units[1]))
    assert "Dragoon" in dex_embed.title
    assert "Move Tutor" in move_embed.title
    assert "Bit Beast Battle" in battle_embed.title


def test_isolation_from_beyblade_engines():
    pkg_dir = ROOT / "cogs" / "bitbeast_battle"
    for py_file in pkg_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("cogs.battle", "cogs.abilities"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("cogs.battle", "cogs.abilities"))


def test_multiturn_screens_void_cataclysm_forced_switch_and_recoil_reboot():
    # Multi-word ;bbteam parser handles Wonder Valkyrie & Omega Whisper cleanly
    parsed = parse_team_tokens(("Dragoon", "Wonder", "Valkyrie", "Omega", "Whisper"))
    assert parsed == ["avatar_bb_dragoon", "avatar_bb_wonder_valkyrie", "avatar_bb_omega_whisper"]

    # Two-turn Solar Beam charge & Outrage lock
    dranzer = BattleUnit.from_species(
        SPECIES["avatar_bb_dranzer"],
        level=100,
        stars=15,
        move_keys=["solar_beam", "dranzer_rebirth", "flame_saber", "protect"],
    )
    dragoon = BattleUnit.from_species(
        SPECIES["avatar_bb_dragoon"],
        level=100,
        stars=15,
        move_keys=["outrage", "dragon_dance", "protect", "roost"],
    )
    b = _make_battle(dranzer, dragoon, seed=3)
    dragoon.stages["spa"] = 2
    b.resolve_turn(BattleAction("move", 0), BattleAction("move", 2))  # Solar Beam charge + Protect
    assert dranzer.charging_move_key == "solar_beam"
    assert dragoon.hp == dragoon.max_hp

    hp_before_fire = dragoon.hp
    b.resolve_turn(BattleAction("move", 0), BattleAction("move", 0))  # Solar Beam fires + Outrage turn 1
    assert dranzer.charging_move_key is None
    assert dragoon.hp < hp_before_fire
    assert dragoon.locked_move_key == "outrage"
    assert dragoon.lock_turns_remaining == 1
    assert b.available_move_indices(2) == [0]

    # Outrage finishes on turn 2 & clears lock
    b.resolve_turn(BattleAction("move", 3), BattleAction("move", 0))  # Protect blocks; Outrage unlocks
    assert dragoon.locked_move_key is None
    assert dragoon.lock_turns_remaining == 0

    # Dranzer Rebirth sets Reflect + Light Screen; Valor Strike breaks them; Void Cataclysm clears boosts
    omega = BattleUnit.from_species(SPECIES["avatar_bb_omega_whisper"], level=100, stars=15)
    valk = BattleUnit.from_species(
        SPECIES["avatar_bb_wonder_valkyrie"],
        level=100,
        stars=15,
        move_keys=["valor_strike", "brave_bird", "protect", "wonder_attack"],
    )
    bench = BattleUnit.from_species(SPECIES["avatar_bb_driger"], level=100, stars=15)
    b2 = _make_battle(dranzer, valk, u2_extra=[bench], seed=9)
    b2.resolve_turn(BattleAction("move", 1), BattleAction("move", 2))  # Dranzer Rebirth sets screens
    assert b2.side1.reflect_turns > 0 and b2.side1.light_screen_turns > 0
    b2.resolve_turn(BattleAction("move", 2), BattleAction("move", 0))  # Flame Saber vs Valor Strike breaks screens
    assert b2.side1.reflect_turns == 0 and b2.side1.light_screen_turns == 0

    # Void Cataclysm erases positive boosts (fresh unit, guaranteed accuracy roll)
    valk_boosted = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=100, stars=15)
    valk_boosted.stages["atk"] = 2
    b3 = _make_battle(omega, valk_boosted, seed=1)
    b3.resolve_turn(BattleAction("move", 0), BattleAction("move", 0))  # Void Cataclysm vs Wonder Attack
    assert valk_boosted.stages["atk"] == 0

    # Self-recoil below 50% triggers Victory Reboot immediately (Driger uses Glacier Roar status)
    valk2 = BattleUnit.from_species(
        SPECIES["avatar_bb_wonder_valkyrie"],
        level=100,
        stars=15,
        move_keys=["brave_bird", "protect", "wonder_attack", "valor_strike"],
    )
    valk2.hp = int(valk2.max_hp * 0.52)
    foe = BattleUnit.from_species(SPECIES["avatar_bb_driger"], level=100, stars=15)
    b4 = _make_battle(valk2, foe, u1_extra=[omega], seed=9)
    b4.resolve_turn(BattleAction("move", 0), BattleAction("move", 3))
    assert valk2.hp * 2 < valk2.max_hp
    assert valk2.stages["spe"] == 1

    # Forced switch-in works after human active KO
    frail = BattleUnit.from_species(SPECIES["avatar_bb_dragoon"], level=50, stars=1)
    frail.hp = 1
    b5 = _make_battle(frail, omega, u1_extra=[bench], seed=9)
    b5.resolve_turn(BattleAction("move", 0), BattleAction("move", 1))
    assert 1 in b5.pending_switch_sides
    assert b5.perform_forced_switch(1, 1) is True
    assert 1 not in b5.pending_switch_sides
    assert b5.side1.active.avatar_id == "avatar_bb_driger"


@pytest.mark.asyncio
async def test_bitbeast_battle_card_uses_url_and_channel_link_resolution(monkeypatch):
    import io
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from PIL import Image
    from cogs.bitbeast_battle.views import render_bitbeast_card_file
    from utils import avatar_info_card as AIC

    AIC.clear_cache()
    try:
        # 1. discord.com/channels/... URL resolves to attachment URL
        fake_msg = SimpleNamespace(attachments=[SimpleNamespace(url="https://cdn.discordapp.com/attachments/1/2/wv.png")])
        fake_ch = SimpleNamespace(fetch_message=AsyncMock(return_value=fake_msg))
        fake_bot = SimpleNamespace(get_channel=lambda cid: fake_ch)
        resolved = await AIC.resolve_avatar_image_url(
            fake_bot,
            "https://discord.com/channels/960378520926814288/1522421604498407545/1570752381023559740",
        )
        assert resolved == "https://cdn.discordapp.com/attachments/1/2/wv.png"

        # 2. Card renderer pulls Bit Beast image URLs and builds bitbeast_battle.jpg
        png_buf = io.BytesIO()
        Image.new("RGBA", (64, 64), (80, 180, 255, 255)).save(png_buf, format="PNG")
        png_bytes = png_buf.getvalue()

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, n=-1): return png_bytes

        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=5: _FakeResp())
        assert AIC._art(resolved, (420, 420)) is not None
        u1 = BattleUnit.from_species(SPECIES["avatar_bb_dragoon"], level=50, stars=5)
        u2 = BattleUnit.from_species(SPECIES["avatar_bb_wonder_valkyrie"], level=50, stars=5)
        battle = _make_battle(u1, u2)
        card = await render_bitbeast_card_file(battle, bot=fake_bot)
        assert card is not None
        assert card.filename == "bitbeast_battle.jpg"
        assert card.fp.read(2) == b"\xff\xd8"  # valid JPEG header

        em = build_battle_embed(battle, has_card=True)
        assert em.image.url == "attachment://bitbeast_battle.jpg"
    finally:
        AIC.clear_cache()
