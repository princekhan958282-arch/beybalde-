"""Corruption state, physical copy sacrifices, runtime, and real story entry."""
import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, call

import pytest

from utils import corruption_progress as P
from utils import bey_components as BC
from utils.database import get_beyblade
from cogs.battle import corruption as C
from cogs.story import unknown


def profile_with(name="Ace Dragon", count=2):
    p = {"inventory": [name] * count, "active_beyblade": name, "parts": []}
    BC.reconcile(p)
    return p, p["active_bey_instance"]


def mature(profile, iid, now=1):
    bid = P.bey_id({"name": BC.active_instance(profile, get_beyblade(profile["active_beyblade"]))["name"]})
    st, created = P.begin_fusion(profile, iid, bid, now=now)
    assert created
    return st


def test_seven_forms_full_fusion_feeding_and_cs(monkeypatch):
    p, iid = profile_with(count=701)
    st = mature(p, iid)
    assert not P.ready(st, now=P.FUSION_SECONDS)
    assert P.ready(st, now=P.FUSION_SECONDS+1)
    with pytest.raises(P.CorruptionError):
        P.upgrade_form(p, iid, 1, now=2)
    assert len(p["inventory"]) == 701
    assert P.begin_fusion(p, iid, st["bey_id"], now=2)[1] is False
    for old in range(1, 7):
        need = P.FORMS[old].copies
        # Refill storage with exact same definition; reconcile preserves the
        # currently selected original physical instance.
        if P.copies_available(p, st["bey_id"], (iid,)) < need:
            p["inventory"] += [p["active_beyblade"]] * need
            BC.reconcile(p)
        before = len(p["inventory"])
        original = p["active_bey_instance"]
        assert P.upgrade_form(p, iid, old, now=P.FUSION_SECONDS+1) == old+1
        assert len(p["inventory"]) == before-need
        assert p["active_bey_instance"] == original
        assert P.instance(p, iid) is not None
    assert P.form(st).code == "MC" and P.boost_level(st) == 1
    p[P.ESSENCE_KEY] = 450
    for level in range(1, 10):
        assert P.upgrade_boost(p, iid, level, now=P.FUSION_SECONDS+1) == level+1
    assert p[P.ESSENCE_KEY] == 0 and P.boost_level(st) == 10
    with pytest.raises(P.CorruptionError):
        P.ascension(p, iid, now=P.FUSION_SECONDS+1)
    st["exclusive_wins"] = list(P.exclusive_roster())
    p["inventory"] += ["Azeroth Veyrath"] * 5
    BC.reconcile(p)
    assert P.ascension(p, iid, now=P.FUSION_SECONDS+1)
    assert P.form(st).code == "CS" and P.form(st).move_mult == 4
    assert "Azeroth Veyrath" not in p["inventory"]


def test_wrong_copy_never_inherits_and_feeding_is_atomic():
    p, iid = profile_with(count=2)
    st = mature(p, iid)
    other = next(x["instance_id"] for x in p["bey_instances"] if x["instance_id"] != iid)
    assert not P.owned_record(p, other)
    with pytest.raises(P.CorruptionError):
        P.upgrade_form(p, iid, 1, now=P.FUSION_SECONDS+2)
    assert len(p["inventory"]) == 2 and st["form"] == 1
    # Owner transfer doesn't copy progression.
    assert not P.owned_record({"bey_instances": [copy.deepcopy(P.instance(p, iid))]}, iid)


def test_essence_receipts_and_opponent_cooldown():
    p, iid = profile_with()
    st = mature(p, iid, now=0)
    st["form"] = 7
    ts = P.FUSION_SECONDS+1
    bid = next(iter(P.exclusive_roster()))
    kwargs = dict(opponent_bey_id=bid, opponent_key="player:10", mode="ranked", now=ts)
    assert P.record_win(p, iid, receipt="a", **kwargs) == 3
    assert P.record_win(p, iid, receipt="a", **kwargs) == 0
    assert P.record_win(p, iid, receipt="b", **kwargs) == 0
    assert bid in st["exclusive_wins"]
    assert p[P.ESSENCE_KEY] == 3
    assert P.record_win(p, iid, opponent_bey_id=bid, opponent_key="player:10",
                        mode="ranked", receipt="a", now=ts+P.FARM_WINDOW+1) == 0


def test_c_runtime_hits_multiplier_boost_lock_and_expiry(monkeypatch):
    p, iid = profile_with()
    st = mature(p, iid, now=time.time()-P.FUSION_SECONDS-1)
    blade = get_beyblade("Ace Dragon")
    blade["component_snapshot"] = {"instance_id": iid}
    monkeypatch.setattr(C, "has_corruption_access", lambda _: False)
    s = SimpleNamespace(blades={"1": blade}, _prefetch={"1": {"profile": p}},
                        _is_npc=lambda _: False)
    C.init_session(s)
    assert C.state_for(s, "1")["form"] == "C"
    logs = []
    for i in range(9):
        C.record_round_hits(s, "1", "2", "attack", "defense", {"1": 1}, 0, 0, logs)
    assert not C.can_activate_stage1(s, "1")
    C.record_round_hits(s, "1", "2", "attack", "defense", {"1": 1}, 0, 0, logs)
    assert C.activate_stage1(s, "1")[0]
    assert not C.can_activate_stage2(s, "1")
    stats = {"attack": 100, "defense": 100, "stamina": 100}
    C.apply_stats(s, "1", stats)
    assert stats["attack"] == pytest.approx(110)
    assert C.move_multiplier(s, "1") == 2
    assert C.special_damage_multiplier(s, "1") == pytest.approx(2.2)
    C.end_of_turn(s, "1")
    assert C.is_corrupted(s, "1")
    C.end_of_turn(s, "1")
    assert not C.is_corrupted(s, "1")
    assert not C.can_activate_stage1(s, "1")
    st["form"] = 5
    st["boost"] = 10
    C.init_session(s)
    C.state_for(s, "1")["unlocked"] = True
    assert C.activate_stage1(s, "1")[0] and C.activate_stage2(s, "1")[0]
    assert C.stat_multiplier(s, "1") == pytest.approx(1.65*1.7)


