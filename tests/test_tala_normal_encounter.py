"""Exercise the actual Winter button, real BattleSession, and event settlement."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs.events import tala_encounter as T


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2, 3])
async def test_tala_button_runs_real_normal_round_and_rewards(monkeypatch, tmp_path, slot):
    from cogs.events.christmas import ChristmasCog
    from cogs.battle.session import BattleSession
    from cogs.battle.boss import boss_battle
    from cogs.battle import wolborg
    from cogs.battle.stability_manager import StabilityManager
    from cogs.battle.attack_manager import AttackManager
    from cogs.avatar.avatar_engine import avatar_engine
    from cogs.casino import casino_wallet
    from cogs.story.story_ai import LeagueOpponent
    from cogs.core.constants import MOVE_DEFENSE, MOVE_ATTACK
    from utils import database as DB
    from utils.userstore import UserStore

    store = UserStore(str(tmp_path / "users.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    monkeypatch.setattr(casino_wallet, "WALLET_FILE", tmp_path / "wallet.json")
    monkeypatch.setattr(T.winter, "load_event_state", lambda: {"override_phase": "active"})
    monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
    avatar_engine.load()

    class Channel:
        def __init__(self):
            self.sent = []

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))
            return SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())

    channel = Channel()
    player = SimpleNamespace(id=101, display_name="Tester", mention="<@101>", bot=False)
    profile = DB._default_profile(str(player.id))
    profile["active_beyblade"] = "Void Longinus"
    profile["inventory"] = ["Void Longinus"]
    store.put_one(str(player.id), profile)
    battle = SimpleNamespace(active_battles={}, pending_picks=set())
    boss = SimpleNamespace(launch=AsyncMock())
    bot = SimpleNamespace(get_cog=lambda name: battle if name == "Battle" else boss)
    cog = ChristmasCog(bot)
    await cog._post_tala_boss_challenge(channel)
    card = channel.sent[0][1]
    assert "IQ" not in card["embed"].description
    assert "Difficulty" not in card["embed"].description
    button = card["view"].children[0]
    assert button.label == "Challenge Tala (1v1)"
    interaction = SimpleNamespace(user=player, channel=channel, message=SimpleNamespace(id=500),
                                  response=SimpleNamespace(defer=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
    task = asyncio.create_task(button.callback(interaction))
    try:
        for _ in range(300):
            s = battle.active_battles.get(player.id)
            if s is not None and s.panel_msg is not None:
                break
            if task.done():
                pytest.fail("Tala encounter ended before creating the normal panel")
            await asyncio.sleep(0.01)
        else:
            pytest.fail("No normal battle panel")
        assert type(s) is BattleSession
        assert not s.payout and not s.ranked
        assert len(s.players) == 2 and s.players[0] is player
        assert s.players[1].display_name == "Tala (Wolborg)"
        assert s.npc_controller.iq == 6
        assert s.npc_controller.difficulty == "nightmare"
        assert s.npc_controller.guards_stability
        assert LeagueOpponent(s.players[1], s.blades[str(T.NPC_ID)], "nightmare").iq == 5
        assert isinstance(s.stability_manager, StabilityManager)
        assert isinstance(s.attack_manager, AttackManager)
        assert "tala" not in boss_battle.BOSSES
        boss.launch.assert_not_awaited()
        npc_key, player_key = str(T.NPC_ID), str(player.id)
        assert s.avatar_cards[npc_key]["id"] == T.AVATAR_ID
        assert s.bit_beast_cards[npc_key]["id"] == T.BIT_BEAST_ID
        assert s.avatar_bonuses[npc_key].hp_flat == 210
        assert wolborg.owned(s, npc_key)
        assert s.moves[npc_key] is not None  # AI has chosen blind
        # A second click cannot join the live session or start another.
        duplicate = SimpleNamespace(user=player, channel=channel, message=interaction.message,
                                    response=SimpleNamespace(defer=AsyncMock()),
                                    followup=SimpleNamespace(send=AsyncMock()))
        await button.callback(duplicate)
        assert "already in a battle" in duplicate.followup.send.await_args.args[0]
        assert battle.active_battles[player.id] is s
        if slot == 1:
            wolborg.get_state(s, npc_key)["permafrost_stacks"] = 4
            await s.npc_controller.choose(s)
            assert wolborg.get_state(s, npc_key)["state"] == "awakened"
        # Exercise each normal signature slot via automatic selection in a real
        # combat round; set just enough energy for the slot under test.
        manager = s.skills_manager
        st = manager.states[npc_key]
        st.blader_energy = manager.get_blader_skills(npc_key)[slot - 1]["cost"]
        st.bit_beast_energy = manager.get_bit_beast_skills(npc_key)[slot - 1]["cost"]
        st.last_charged_turn = s.round
        s.moves[npc_key] = MOVE_ATTACK
        s.moves[player_key] = MOVE_DEFENSE
        hp_before = s.hp[player_key]
        await s._resolve_round()
        assert st.last_skill == slot
        assert st.blader_energy < manager.get_blader_skills(npc_key)[slot - 1]["cost"]
        assert st.bit_beast_energy < manager.get_bit_beast_skills(npc_key)[slot - 1]["cost"]
        assert s.hp[player_key] < hp_before
        rendered = " ".join(str(kw["embed"].to_dict()) if kw.get("embed") else str(args)
                            for args, kw in channel.sent)
        assert "Battle Error" not in rendered
        assert manager.get_blader_skills(npc_key)[slot - 1]["name"] in rendered
        assert manager.get_bit_beast_skills(npc_key)[slot - 1]["name"] in rendered

        # Finish via the real ring-out choke point rather than a boss resolver.
        if not s.finished:
            s.stability_manager.stability[npc_key] = 0
            s.moves[npc_key] = MOVE_ATTACK
            s.moves[player_key] = MOVE_DEFENSE
            await s._resolve_round()
            assert s.finished and s.finish_for(npc_key) == "ringout"
        await asyncio.wait_for(task, 5)
        stored = await DB.get_user(player.id)
        if s.winner_id == player.id:
            assert stored["xmas_2026"]["presents"] == 1
            assert stored["xmas_2026"]["winter_coupons"] == 1
            assert "Winter Champion" in stored["titles"]
            before = stored["coins"]
            await T.grant_victory(player.id, f"tala:500:{player.id}")
            after = await DB.get_user(player.id)
            assert after["coins"] == before
            assert after["xmas_2026"]["presents"] == 1
            assert await casino_wallet.get_balance(player.id) == 1000
        else:
            assert not stored.get("tala_reward_receipts")
        assert not store.get_one(str(T.NPC_ID))
        assert player.id not in battle.active_battles
        assert player.id not in battle.pending_picks
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        store.close()
