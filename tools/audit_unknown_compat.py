"""Offline Unknown copy audit, using a temporary SQLite database.

Run from a clean repository checkout: PYTHONPATH=. python tools/audit_unknown_compat.py
Exercises real BattleSession creation and six move-pair resolutions in both
Unknown phases for each registered Bey. This is a compatibility smoke matrix,
not a proof that every conditional branch fired.
"""
import asyncio
import copy
import os
import random
import traceback
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock


async def run(DB):
    from utils.character_registry import load_beys
    from cogs.story import unknown
    from cogs.battle.session import BattleSession
    from cogs.story.story_match import NPCFighter
    from cogs.story.story_ai import LeagueOpponent
    from cogs.battle.purification import effective_stats
    from cogs.abilities.legacy_convert import legacy_convert

    random.seed(2026)
    roster = list(load_beys().values())
    uncovered, failures, counts = [], [], Counter()
    move_pairs = [
        ("attack", "defense"), ("defense", "attack"),
        ("stamina", "charge"), ("charge", "stamina"),
        ("special", "defense"), ("attack", "attack"),
    ]
    for source in roster:
        for ability in source.get("abilities", []):
            rules = (ability["rules"] if isinstance(ability.get("rules"), list)
                     else legacy_convert(ability))
            if not rules and not any(source.get(k) for k in
                                     ("dranzer_kit", "draciel_kit", "wolborg_kit")):
                uncovered.append((source["name"], ability.get("name")))
        for phase in (1, 2):
            try:
                profile = DB._default_profile("55")
                profile.update(inventory=[source["name"]], active_beyblade=source["name"])
                DB.USER_STORE.put_one("55", profile)
                player = SimpleNamespace(id=55, display_name="Test", mention="<@55>", bot=False)
                npc = NPCFighter(9017, "Unknown")
                blade = copy.deepcopy(source)
                boss, gain = unknown.original_bey(phase, blade)
                session = await BattleSession.create(
                    bot=SimpleNamespace(dispatch=lambda *args: None),
                    channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc,
                    blade1=blade, blade2=boss,
                    npc_controller=LeagueOpponent(npc, boss, difficulty="nightmare",
                                                  level=100, hp_gain=gain),
                    payout=False, avatars_enabled=False)
                pk, nk = "55", "9017"
                assert session.blades[nk]["name"] == boss["name"]
                assert session.blades[nk]["stats"] == boss["stats"]
                for round_no, (npc_move, player_move) in enumerate(move_pairs, 1):
                    session.round = round_no
                    session.hp[pk] = session.max_hp_per_player[pk]
                    session.hp[nk] = max(1, int(session.max_hp_per_player[nk] * .35))
                    stamina = session.stamina_manager
                    for key in (pk, nk):
                        stamina.stamina[key] = stamina.cap_for(key)
                    session.moves = {pk: player_move, nk: npc_move}
                    logs = []
                    session.ability.check_awakening_thresholds(logs)
                    session.ability.draciel.begin(session.moves, logs)
                    session.ability.dranzer.begin(session.moves, logs)
                    am = session.attack_manager
                    r2 = am.resolve_pair(nk, pk, npc_move, player_move,
                                         session.blades[nk], session.blades[pk],
                                         effective_stats(session, nk), effective_stats(session, pk))
                    r1 = am.resolve_pair(pk, nk, player_move, npc_move,
                                         session.blades[pk], session.blades[nk],
                                         effective_stats(session, pk), effective_stats(session, nk))
                    am.apply_pair_results(pk, nk, session.blades[pk], session.blades[nk],
                                          player_move, npc_move, *r1[:3], *r2[:3])
                    session.ability.draciel.end(session.moves, logs)
                    session.ability.dranzer.end(session.moves, logs)
                    assert session.blades[nk]["name"] == boss["name"]
                    assert session.blades[nk]["image_url"] == boss["image_url"]
                    assert session.blades[nk]["special_move"]["name"] == "Abyssal Restoration"
                    counts["move_pairs"] += 1
                counts["phase_sessions"] += 1
            except Exception as exc:
                failures.append((source["name"], phase, type(exc).__name__,
                                 str(exc), traceback.format_exc(limit=5)))
    print("ROSTER", len(roster), "COUNTS", dict(counts),
          "UNSUPPORTED", uncovered, "FAILURES", len(failures))
    for failure in failures:
        print(*failure, sep=" | ")
    return bool(failures)


def main():
    # database imports probe MySQL when configured. Refuse to run on a
    # configured host BEFORE importing any bot code or reading secret files.
    root = Path(__file__).resolve().parents[1]
    if os.environ.get("MYSQL_URL") or any((root / p).exists() for p in (".env", "config_local.py")):
        raise SystemExit("Run the audit from an unconfigured, clean checkout.")
    from utils import database as DB
    from utils.userstore import UserStore
    with TemporaryDirectory() as path:
        store = UserStore(str(Path(path) / "audit.db"))
        store.ensure_ready()
        DB.USER_STORE = store
        try:
            return asyncio.run(run(DB))
        finally:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