@pytest.mark.asyncio
@pytest.mark.parametrize("level,cs,turbo", [(n, False, False) for n in range(1, 8)] + [(7, True, False), (7, True, True)])
async def test_earned_corruption_never_changes_battle_hp(monkeypatch, level, cs, turbo):
    from tools.sim_battle_ticks import build_pvp_session
    from cogs.battle.purification import effective_stats

    p, iid = profile_with()
    record = mature(p, iid, now=time.time()-P.FUSION_SECONDS-1)
    record.update(form=level, cs=cs, cs_turbo=turbo, boost=10)
    monkeypatch.setattr(C, "has_corruption_access", lambda _: False)
    s, _, _, _ = build_pvp_session("Ace Dragon", "Void Longinus")
    key = "1001"
    s.blades[key]["component_snapshot"] = {"instance_id": iid}
    s._prefetch[key] = {"profile": p}
    C.init_session(s)
    state = C.state_for(s, key)
    state["unlocked"] = True
    # Already damaged: activating either stage must not heal, expand the
    # healing cap, or remove existing HP when a form or boost expires.
    cap = s.max_hp_per_player[key]
    s.hp[key] = cap - 25
    health = s.hp[key]
    original = effective_stats(s, key)

    def unchanged_hp():
        assert s.max_hp_per_player[key] == cap
        assert s.hp[key] == health
        s._sync_morph_hp(key)  # Actual round-start/end HP synchronization.
        assert s.max_hp_per_player[key] == cap
        assert s.hp[key] == health

    assert C.activate_stage1(s, key)[0]
    unchanged_hp()
    for stat in ("attack", "defense", "stamina"):
        assert effective_stats(s, key)[stat] == pytest.approx(original[stat] * P.form(record).stat_mult)
    if level >= P.BOOST_UNLOCK:
        assert C.activate_stage2(s, key)[0]
        unchanged_hp()
        assert C.stat_multiplier(s, key) == pytest.approx(P.form(record).stat_mult * 1.7)
    for _ in range(P.form(record).turns):
        C.end_of_turn(s, key)
        unchanged_hp()
    assert not C.is_corrupted(s, key)
    for stat in ("attack", "defense", "stamina"):
        assert effective_stats(s, key)[stat] == pytest.approx(original[stat])


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_at,winning_bey", [
    (None, "Void Longinus"), (None, "Ace Dragon"),
    (0, "Void Longinus"), (3, "Void Longinus"), (4, "Void Longinus"),
])
async def test_story_entry_runs_normal_sessions_and_destroys_only_losing_unknown_copy(monkeypatch, tmp_path, lose_at, winning_bey):
    from cogs.story.story_cog import StoryCog
    from cogs.battle.session import BattleSession
    from cogs.battle import session as S
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.core.constants import MOVE_ATTACK, MOVE_DEFENSE
    from cogs.battle.stability_manager import StabilityManager
    from cogs.battle.boss import boss_battle

    store = UserStore(str(tmp_path/"test.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))

    class Channel:
        def __init__(self): self.sent = []
        async def send(self, *a, **k):
            self.sent.append((a, k))
            return SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())

    p = DB._default_profile("55")
    p["inventory"] = [winning_bey, winning_bey, "Victory Valkyrie"]
    p["active_beyblade"] = winning_bey
    store.put_one("55", p)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False, send=AsyncMock())
    profile = await DB.get_user(55)
    iid = profile["active_bey_instance"]
    others = {e["instance_id"] for e in profile["bey_instances"] if e["instance_id"] != iid}
    channel = Channel()
    battle = SimpleNamespace(active_battles={}, pending_picks=set())
    boss = SimpleNamespace(launch=AsyncMock())
    bot = SimpleNamespace(get_cog=lambda name: battle if name=="Battle" else boss)
    cog = StoryCog(bot)
    interaction = SimpleNamespace(user=player, channel=channel,
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
    # Retired encounter regression: the live menu now launches Unknown Org.
    task = asyncio.create_task(unknown._run_legacy_unknown(cog, interaction))
    seen = []
    try:
        for idx in range(5 if lose_at is None else lose_at+1):
            for _ in range(500):
                session = battle.active_battles.get(55)
                if session and session not in seen and session.panel_msg is not None:
                    break
                if task.done():
                    pytest.fail(f"Encounter stopped at stage {idx+1}: {channel.sent}")
                await asyncio.sleep(.01)
            else:
                pytest.fail("No session started")
            seen.append(session)
            assert type(session) is BattleSession and isinstance(session.stability_manager, StabilityManager)
            assert not session.payout and not session.ranked
            nk, pk = str(session.players[1].id), str(player.id)
            assert session.blades[pk]["component_snapshot"]["instance_id"] == iid
            assert session.npc_controller.key == nk
            if idx < 3:
                assert session.avatars_enabled
                assert session.npc_controller.iq == 5
                assert session.npc_controller.difficulty == "nightmare"
                assert session.blades[nk]["name"] == ("Void Longinus", "Vanish Fafnir", "Galactic Astral")[idx]
                from cogs.story.story_ai import LeagueOpponent, GalacticTrialOpponent
                assert type(session.npc_controller) is (GalacticTrialOpponent if idx == 2 else LeagueOpponent)
                if idx == 2:
                    assert session.moves[nk] in (MOVE_ATTACK, "charge", "special")
                    assert session.blades[nk]["id"] == "BB169"
                    assert session.blades[nk]["special_move"]["name"] == "Galactic Meteor Shower"
                    assert [ab["name"] for ab in session.blades[nk]["abilities"]] == [
                        "Nebula Resonance", "Event Horizon", "Galactic Rift Slash"]
                _, _, _, avatar_id, bit_beast_id = unknown.TRIALS[idx]
                assert session.avatar_cards[nk]["id"] == avatar_id
                assert session.bit_beast_cards[nk]["id"] == bit_beast_id
                manager = session.skills_manager
                st = manager.states[nk]
                slot = {None: 1, 0: 1, 3: 2, 4: 3}[lose_at]
                bs = manager.get_blader_skills(nk)[slot - 1]
                bb = manager.get_bit_beast_skills(nk)[slot - 1]
                assert bs["name"] == session.avatar_cards[nk]["skills"][slot - 1]["name"]
                assert bb["name"] == session.bit_beast_cards[nk]["skills"][slot - 1]["name"]
                st.blader_energy = bs["cost"]
                st.bit_beast_energy = bb["cost"]
                st.last_charged_turn = session.round
                # Validate the authored slots independently of the AI policy.
                assert manager.select_blader_skill(nk, slot)[0]
                assert manager.select_bit_beast_skill(nk, slot)[0]
                logs = []
                manager.begin_round(logs)
                assert st.last_skill == slot and st.blader_energy == 0
                assert st.bit_beast_energy == 0
                assert bs["name"] in " ".join(logs)
                assert bb["name"] in " ".join(logs)
            if idx == 3:
                assert session.npc_controller.iq == 6 and session.npc_controller.iq_label == "Grandmaster Pro"
                assert session.blades[nk]["name"] == unknown.BASE["name"]
                assert session.blades[nk]["stats"] == unknown.BASE["stats"]
                assert session.max_hp_per_player[nk] == int(6150 * 1.033)
                if winning_bey == "Void Longinus":
                    assert session.blades[nk]["abilities"] == session.blades[pk]["abilities"]
                else:
                    # Ace Dragon's signature finisher is intentionally not copied.
                    assert session.blades[nk]["abilities"] == unknown.original_bey(idx-2, session.blades[pk])[0]["abilities"]
            if idx == 4:
                assert session.npc_controller.iq == 6 and session.npc_controller.iq_label == "Grandmaster Pro"
                assert session.blades[nk]["name"] == unknown.CORRUPTED["name"]
                assert session.blades[nk]["stats"] == unknown.CORRUPTED["stats"]
                assert session.max_hp_per_player[nk] == int(12300 * 1.033)
                if winning_bey == "Void Longinus":
                    assert session.blades[nk]["abilities"] == session.blades[pk]["abilities"]
                else:
                    # Ace Dragon's signature finisher is intentionally not copied.
                    assert session.blades[nk]["abilities"] == unknown.original_bey(idx-2, session.blades[pk])[0]["abilities"]
                assert session.hp[pk] == pytest.approx(session.max_hp_per_player[pk]*.75, abs=2)
                assert session.stamina_manager.stamina[pk] == pytest.approx(session.stamina_manager.cap_for(pk)*.75, abs=.01)
                assert session.stability_manager.stability[pk] == pytest.approx(session.stability_manager.max[pk]*.75, abs=1)
                assert not P.owned_record(await DB.get_user(55), iid)
            if idx == 3 and winning_bey == "Void Longinus":
                # Normal attack hits trigger the authored rule through the
                # shared AbilityEngine. Avoid randomness from NPC move choice.
                from cogs.core.constants import MOVE_STAMINA
                before_hp = session.hp[pk]
                session.hp[pk] = 50_000  # isolate the copied rule from Unknown's lethal raw attack
                session.moves[pk] = MOVE_STAMINA
                session.moves[nk] = MOVE_ATTACK
                with patch.object(session.stability_manager, "_apply",
                                  wraps=session.stability_manager._apply) as apply:
                    await session._resolve_round()
                    assert call(pk, -15) in apply.call_args_list
                assert not session.finished, (idx, session.hp, session.stamina_manager.stamina, session.stability_manager.stability, session.winner_id, session.finish_for(pk), session.finish_for(nk))
                session.hp[pk] = before_hp
            if idx == 3:
                session.hp[pk] = session.max_hp_per_player[pk]//2
                session.stamina_manager.stamina[pk] = session.stamina_manager.cap_for(pk)/2
                session.stability_manager.stability[pk] = session.stability_manager.max[pk]//2
            # A normal ring-out via the real resolver proves it uses the
            # actual stability/finish path, not a separate boss simulator.
            target = pk if lose_at == idx else nk
            session.stability_manager.stability[target] = 0
            session.moves[pk] = MOVE_DEFENSE
            session.moves[nk] = MOVE_ATTACK
            await session._resolve_round()
            assert session.finished and session.finish_for(target) == "ringout"
        await asyncio.wait_for(task, 5)
        current = await DB.get_user(55)
        state = P.owned_record(current, iid)
        assert not P.risk_instance(current)
        assert others <= {e["instance_id"] for e in current["bey_instances"]}
        if lose_at is not None:
            assert state is None
            if lose_at >= 3:
                assert P.instance(current, iid) is None
                assert current["inventory"].count("Void Longinus") == 1
                assert current["active_bey_instance"] != iid
            else:
                assert P.instance(current, iid) is not None
        else:
            assert P.instance(current, iid) is not None
            embeds = [k["embed"] for _, k in channel.sent if "embed" in k]
            if winning_bey == "Void Longinus":
                assert state is None and current["inventory"].count(winning_bey) == 2
                assert any("Corruption Rejected" in (e.title or "") and
                           P.rejection_dialogue(P.bey_id({"name": winning_bey})) in e.description
                           for e in embeds)
                assert not any(e.title == "Corruption inherited" for e in embeds)
                player.send.assert_awaited_once()
                dm = player.send.await_args.kwargs["embed"]
                assert "Corruption Rejected" in dm.title
                assert P.rejection_dialogue(P.bey_id({"name": winning_bey})) in dm.description
                assert not current.get(P.REJECTION_NOTICES)
            else:
                assert state and P.fusion_ready_at(state) >= time.time()+P.FUSION_SECONDS-5
                assert P.form(state).code == "C"
                player.send.assert_not_awaited()
                assert any(e.title == "Corruption inherited" and "24-hour fusion" in e.description
                           for e in embeds)
        boss.launch.assert_not_awaited()
        assert not store.get_one("9017")
        assert 55 not in battle.active_battles and 55 not in battle.pending_picks
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        store.close()


@pytest.mark.asyncio
async def test_actual_pvp_win_awards_essence_and_forfeit_never_does(monkeypatch, tmp_path):
    from cogs.battle.session import BattleSession
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.core.constants import MOVE_DEFENSE, MOVE_ATTACK

    store = UserStore(str(tmp_path/"pvp.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))

    class Channel:
        guild = None
        async def send(self, *a, **k):
            return SimpleNamespace(edit=AsyncMock())

    p1 = DB._default_profile("101")
    p1["inventory"] = ["Ace Dragon"]
    p1["active_beyblade"] = "Ace Dragon"
    BC.reconcile(p1)
    iid = p1["active_bey_instance"]
    P.begin_fusion(p1, iid, P.bey_id(get_beyblade("Ace Dragon")), now=0)
    store.put_one("101", p1)
    p2 = DB._default_profile("102")
    p2["inventory"] = ["Void Longinus"]
    p2["active_beyblade"] = "Void Longinus"
    store.put_one("102", p2)
    def player(uid):
        return SimpleNamespace(id=uid, display_name=str(uid), mention=f"<@{uid}>", bot=False)
    try:
        for forfeited in (True, False):
            s = await BattleSession.create(bot=SimpleNamespace(dispatch=lambda *args: None),
                channel=Channel(), p1=player(101), p2=player(102),
                blade1=get_beyblade("Ace Dragon"), blade2=get_beyblade("Void Longinus"))
            assert C.state_for(s, "101")["instance_id"] == iid
            s.corruption_forfeit = forfeited
            s.stability_manager.stability["102"] = 0
            s.moves.update({"101": MOVE_DEFENSE, "102": MOVE_ATTACK})
            await s._resolve_round()
            assert s.winner_id == 101
            assert (await DB.get_user(101)).get(P.ESSENCE_KEY, 0) == (0 if forfeited else 1)
        # Victory receipts also survive stale profile writes from other cogs.
        stale = copy.deepcopy(p1)
        await DB.update_user(101, stale)
        assert (await DB.get_user(101))[P.ESSENCE_KEY] == 1
    finally:
        store.close()


def test_corruption_aura_is_opt_in_and_scales_with_form():
    from utils.image_generator import render_battle_card
    left = {"name": "Player", "blade": "Victory Valkyrie", "hp": 2000, "max_hp": 2000}
    right = {"name": "Unknown", "blade": "Abyss Revenant", "hp": 2000, "max_hp": 2000}
    normal = render_battle_card(1, left, right).getvalue()
    c = render_battle_card(1, left | {"corruption_aura": "C"}, right).getvalue()
    mc = render_battle_card(1, left | {"corruption_aura": "MC"}, right).getvalue()
    assert normal != c != mc and normal != mc


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fused", "pending", "unowned", "wrong_copy", "wrong_bey", "custom", "dm"])
async def test_info_corruption_is_private_and_bound_to_equipped_copy(monkeypatch, case):
    import discord
    from contextlib import asynccontextmanager
    from cogs.economy import profile as info
    from cogs.story import corruption_panel as panel
    from cogs.battle.boss import boss_copy
    from utils import loadout

    p, iid = profile_with()
    if case != "unowned":
        mature(p, iid, now=time.time() if case == "pending" else time.time()-P.FUSION_SECONDS-1)
    if case == "wrong_copy":
        p["active_bey_instance"] = next(x["instance_id"] for x in p["bey_instances"]
                                        if x["instance_id"] != iid)
    if case == "custom":
        p["active_custom_bey"] = True
    blade = get_beyblade("Vanish Fafnir" if case == "wrong_bey" else "Ace Dragon")
    blade["component_snapshot"] = {"instance_id": p["active_bey_instance"]}
    monkeypatch.setattr(boss_copy, "equipped_blade", AsyncMock(return_value=(blade, None)))
    monkeypatch.setattr(loadout, "effective_blade", AsyncMock(return_value=(blade, {}, None)))
    monkeypatch.setattr(info, "get_user", AsyncMock(return_value=p))
    monkeypatch.setattr(panel, "get_user", AsyncMock(return_value=p))
    monkeypatch.setattr(info.info_card, "render_info_card", AsyncMock(return_value=None))
    monkeypatch.setattr(info, "_viewer_parts", AsyncMock(return_value=None))
    monkeypatch.setattr(info, "build_beypedia_embed",
                        AsyncMock(return_value=discord.Embed(title="Normal Bey info")))
    story = SimpleNamespace()
    cog = info.ProfileCog(SimpleNamespace(get_cog=lambda name: story))
    user = SimpleNamespace(id=55, send=AsyncMock())
    @asynccontextmanager
    async def typing():
        yield
    ctx = SimpleNamespace(author=user, guild=None if case == "dm" else object(),
                          send=AsyncMock(), typing=typing)
    await info.ProfileCog.beypedia.callback(cog, ctx)
    # The normal card remains identical to all public observers.
    normal = ctx.send.await_args_list[0].kwargs
    assert normal["embed"].title == "Normal Bey info"
    assert normal["view"] is None
    if case not in ("fused", "dm"):
        assert ctx.send.await_count == 1
        user.send.assert_not_awaited()
        return
    if case == "fused":
        assert ctx.send.await_count == 1
        user.send.assert_awaited_once()
        secret = user.send.await_args.kwargs
    else:
        assert ctx.send.await_count == 2
        user.send.assert_not_awaited()
        secret = ctx.send.await_args.kwargs
    entry = secret["view"]
    assert entry.iid == iid and entry.open_panel.label == "Corruption"
    # A copied/stale link cannot disclose another player's progression.
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    other = SimpleNamespace(user=SimpleNamespace(id=66), response=response,
                            edit_original_response=AsyncMock())
    await entry.open_panel.callback(other)
    other.edit_original_response.assert_not_awaited()
    response.send_message.assert_awaited_once()
    response.defer.assert_not_awaited()
    owner = SimpleNamespace(user=user, response=response, edit_original_response=AsyncMock(),
                            followup=SimpleNamespace(send=AsyncMock()))
    await entry.open_panel.callback(owner)
    menu = owner.edit_original_response.await_args.kwargs["view"]
    assert menu.iid == iid
    assert menu.feed.label == "Corruption Upgrade" and not menu.feed.disabled
    assert menu.boost.label == "Corruption Boost Upgrade" and menu.boost.disabled
    p["active_bey_instance"] = next(x["instance_id"] for x in p["bey_instances"]
                                    if x["instance_id"] != iid)
    # Each button validates the current copy AFTER acknowledging Discord.
    await menu.feed.callback(owner)
    assert "Equip the fused Bey" in owner.followup.send.await_args.args[0]
    owner.edit_original_response.reset_mock()
    await entry.open_panel.callback(owner)
    owner.edit_original_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_hidden_corruption_shortcut_only_replies_privately(monkeypatch):
    from cogs.story import story_cog
    from cogs.story import corruption_panel as panel
    p, iid = profile_with()
    monkeypatch.setattr(story_cog, "get_user", AsyncMock(return_value=p))
    user = SimpleNamespace(id=55, send=AsyncMock())
    ctx = SimpleNamespace(author=user, guild=object(), send=AsyncMock())
    cog = story_cog.StoryCog(SimpleNamespace())
    assert cog.corruption.hidden
    await cog.corruption.callback(cog, ctx)
    user.send.assert_not_awaited()
    ctx.send.assert_not_awaited()
    mature(p, iid, now=time.time())
    await cog.corruption.callback(cog, ctx)
    ctx.send.assert_not_awaited()
    user.send.assert_awaited_once()
    menu = user.send.await_args.kwargs["view"]
    assert menu.feed.disabled and menu.boost.disabled
    assert user.send.await_args.kwargs["embed"].fields[0].name == "Fusion"


@pytest.mark.asyncio
async def test_unknown_special_critical_resistance_and_damage_in_normal_engine(monkeypatch, tmp_path):
    from cogs.battle.session import BattleSession
    from cogs.battle import unknown_rules as U
    from cogs.story.story_ai import LeagueOpponent
    from cogs.story.story_match import NPCFighter
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.core.constants import MOVE_ATTACK, MOVE_STAMINA, MOVE_SPECIAL
    from utils.image_generator import _blade_art
    import random
    monkeypatch.setattr(random, "random", lambda: 1.0)

    store = UserStore(str(tmp_path/"kit.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    p = DB._default_profile("55")
    p["inventory"] = ["Victory Valkyrie"]
    p["active_beyblade"] = "Victory Valkyrie"
    store.put_one("55", p)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False)
    npc = NPCFighter(9017, "Unknown")
    blade = copy.deepcopy(get_beyblade("Victory Valkyrie"))
    blade["abilities"] = []
    boss, gain = unknown.original_bey(1, blade)
    try:
        s = await BattleSession.create(bot=SimpleNamespace(dispatch=lambda *a: None),
            channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc, blade1=blade,
            blade2=boss, npc_controller=LeagueOpponent(npc, boss, difficulty="nightmare", level=100, hp_gain=gain),
            payout=False, avatars_enabled=False)
        pk, nk = "55", "9017"
        s.moves[pk] = s.moves[nk] = MOVE_ATTACK
        eng = s.ability
        # Main engine (not a unit-only duplicate calculator).
        def hit(actor, target):
            return eng.apply(actor, target, s.blades[actor], s.blades[target],
                             MOVE_ATTACK, "win", 100, 0)[0]
        assert hit(nk, pk) == 150
        assert hit(pk, nk) == 100
        s.type_gimmicks.states[pk].critical_strike_active = True
        assert hit(pk, nk) == 300
        s.type_gimmicks.states[pk].critical_strike_active = False
        s.attack_manager._active_crit_hits[pk] = (2.0, .30, False)
        assert hit(pk, nk) == 340

        # Skill-specific resistance: 30% becomes 15%; exclusive Crit Hit
        # restores the full 30% before its own defense ignore.
        stats = U.shred_stats(s, nk, {"defense": 400}, .30)
        assert stats["defense"] == pytest.approx(340)
        assert s.attack_manager._apply_def_ignore_to_ostats(nk, stats, .30)["defense"] == pytest.approx(196)
        assert U.shred_stats(s, pk, {"defense": 400}, .30)["defense"] == pytest.approx(280)
        s.status.add_buff(nk, "defense", -10, 3, avatar_skill=True)
        assert s.status.get_buff_bonus(nk, "defense") == -5
        assert U.with_full_skill_debuffs(s, nk, {"defense": 395})["_unknown_full_defense"] == 390
        s.status.add_buff(nk, "defense", -10, 3)  # ordinary Bey ability not resisted
        assert s.status.get_buff_bonus(nk, "defense") == -15

        s.round = 5
        s.hp[nk] = s.max_hp_per_player[nk]-500
        before = s.hp[nk]
        s.moves[nk], s.moves[pk] = MOVE_SPECIAL, MOVE_STAMINA
        # The normal Balance-type/round modifiers still apply to the printed
        # 280 damage; compare the same engine hit without Unknown's boost.
        s.blades[nk]["story_unknown"] = False
        normal_damage, _, _, _ = s.attack_manager.resolve_pair(nk, pk, MOVE_SPECIAL, MOVE_STAMINA,
            s.blades[nk], s.blades[pk], s.battle_stats[nk], s.battle_stats[pk])
        s.blades[nk]["story_unknown"] = True
        damage, _, _, logs = s.attack_manager.resolve_pair(nk, pk, MOVE_SPECIAL, MOVE_STAMINA,
            s.blades[nk], s.blades[pk], s.battle_stats[nk], s.battle_stats[pk])
        assert damage == pytest.approx(normal_damage * 1.5, abs=1), logs
        assert s.hp[nk] == before+299
        assert any("3 turns" in line for line in logs)
        for turn in (5, 6, 7, 8):
            s.round = turn
            blocked = U.stamina_heal_blocked(s, pk)
            assert blocked == (turn < 8)
            s.hp[pk] = 100
            s.stamina_manager.apply_stamina_action(pk, s.hp, s.type_mods[pk],
                max_hp=s.max_hp_per_player[pk], gimmicks=s.type_gimmicks,
                no_hp_heal=blocked)
            assert (s.hp[pk] == 100) == blocked
        assert _blade_art("Unknown", 420) is not None
        assert _blade_art("Unknown CM", 420) is not None
        assert get_beyblade("Unknown") is None
    finally:
        store.close()


def test_unknown_destroy_exact_copy_is_idempotent_and_deck_safe():
    from utils.bey_deck import get_deck_slots, set_deck_slot
    p, iid = profile_with(name="Victory Valkyrie", count=3)
    p["inventory"].append("Vanish Fafnir")
    BC.reconcile(p)
    spare = {e["instance_id"] for e in p["bey_instances"] if e["instance_id"] != iid}
    set_deck_slot(p, 1, bey_name="Vanish Fafnir")
    parts = copy.deepcopy(p["part_instances"])
    bid = P.bey_id({"name": "Victory Valkyrie"})
    assert P.destroy_losing_bey(p, iid, "wrong") is None
    assert P.destroy_losing_bey(p, iid, bid) == "Victory Valkyrie"
    assert P.destroy_losing_bey(p, iid, bid) is None
    assert {e["instance_id"] for e in p["bey_instances"]} == spare
    slots = [s for s in get_deck_slots(p) if s]
    assert all(s["id"] != iid for s in slots)
    assert any(s["name"] == "Vanish Fafnir" for s in slots)
    assert p["part_instances"] == parts
    assert p[P.REVISION] == 1


@pytest.mark.asyncio
async def test_unknown_risk_lock_blocks_trade_and_stale_inventory_writes(monkeypatch, tmp_path):
    from utils import database as DB
    from utils.userstore import UserStore
    from utils.bey_components import EquipmentError, detach_bey
    store = UserStore(str(tmp_path/"risk.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    p = DB._default_profile("55")
    p["inventory"] = ["Victory Valkyrie", "Victory Valkyrie"]
    p["active_beyblade"] = "Victory Valkyrie"
    store.put_one("55", p)
    try:
        stale = await DB.get_user(55)
        iid = stale["active_bey_instance"]
        other = next(e["instance_id"] for e in stale["bey_instances"] if e["instance_id"] != iid)
        bid = P.bey_id({"name": "Victory Valkyrie"})
        await DB.mutate_user(55, lambda p: P.reserve_risk(p, iid, bid, "attempt"))
        with pytest.raises(EquipmentError):
            await DB.mutate_user(55, lambda p: detach_bey(p, iid))
        # Species-based sell can remove the spare, never the locked copy.
        removed = await DB.mutate_user(55, lambda p: detach_bey(p, "Victory Valkyrie"))
        assert removed["bey_instance"]["instance_id"] == other
        with pytest.raises(EquipmentError):
            await DB.mutate_user(55, lambda p: detach_bey(p, "Victory Valkyrie"))
        before = await DB.get_user(55)
        stale["inventory"] = []
        with pytest.raises(EquipmentError):
            await DB.update_user(55, stale)
        current = await DB.get_user(55)
        assert current["inventory"] == before["inventory"] and P.risk_instance(current) == iid
        with pytest.raises(P.CorruptionError):
            await DB.mutate_user(55, lambda p: P.destroy_losing_bey(p, iid, bid, token="wrong"))
        assert await DB.mutate_user(55, lambda p: P.destroy_losing_bey(p, iid, bid, token="attempt"))
        current = await DB.get_user(55)
        assert not current["inventory"] and not P.risk_instance(current)
        assert P.destroy_losing_bey(current, iid, bid, token="attempt") is None
    finally:
        store.close()


def test_generic_duplicate_removal_preserves_fused_physical_identity_and_expired_lock():
    p, iid = profile_with(count=2)
    st = mature(p, iid, now=0)
    p["inventory"].pop()
    BC.reconcile(p)
    assert P.owned_record(p, iid) is st
    # A crashed encounter cannot lock a copy forever.
    q, qid = profile_with(name="Victory Valkyrie")
    P.reserve_risk(q, qid, P.bey_id({"name":"Victory Valkyrie"}), "expired", now=0)
    assert P.risk_instance(q, now=P.RISK_SECONDS+1) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_name,kit", [
    ("Dranzer G","dranzer"), ("Draciel V2","draciel"), ("Wolborg (ウルボーグ)","wolborg"),
    ("Prime Whisper","evolve"), ("Ace Dragon","burst"),
])
async def test_unknown_copies_native_passives_without_stealing_special_or_identity(monkeypatch, tmp_path, source_name, kit):
    from cogs.battle.session import BattleSession
    from cogs.battle import wolborg
    from cogs.story.story_ai import LeagueOpponent
    from cogs.story.story_match import NPCFighter
    from cogs.battle.purification import effective_stats
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.core.constants import MOVE_ATTACK, MOVE_DEFENSE, MOVE_SPECIAL, MOVE_STAMINA
    store = UserStore(str(tmp_path/"native.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    source = get_beyblade(source_name)
    assert source
    p = DB._default_profile("55")
    p["inventory"] = [source["name"]]
    p["active_beyblade"] = source["name"]
    store.put_one("55", p)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False)
    npc = NPCFighter(9017, "Unknown")
    boss, gain = unknown.original_bey(2, source)
    try:
        s = await BattleSession.create(bot=SimpleNamespace(dispatch=lambda *a: None),
            channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc, blade1=source,
            blade2=boss, npc_controller=LeagueOpponent(npc,boss,difficulty="nightmare",level=100,hp_gain=gain),
            payout=False, avatars_enabled=False)
        pk,nk="55","9017"
        s.moves = {pk:MOVE_ATTACK,nk:MOVE_DEFENSE}
        s.ability.draciel.begin(s.moves,[])
        s.ability.dranzer.begin(s.moves,[])
        if kit == "dranzer":
            assert s.ability.dranzer.owned(nk) == "G"
            s.moves[nk] = MOVE_ATTACK
            s.ability.dranzer.committed(nk,pk,MOVE_ATTACK,100)
            s.ability.dranzer.end(s.moves,[])
            assert s.ability.dranzer.states[nk]["gravity"] == 1
        elif kit == "draciel":
            assert s.ability.draciel.owned(nk) == "V2"
            s.ability.draciel.committed(pk,nk,MOVE_ATTACK,100)
            s.ability.draciel.end(s.moves,[])
            assert s.ability.draciel.states[nk]["shell"] == 1
        elif kit == "wolborg":
            assert wolborg.owned(s,nk) and not wolborg.is_wolborg(s.blades[nk])
            for _ in range(4):
                wolborg.add_stack(s,nk,[])
            assert wolborg.get_state(s,nk)["permafrost_stacks"] == 4
            assert not wolborg.can_awaken(s,nk)
        elif kit == "evolve":
            s.hp[nk] = int(s.max_hp_per_player[nk]*.3)
            s.ability.check_awakening_thresholds([])
            assert s.status.get_buff_bonus(nk,"attack") >= 100
            assert s.blades[nk]["name"] == unknown.CORRUPTED["name"]
            assert s.blades[nk]["image_url"] == unknown.CORRUPTED["image_url"]
        else:
            assert not any(op.get("op")=="burst_finisher"
                for ab in s.blades[nk]["abilities"] for r in ab.get("rules",[]) for op in r.get("do",[]))
            assert any(op.get("op")=="burst_finisher"
                for ab in source["abilities"] for r in ab.get("rules",[]) for op in r.get("do",[]))
        s.round = 2
        s.moves = {pk:MOVE_STAMINA,nk:MOVE_SPECIAL}
        s.ability.draciel.begin(s.moves,[]);s.ability.dranzer.begin(s.moves,[])
        assert not s.ability.draciel.active(nk) and nk not in s.ability.dranzer.specials
        s.hp[nk] = s.max_hp_per_player[nk]-500
        damage, _, _, logs = s.attack_manager.resolve_pair(nk,pk,MOVE_SPECIAL,MOVE_STAMINA,
            s.blades[nk],s.blades[pk],effective_stats(s,nk),effective_stats(s,pk))
        assert damage>0 and any("Abyssal Restoration" in l for l in logs)
        assert s.blades[nk]["name"]=="Unknown CM"
        assert s.blades[nk]["special_move"]["name"]=="Abyssal Restoration"
    finally:
        store.close()


def test_corruption_counts_individual_landed_hits_not_projected_counters():
    from cogs.battle.attack_manager import AttackManager
    p,iid=profile_with()
    mature(p,iid,now=0)
    blade=get_beyblade("Ace Dragon")
    blade["component_snapshot"]={"instance_id":iid}
    s=SimpleNamespace(blades={"1":blade},_prefetch={"1":{"profile":p}},_is_npc=lambda k:False)
    C.init_session(s)
    assert AttackManager._landed_hit_count(80,[40,40,40])==2
    assert AttackManager._landed_hit_count(0,[40,40])==0
    C.record_round_hits(s,"1","2","special","defense",{"1":80,"2":0},99,99,[],
                     landed_hits={"1":2,"2":0},landed_counters={"1":0,"2":0})
    assert C.state_for(s,"1")["hits_count"]==2


@pytest.mark.asyncio
@pytest.mark.parametrize("equipped", [True, False])
async def test_iq5_chooses_both_skill_pools_in_normal_combat(monkeypatch, tmp_path, equipped):
    from cogs.battle.session import BattleSession
    from cogs.story.story_ai import LeagueOpponent
    from cogs.story.story_match import NPCFighter
    from cogs.core.constants import MOVE_ATTACK, MOVE_SPECIAL, MOVE_STAMINA, MOVE_DEFENSE
    from utils import database as DB
    from utils.userstore import UserStore

    store = UserStore(str(tmp_path / "iq5.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    monkeypatch.setattr(BattleSession, "_battle_card_file", AsyncMock(return_value=None))
    p = DB._default_profile("55")
    p.update(active_beyblade="Victory Valkyrie", inventory=["Victory Valkyrie"])
    store.put_one("55", p)
    player = SimpleNamespace(id=55, display_name="Tester", mention="<@55>", bot=False)
    npc = NPCFighter(9017, "Trial")
    blade = DB.get_beyblade("Void Longinus")
    ctrl = LeagueOpponent(npc, blade, "nightmare",
                          avatar_id="avatar_x003" if equipped else None,
                          bit_beast_id="avatar_bb_dragoon" if equipped else None)
    session = await BattleSession.create(
        bot=SimpleNamespace(dispatch=lambda *a: None),
        channel=SimpleNamespace(send=AsyncMock()), p1=player, p2=npc,
        blade1=DB.get_beyblade("Victory Valkyrie"), blade2=blade,
        npc_controller=ctrl, payout=False, avatars_enabled=True)
    nk, pk = "9017", "55"
    try:
        manager = session.skills_manager
        st = manager.states[nk]
        # The signature Special buff shouldn't fire on Stamina. The choice
        # is blind to the player's current move.
        session.moves = {nk: MOVE_STAMINA, pk: MOVE_ATTACK}
        if equipped:
            assert manager._iq5_skill_slot(nk, bit_beast=False) != 3
            session.moves[nk] = MOVE_SPECIAL
            assert manager._iq5_skill_slot(nk, bit_beast=False) == 3
            session.moves[nk] = MOVE_ATTACK
            st.bit_beast_energy = 30
            assert manager._iq5_skill_slot(nk, bit_beast=True) is None
            session.hp[nk] = int(session.max_hp_per_player[nk] * .3)
            assert manager._iq5_skill_slot(nk, bit_beast=True) == 1
            session.hp[nk] = session.max_hp_per_player[nk]
        session.moves = {nk: MOVE_ATTACK, pk: MOVE_DEFENSE}
        st.bit_beast_energy = 100
        st.last_charged_turn = session.round
        choice = manager._iq5_skill_slot(nk, bit_beast=False)
        bb_choice = manager._iq5_skill_slot(nk, bit_beast=True)
        session.moves[pk] = MOVE_ATTACK
        assert choice == manager._iq5_skill_slot(nk, bit_beast=False)
        assert bb_choice == manager._iq5_skill_slot(nk, bit_beast=True)
        assert choice and bb_choice
        session.moves[pk] = MOVE_DEFENSE
        logs = []
        manager.begin_round(logs)
        assert st.last_skill == choice and st.blader_energy < 100
        assert st.bit_beast_energy < 100
        assert manager.get_blader_skills(nk)[choice-1]["name"] in " ".join(logs)
        assert manager.get_bit_beast_skills(nk)[bb_choice-1]["name"] in " ".join(logs)
        assert manager.states[pk].blader_energy == 100
    finally:
        store.close()


@pytest.mark.parametrize("name", [
    "Void Longinus", "Bloody Longinus", "Guilty Longinus", "Rage Longinus",
    "Nightmare Longinus", "Lost Longinus", "Deathscyth Longinus", "Strike Longinus",
    "Azeroth Veyrath", "Victory Valkyrie", "Victory Valkyrie X", "Vanish Fafnir",
    "Drain Fafnir", "Drain Fafnir (Black Edition)", "Geist Fafnir",
    "LIONHEART SOVEREIGN org", "NEMESIS ÆTHERION org", "Astral Valkyrie — Starbreaker",
    "Astral Valkyrie — Skyrend", "Ultimate Valkyrie", "Dark Strike Valkyrie",
    "Silver Valkyrie", "Radiant Valkyrie", "Savior Valkyrie", "Cyclone Valkyrie",
    "Cyber Valkyrie", "Cho-Z Valkyrie", "Brave Valkyrie", "Black Valkyrie",
    "Black Brave Valkyrie",
])
def test_rejected_families_cannot_start_fusion(name):
    p, iid = profile_with(name)
    bid = P.bey_id({"name": name})
    before = copy.deepcopy(p)
    assert P.rejection_dialogue(bid)
    with pytest.raises(P.CorruptionRejected) as exc:
        P.begin_fusion(p, iid, bid, now=123)
    assert str(exc.value) == P.rejection_dialogue(name)
    assert p == before
    assert P.owned_record(p, iid) is None


def test_rejection_dialogue_is_unique_per_family_and_ordinary_beys_unaffected():
    names = ["Void Longinus", "Azeroth Veyrath", "Brave Valkyrie", "Vanish Fafnir",
             "LIONHEART SOVEREIGN org", "NEMESIS ÆTHERION org"]
    assert len({P.rejection_dialogue(name) for name in names}) == 6
    for name in ("Ace Dragon", "Storm Spriggan", "Galactic Astral", "Prime Whisper", "Twin Nemesis"):
        assert P.rejection_dialogue(name) is None


def test_fusion_24h_and_legacy_deadlines_shortened_without_revoking_existing_records():
    start = 1000
    p, iid = profile_with()
    st = mature(p, iid, now=start)
    assert P.FUSION_SECONDS == 86400
    assert st["ready_at"] == P.fusion_ready_at(st) == start + 86400
    assert not P.ready(st, now=start+86399)
    assert P.ready(st, now=start+86400)
    legacy, old_iid = profile_with("Void Longinus")
    old = {"bey_id": P.bey_id({"name": "Void Longinus"}), "ready_at": start+172800,
           "form": 2, "boost": 0, "cs": False, "exclusive_wins": []}
    legacy[P.KEY] = {old_iid: old}
    assert P.fusion_ready_at(old) == start+86400
    assert not P.ready(old, now=start+86399)
    assert P.ready(old, now=start+86400)
    assert P.owned_record(legacy, old_iid) is old
    assert P.begin_fusion(legacy, old_iid, old["bey_id"], now=start+90000) == (old, False)
    assert old["form"] == 2 and old["ready_at"] == start+172800


@pytest.mark.parametrize("name", [
    "Ultimate Valkyrie (Black Edition)", "Ultimate Dark Valkyrie",
])
def test_allowed_valkyrie_exceptions_can_fuse(name):
    p, iid = profile_with(name)
    bid = P.bey_id({"name": name})
    assert P.rejection_dialogue(bid) is None
    state, created = P.begin_fusion(p, iid, bid, now=1000)
    assert created and state["bey_id"] == bid
    assert not P.ready(state, now=1000+86399)
    assert P.ready(state, now=1000+86400)


@pytest.mark.asyncio
async def test_fusion_dm_worker_waits_until_ready_and_survives_restart(monkeypatch, tmp_path):
    from cogs.story.corruption_notifications import CorruptionNotifications
    from utils import database as DB
    from utils.userstore import UserStore

    path = str(tmp_path / "fusion-notices.db")
    store = UserStore(path)
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    uid = 55
    p = DB._default_profile(str(uid))
    p.update(inventory=["Ace Dragon", "Ace Dragon"], active_beyblade="Ace Dragon")
    BC.reconcile(p)
    iid, pending_iid = [e["instance_id"] for e in p["bey_instances"]]
    bid = P.bey_id({"name": "Ace Dragon"})
    now = time.time()
    P.begin_fusion(p, iid, bid, now=now-P.FUSION_SECONDS-10)
    P.begin_fusion(p, pending_iid, bid, now=now)
    store.put_one(str(uid), p)
    dm = AsyncMock(side_effect=[RuntimeError("temporary Discord outage"), None, None])
    bot = SimpleNamespace(get_user=lambda u: SimpleNamespace(send=dm), fetch_user=AsyncMock())
    try:
        # Failure is retried; it never changes the actual form or its deadline.
        await CorruptionNotifications(bot).poll()
        assert dm.await_count == 1
        stale = await DB.get_user(uid)
        assert not P.owned_record(stale, iid).get(P.FUSION_NOTICE_STATUS)
        assert P.ready(P.owned_record(stale, iid))
        store.close()
        store = UserStore(path)
        store.ensure_ready()
        monkeypatch.setattr(DB, "USER_STORE", store)
        notifier = CorruptionNotifications(bot)
        await asyncio.gather(notifier.poll(), notifier.poll())
        assert dm.await_count == 2
        message = dm.await_args.kwargs["embed"]
        assert message.title == "🌑 Corruption fusion complete"
        assert "Ace Dragon" in message.description and "**C**" in message.description
        current = await DB.get_user(uid)
        assert P.owned_record(current, iid)[P.FUSION_NOTICE_STATUS] == "sent"
        assert not P.owned_record(current, pending_iid).get(P.FUSION_NOTICE_STATUS)
        # A stale battle save cannot resurrect a delivered notice.
        await DB.update_user(uid, stale, touch=False)
        await CorruptionNotifications(bot).poll()
        assert dm.await_count == 2
        assert P.owned_record(await DB.get_user(uid), iid)[P.FUSION_NOTICE_STATUS] == "sent"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_rejection_dm_retry_and_closed_dms_do_not_change_rewards(monkeypatch, tmp_path):
    import discord
    from cogs.story.corruption_notifications import CorruptionNotifications
    from utils import database as DB
    from utils.userstore import UserStore

    store = UserStore(str(tmp_path / "rejection-notices.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB, "USER_STORE", store)
    p = DB._default_profile("55")
    p.update(inventory=["NEMESIS ÆTHERION org", "Ace Dragon"], active_beyblade="NEMESIS ÆTHERION org")
    BC.reconcile(p)
    iid, other = [e["instance_id"] for e in p["bey_instances"]]
    bid = P.bey_id({"name": "NEMESIS ÆTHERION org"})
    result = P.settle_unknown_victory(p, iid, bid, "attempt")
    assert result[:2] == (None, False) and "god" in result[2]["dialogue"]
    P.begin_fusion(p, other, P.bey_id({"name": "Ace Dragon"}), now=time.time()-P.FUSION_SECONDS-10)
    store.put_one("55", p)
    closed = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "DMs closed")
    dm = AsyncMock(side_effect=[RuntimeError("temporary Discord outage"), None, closed])
    sender = SimpleNamespace(send=dm)
    bot = SimpleNamespace(get_user=lambda u: sender, fetch_user=AsyncMock())
    try:
        first = CorruptionNotifications(bot)
        await first.deliver_rejection(55, "attempt", recipient=sender)
        stale = await DB.get_user(55)
        assert "attempt" in stale[P.REJECTION_NOTICES]
        assert not P.owned_record(stale, iid)
        assert P.instance(stale, iid)
        notifier = CorruptionNotifications(bot)
        await notifier.poll()
        assert dm.await_count == 3
        assert "Corruption Rejected" in dm.await_args_list[1].kwargs["embed"].title
        assert "You dare offer corruption to a god?" in dm.await_args_list[1].kwargs["embed"].description
        assert dm.await_args_list[2].kwargs["embed"].title == "🌑 Corruption fusion complete"
        current = await DB.get_user(55)
        assert not current.get(P.REJECTION_NOTICES)
        assert P.owned_record(current, other)[P.FUSION_NOTICE_STATUS] == "unavailable"
        assert P.ready(P.owned_record(current, other))
        assert not P.owned_record(current, iid) and P.instance(current, iid)
        await DB.update_user(55, stale, touch=False)
        await notifier.poll()
        assert dm.await_count == 3
    finally:
        store.close()


def test_turbo_sacrifice_cost_clone_priority_and_replay():
    from utils import fallen_empire as E
    p, iid = profile_with()
    state = mature(p, iid, now=0)
    state.update(form=7, boost=8)
    ts = P.FUSION_SECONDS + 1
    p[E.KEY] = {"clones": 50}
    before = copy.deepcopy(p)
    with pytest.raises(P.CorruptionError, match="Unlock CS"):
        P.ascend_turbo(p, iid, now=ts)
    assert p == before
    state.update(cs=True)
    p[E.KEY]["clones"] = 48
    p["inventory"] += ["Azeroth Veyrath"] * 1
    BC.reconcile(p)
    before = copy.deepcopy(p)
    with pytest.raises(P.CorruptionError, match="Need 50"):
        P.ascend_turbo(p, iid, now=ts)
    assert p == before
    p["inventory"] += ["Azeroth Veyrath"] * 2
    BC.reconcile(p)
    assert P.azeroth_sacrifice_quote(p, iid, turbo=True)["use_originals"] == 2
    before = copy.deepcopy(p)
    with pytest.raises(P.CorruptionError, match="balance changed"):
        P.ascend_turbo(p, iid, now=ts, expected_clones=49)
    assert p == before
    assert P.ascend_turbo(p, iid, now=ts, expected_clones=48)
    assert P.form(state) == P.CS_TURBO
    assert P.boost_level(state) == 8 and E.clones(p) == 0
    assert p["inventory"].count("Azeroth Veyrath") == 1
    assert p["active_bey_instance"] == iid
    before = copy.deepcopy(p)
    with pytest.raises(P.CorruptionError, match="already unlocked"):
        P.ascend_turbo(p, iid, now=ts)
    assert p == before


@pytest.mark.asyncio
@pytest.mark.parametrize("turbo,mult,turns", [(False,3,30),(True,2,40)])
async def test_earned_cs_paid_stamina_costs_and_expiry(monkeypatch, turbo, mult, turns):
    from tools.sim_battle_ticks import build_pvp_session
    p, iid = profile_with()
    st = mature(p, iid, now=time.time()-P.FUSION_SECONDS-1)
    st.update(form=7, cs=True, cs_turbo=turbo, boost=10)
    monkeypatch.setattr(C, "has_corruption_access", lambda _: False)
    s, _, _, _ = build_pvp_session("Ace Dragon", "Void Longinus")
    a, b = "1001", "1002"
    s.blades[a]["component_snapshot"] = {"instance_id": iid}
    s._prefetch[a] = {"profile": p}
    C.init_session(s)
    sm = s.stamina_manager
    moves = ("attack", "defense", "charge", "special", "stamina")
    normal = {m: sm.cost_for(a, m) for m in moves}
    enemy = {m: sm.cost_for(b, m) for m in moves}
    C.state_for(s, a)["unlocked"] = True
    assert C.activate_stage1(s, a)[0]
    assert C.state_for(s, a)["corruption_turns_remaining"] == turns
    for m in moves:
        cost = round(normal[m] * mult, 2)
        assert sm.cost_for(a, m) == pytest.approx(cost)
        assert sm.cost_for(b, m) == enemy[m]
        sm.stamina[a] = max(0, cost-.01)
        if cost:
            assert not sm.can_afford(a, m)
        sm.stamina[a] = 30
        sm.deduct_cost(a, m)
        assert sm.stamina[a] == pytest.approx(30-cost)
    assert C.activate_stage2(s, a)[0]
    assert sm.cost_for(a, "special") == pytest.approx(normal["special"]*mult)
    for _ in range(turns-1):
        C.end_of_turn(s, a)
    assert C.is_corrupted(s, a)
    C.end_of_turn(s, a)
    assert not C.is_corrupted(s, a)
    assert {m: sm.cost_for(a, m) for m in moves} == normal


@pytest.mark.asyncio
@pytest.mark.parametrize("turbo,cost", [(False,5),(True,50)])
async def test_ascension_button_defers_before_profile_lookup_and_confirms_once(monkeypatch, turbo, cost):
    from cogs.story import corruption_panel as panel
    from utils import fallen_empire as E
    p, iid = profile_with()
    st = mature(p, iid, now=time.time()-P.FUSION_SECONDS-1)
    st.update(form=7, cs=turbo, exclusive_wins=list(P.exclusive_roster()))
    p[E.KEY] = {"clones": cost}
    user = SimpleNamespace(id=55)
    cog = SimpleNamespace(bot=SimpleNamespace(get_cog=lambda _: None), _active=set())
    view = panel.CorruptionPanel(cog, user, p)
    assert view.turbo.disabled is not turbo and view.ascend.disabled is turbo
    ix = SimpleNamespace(user=user, response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                         followup=SimpleNamespace(send=AsyncMock()))
    async def slow_profile(uid):
        ix.response.defer.assert_awaited_once()
        assert uid == user.id
        return p
    monkeypatch.setattr(panel, "get_user", slow_profile)
    assert await view.interaction_check(ix)
    await (view.turbo if turbo else view.ascend).callback(ix)
    ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert str(cost) in ix.followup.send.await_args.args[0]
    confirmation = ix.followup.send.await_args.kwargs["view"]
    assert E.clones(p) == cost
    confirm_ix = SimpleNamespace(user=user, response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                 followup=SimpleNamespace(send=AsyncMock()))
    async def mutate(uid, fn):
        confirm_ix.response.defer.assert_awaited_once()
        return fn(p)
    monkeypatch.setattr(panel, "mutate_user", mutate)
    await confirmation.confirm.callback(confirm_ix)
    assert E.clones(p) == 0 and P.form(st) == (P.CS_TURBO if turbo else P.CS)
    assert "Corruption upgraded" in confirm_ix.followup.send.await_args.args[0]
    await confirmation.confirm.callback(confirm_ix)
    confirm_ix.response.send_message.assert_awaited_once()
    assert E.clones(p) == 0
