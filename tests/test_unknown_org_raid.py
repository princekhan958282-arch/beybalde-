"""Unknown Org raid: ordinary combat lanes behind one round barrier."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cogs.battle import unknown_org as O
from cogs.battle.unknown_org_raid import UnknownOrgRaid, TeamJudgement
from cogs.battle.purification import effective_stats
from cogs.story import unknown_org as S
from cogs.story.story_ai import UnknownOrgOpponent
from cogs.story.story_match import NPCFighter
from tools.sim_battle_ticks import FakeChannel, FakePlayer, BattleSession, get_beyblade
from utils import corruption_progress as P


async def build(count=4):
    channel = FakeChannel()
    lanes=[]
    for i in range(count):
        p=FakePlayer(501+i, f"Player {i+1}")
        npc=NPCFighter(9017,"Unknown Org")
        ctrl=UnknownOrgOpponent(npc,O.blade(),difficulty="grandmaster",level=100,hp_gain=0)
        s=await BattleSession.create(None,channel,p,npc,get_beyblade("Victory Valkyrie"),O.blade(),
            npc_controller=ctrl,payout=False,avatars_enabled=False,bey_level=100)
        key=str(p.id)
        s.hp[key]=s.base_max_hp[key]=s.max_hp_per_player[key]=100000
        s.stamina_manager.stamina[key]=s.stamina_manager.max_stamina[key]=100
        s.stability_manager.stability[key]=s.stability_manager.max[key]=1000
        s.type_gimmicks.rng=lambda:.99
        lanes.append(s)
    return UnknownOrgRaid(channel,lanes)


def interaction(uid):
    return SimpleNamespace(user=SimpleNamespace(id=int(uid)),
        response=SimpleNamespace(send_message=AsyncMock(),edit_message=AsyncMock(),defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),message=SimpleNamespace(edit=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize("count",[1,2,4])
async def test_party_move_barrier_shared_round_and_pool(count):
    raid=await build(count)
    task=asyncio.create_task(raid.open_controls())
    try:
        for _ in range(100):
            if all(s.panel_msg is not None for s in raid.lanes.values()):break
            await asyncio.sleep(.01)
        else:pytest.fail("raid controls did not open")
        starting_hp=raid.hp
        for i,(key,s) in enumerate(raid.lanes.items()):
            await s.submit_move(interaction(key),s.players[0],"attack")
            if i<count-1:
                assert not raid._ready.is_set() and not task.done()
                assert raid.hp==starting_hp and raid.round==1
        await asyncio.wait_for(task,2)
        await raid.close_controls()
        with patch("random.random",return_value=.99):
            await raid.wave()
        assert raid.round==2 and raid.hp<starting_hp
        for key,s in raid.lanes.items():
            assert s.round==2 and s.hp[raid.boss]==raid.hp
            assert s.stamina_manager.stamina[raid.boss]==raid.stamina
            assert s.last_moves[key]=="attack"
            assert effective_stats(s,raid.boss)["attack"]==4999
        # An obsolete lane cannot independently open a second round.
        assert not raid.can_choose(s,key)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_each_life_advances_once_even_when_all_four_hit_lethal():
    raid=await build()
    for stage in range(4):
        raid.hp=1
        raid.boss_move="charge"  # deterministic test-only opponent action
        for key,s in raid.alive.items():
            s.moves={key:"attack",raid.boss:"charge"}
        with patch("random.random",return_value=.99):
            await raid.wave()
        if stage<3:
            assert raid.stage==stage+1 and raid.hp==raid.max_hp and raid.outcome is None
        else:
            assert raid.stage==3 and raid.outcome=="win" and raid.hp==0
    assert raid.round==5


@pytest.mark.asyncio
@pytest.mark.parametrize("correct",[True,False])
async def test_team_judgement_one_correct_cancels_for_all(correct):
    raid=await build()
    raid.round=2
    before={k:s.hp[k] for k,s in raid.lanes.items()}
    async def choose(view):
        view.correct=5
        for i,key in enumerate(view.keys):
            await view.children[(4 if correct and i==2 else 0)].callback(interaction(key))
        assert view.complete and view.success==correct
    with patch.object(TeamJudgement,"wait",choose):
        await raid.judgement()
    assert all(s.hp[k]==before[k]-(0 if correct else 1200) for k,s in raid.lanes.items())
    assert raid.next_judgement==4 and raid.outcome is None


@pytest.mark.asyncio
async def test_judgement_duplicate_and_outsider_do_not_answer():
    view=TeamJudgement(["1","2"],correct=7)
    await view.children[6].callback(interaction(99))
    assert not view.answers
    await view.children[0].callback(interaction(1))
    await view.children[6].callback(interaction(1))
    assert view.answers=={"1":1} and not view.complete
    await view.children[6].callback(interaction(2))
    assert view.success and view.is_finished()


@pytest.mark.asyncio
async def test_team_time_pause_ticks_three_rounds_once_for_every_survivor():
    raid=await build()
    raid.round=11
    raid.next_pause=11
    raid.next_judgement=99
    dead=next(iter(raid.lanes))
    raid.lanes[dead].hp[dead]=0
    for key,s in raid.alive.items():
        s.round=11
        s.status.set_invulnerable(key,2)
        s.status.add_buff(key,"attack",20,2,source="raid-test")
        s.ability.cooldowns[(key,"test")]=2
    with patch("random.random",return_value=.99):
        await raid.time_pause()
    assert raid.round==14 and raid.next_pause==17 and raid.outcome is None
    for key,s in raid.alive.items():
        assert s.round==14
        assert s.stamina_manager.stamina[key]==92
        assert not s.status.is_invulnerable(key)
        assert not any(b.get("source")=="raid-test" for b in s.status.active_buffs[key])
        assert s.ability.cooldowns.get((key,"test"),0)==0
    assert raid.lanes[dead].hp[dead]==0


@pytest.mark.asyncio
async def test_judgement_timeout_is_safe_and_no_damage():
    raid=await build(2)
    raid.round=2
    before={k:s.hp[k] for k,s in raid.lanes.items()}
    with patch.object(TeamJudgement,"wait",AsyncMock()):
        await raid.judgement()
    assert raid.outcome=="abort"
    assert all(s.hp[k]==before[k] for k,s in raid.lanes.items())


@pytest.mark.asyncio
async def test_lobby_four_max_and_only_host_starts():
    def player(i):
        return SimpleNamespace(id=i,mention=f"<@{i}>",bot=False)
    v=S.RaidLobby(None,player(1))
    for i in range(2,6):
        it=interaction(i);it.user=player(i)
        await v.children[0].callback(it)
    assert list(v.players)==[1,2,3,4]
    assert "4/4" in v.embed().title
    await v.children[2].callback(interaction(2))
    assert not v.started
    await v.children[1].callback(interaction(2))
    assert list(v.players)==[1,3,4]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome",["win","win_forfeit","loss","abort"])
async def test_party_settles_exact_copy_and_releases_every_player(tmp_path,monkeypatch,outcome):
    from utils import database as DB
    from utils.userstore import UserStore
    from cogs.story.story_cog import StoryCog
    store=UserStore(str(tmp_path/"raid.db"))
    store.ensure_ready()
    monkeypatch.setattr(DB,"USER_STORE",store)
    monkeypatch.setattr(S,"revelation",AsyncMock(return_value=True))
    players=[SimpleNamespace(id=100+i,display_name=f"P{i}",mention=f"<@{100+i}>",bot=False,send=AsyncMock()) for i in range(4)]
    copies={}
    for p in players:
        prof=DB._default_profile(str(p.id))
        prof["inventory"]=["Victory Valkyrie"]*2
        prof["active_beyblade"]="Victory Valkyrie"
        store.put_one(str(p.id),prof)
        current=await DB.get_user(p.id)
        iid=current["active_bey_instance"]
        copies[p.id]=(iid,next(x["instance_id"] for x in current["bey_instances"] if x["instance_id"]!=iid))
    battle=SimpleNamespace(active_battles={},pending_picks=set())
    cog=StoryCog(SimpleNamespace(get_cog=lambda _:battle))
    channel=FakeChannel()
    it=interaction(players[0].id);it.user=players[0];it.channel=channel
    async def finish(raid):
        assert len(raid.lanes)==4
        for p in players:
            lane=raid.lanes[str(p.id)]
            assert lane.blades[str(p.id)]["component_snapshot"]["instance_id"]==copies[p.id][0]
            assert P.risk_instance(await DB.get_user(p.id))==copies[p.id][0]
        if outcome in ("win","win_forfeit"):
            raid.stage=3;raid.hp=0
            # Knocked-out members still get the team reward.
            first=next(iter(raid.lanes))
            raid.lanes[first].hp[first]=0
            if outcome=="win_forfeit":raid.forfeited.add(first)
        elif outcome=="loss":
            for k,s in raid.lanes.items():s.hp[k]=0
        return "win" if outcome=="win_forfeit" else outcome
    monkeypatch.setattr(UnknownOrgRaid,"run",finish)
    try:
        await S.run_org_party(cog,it,players)
        assert not battle.active_battles and not battle.pending_picks and not cog._active
        for p in players:
            profile=await DB.get_user(p.id)
            iid,other=copies[p.id]
            forfeited=outcome=="win_forfeit" and p is players[0]
            won=outcome in ("win","win_forfeit") and not forfeited
            assert bool(P.instance(profile,iid))==(outcome!="loss" and not forfeited)
            assert P.instance(profile,other)
            assert not P.risk_instance(profile)
            assert profile["inventory"].count(O.REWARD)==int(won)
            assert bool(profile.get(O.COMPLETED))==won
        assert not store.get_one("9017")
    finally:
        store.close()


@pytest.mark.asyncio
async def test_full_four_player_raid_through_normal_move_controls():
    raid=await build(4)
    raid.next_judgement=raid.next_pause=99
    for s in raid.lanes.values():
        s.npc_controller.choose=AsyncMock(return_value="charge")
    task=asyncio.create_task(raid.run())
    try:
        for stage in range(4):
            for _ in range(200):
                if (raid.phase=="choosing" and raid.stage==stage
                        and all(s.panel_msg is not None for s in raid.alive.values())):
                    break
                if task.done():pytest.fail("raid stopped before fourth life")
                await asyncio.sleep(.01)
            else:pytest.fail("raid controls did not advance")
            # Force lethal damage through the actual combat engine, not a
            # direct stage assignment. A single life may fall per team round.
            raid.hp=1
            for key,s in raid.alive.items():
                await s.submit_move(interaction(key),s.players[0],"attack")
        assert await asyncio.wait_for(task,3)=="win"
        assert all(s.finished and s.corruption_settled.is_set() for s in raid.lanes.values())
        assert raid.stage==3 and raid.round==5 and raid.hp==0
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_forfeit_removes_only_that_player_and_releases_barrier():
    raid=await build(3)
    task=asyncio.create_task(raid.open_controls())
    try:
        for _ in range(100):
            if all(s.panel_msg is not None for s in raid.alive.values()):break
            await asyncio.sleep(.01)
        a,b,c=list(raid.lanes)
        for key in (a,b):
            s=raid.lanes[key]
            await s.submit_move(interaction(key),s.players[0],"attack")
        assert not task.done()
        assert raid.forfeit(c)
        await asyncio.wait_for(task,2)
        assert raid.forfeited=={c} and raid.lanes[c].hp[c]==0
        assert set(raid.alive)=={a,b}
        assert not raid.forfeit(c)
        await raid.close_controls()
        await raid.wave()
        assert raid.round==2 and raid.outcome is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_final_simultaneous_ko_is_draw_not_destructive_loss():
    raid=await build(2)
    raid.stage=3
    raid.hp=0
    for key,s in raid.lanes.items():
        s.hp[key]=0
    assert raid.check_outcome()=="draw"


@pytest.mark.asyncio
async def test_party_technical_lane_error_aborts_without_independent_settlement(monkeypatch):
    raid=await build(2)
    raid.boss_move="attack"
    for key,s in raid.lanes.items():s.moves={key:"attack",raid.boss:"attack"}
    first=next(iter(raid.lanes.values()))
    async def fail():
        first.technical_abort=True
    monkeypatch.setattr(first,"_resolve_round_inner",fail)
    with pytest.raises(RuntimeError,match="aborted"):
        await raid.wave()
    assert raid.hp==raid.max_hp and raid.round==1
