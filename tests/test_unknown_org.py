"""Unknown Org: real battle stages, time ticks, story choice and reward ledger."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest

from cogs.battle import unknown_org as O
from cogs.story import unknown_org as S
from cogs.battle.purification import effective_stats
from utils import corruption_progress as P, bey_components as BC
from tools.sim_battle_ticks import FakeChannel, FakePlayer, BattleSession, get_beyblade, REAL_BATTLE_CARD_FILE


async def make_battle():
    from cogs.story.story_ai import UnknownOrgOpponent
    from cogs.story.story_match import NPCFighter
    npc = NPCFighter(9017, "Unknown Org")
    ctrl = UnknownOrgOpponent(npc, O.blade(), difficulty="grandmaster", level=100, hp_gain=0)
    p = FakePlayer(1001, "Player")
    s = await BattleSession.create(None, FakeChannel(), p, npc, get_beyblade("Victory Valkyrie"), O.blade(),
                                   npc_controller=ctrl, payout=False, avatars_enabled=False, bey_level=100)
    s.type_gimmicks.rng = lambda: .99
    a,b = "1001","9017"
    s.hp[a] = s.base_max_hp[a] = s.max_hp_per_player[a] = 100000
    s.stamina_manager.stamina[a] = s.stamina_manager.max_stamina[a] = 100
    s.stability_manager.stability[a] = s.stability_manager.max[a] = 1000
    return s,a,b


@pytest.mark.asyncio
async def test_normal_graphical_card_at_every_org_stage(monkeypatch):
    from PIL import Image
    from cogs.admin import actions
    from utils import image_generator as renderer

    s,a,b = await make_battle()
    monkeypatch.setattr(BattleSession, "_battle_card_file", REAL_BATTLE_CARD_FILE)
    monkeypatch.setattr(actions, "battle_ui_mode", lambda: "image")
    monkeypatch.setattr(renderer, "CARD_ENABLED", True)
    labels = []
    draw_text = renderer._draw_text

    def record_text(draw, xy, txt, font, fill):
        labels.append(txt)
        return draw_text(draw, xy, txt, font, fill)

    monkeypatch.setattr(renderer, "_draw_text", record_text)
    s.stability_manager.stability[a] = 30
    for i, power in enumerate(O.POWERS):
        s._org_stage = i
        O.apply_stage(s, b)
        labels.clear()
        card = await s._battle_card_file()
        assert card is not None and card.filename == "battle.jpg"
        try:
            with Image.open(card.fp) as img:
                assert img.format == "JPEG"
                assert img.size == (renderer.W, renderer.H)
                img.load()
            assert "STABILITY INFINITE" in labels
            assert f"STAGE {i + 1}/4 | {power:.0%} POWER" in labels
            assert f"STABILITY 30/{s._stability_max(a)}" in labels
        finally:
            card.close()

    monkeypatch.setattr(actions, "battle_ui_mode", lambda: "classic")
    assert await s._battle_card_file() is None
    assert any("∞" in field.value for field in s._status_embed().fields)


@pytest.mark.asyncio
async def test_four_lives_real_resolution():
    s,a,b = await make_battle()
    life_hp=s.max_hp_per_player[b]
    assert s.blades[b]["stats"]["hp"]==999
    assert life_hp >= 14985
    with patch.object(O, "before_panel", AsyncMock()):
        for i,power in enumerate(O.POWERS):
            assert O.stage(s)==i
            assert effective_stats(s,b)["attack"] == int(4999*power)
            assert effective_stats(s,b)["defense"] == int(4999*power)
            assert effective_stats(s,b)["stamina"] == int(4999*power)
            s.hp[b]=1
            s.moves={a:"attack",b:"charge"}
            with patch("random.random", return_value=.99):
                await s._resolve_round()
            if i<3:
                assert not s.finished
                assert s.hp[b]==life_hp
            else:
                assert s.finished and s.winner_id==int(a)


@pytest.mark.asyncio
async def test_time_pause_real_round_boundaries_and_immunity():
    s,a,b=await make_battle()
    s.round=11
    s._org_next_pause=11
    s._org_next_judgement=99
    s.status.set_invulnerable(a,2)
    s.status.add_buff(a,"attack",20,2,source="fading-test")
    s.ability.cooldowns[(a,"test")]=2
    s.status.add_buff(b,"attack",-999,4)
    s.status.silence(b,3)
    assert not s.status.is_silenced(b)
    assert s.status.get_buff_bonus(b,"attack")==0
    assert not s.status.apply_burn(b,{"burn_damage_per_turn":100,"burn_duration":3})
    s.stability_manager._apply(b,-999999)
    assert not s.stability_manager.check_ring_out(b)
    boss_stamina=s.stamina_manager.stamina[b]
    s.stamina_manager.consecutive_defense[b]=0
    cost=s.stamina_manager.cost_for(b,"defense")
    s.stamina_manager.consecutive_defense[b]=9
    assert s.stamina_manager.cost_for(b,"defense")==cost
    assert s.attrition.apply_round(25) and s.stamina_manager.stamina[b]==boss_stamina
    # Attrition starting round >=15 doesn't alter the exact 8-point cost here.
    s.stamina_manager.stamina[a]=100
    with patch("random.random",return_value=.99):
        await O.before_panel(s,s._BattleSession__resolve_round_body)
    assert s.round==14 and not s.finished
    assert s.stamina_manager.stamina[a]==92
    assert not s.status.is_invulnerable(a)
    assert not any(x.get("source")=="fading-test" for x in s.status.active_buffs[a])
    assert s.ability.cooldowns.get((a,"test"),0)==0
    assert len(s._org_pause_log)==3
    assert s._org_next_pause>14
    assert all("Unknown Org used Attack" in line for line in s._org_pause_log)


def test_judgement_reward_risk_and_capacity():
    s=SimpleNamespace(hp={"x":2000})
    assert O.judgement_damage(s,"x",True)==0 and s.hp["x"]==2000
    assert O.judgement_damage(s,"x",False)==1200 and s.hp["x"]==800
    assert O.judgement_damage(s,"x",False)==800 and s.hp["x"]==0
    p={"inventory":["Ace Dragon","Ace Dragon"],"active_beyblade":"Ace Dragon"}
    BC.reconcile(p)
    iid=p["active_bey_instance"];bid=P.bey_id({"name":"Ace Dragon"})
    P.begin_fusion(p,iid,bid,now=0)
    S.reserve_org(p,iid,bid,"token")
    assert S.settle_org(p,iid,bid,"token")
    assert p[O.COMPLETED]["claimed"] and p["inventory"].count(O.REWARD)==1
    assert not S.settle_org(p,iid,bid,"token") and p["inventory"].count(O.REWARD)==1
    assert P.owned_record(p,iid)
    with pytest.raises(P.CorruptionError):
        S.reserve_org(p,iid,bid,"other")
    full={"inventory":["Ace Dragon"]*201,"active_beyblade":"Ace Dragon"}
    BC.reconcile(full); assert not O.grant_reward(full)
    assert full[O.COMPLETED]=={"claimed":False}
    full["inventory"].pop(); BC.reconcile(full)
    assert O.claim_pending(full) and full["inventory"].count(O.REWARD)==1


@pytest.mark.asyncio
async def test_story_choice_and_private_identity():
    v=S.RevelationView(SimpleNamespace(id=55))
    owner=SimpleNamespace(user=SimpleNamespace(id=55),
            response=SimpleNamespace(edit_message=AsyncMock(),send_message=AsyncMock()))
    stranger=SimpleNamespace(user=SimpleNamespace(id=56),
            response=SimpleNamespace(send_message=AsyncMock()))
    assert not await v.interaction_check(stranger)
    await v.children[1].callback(owner)
    assert v.revealed and v.branch is None
    assert len(v.children)==1
    assert "Western Empire" in owner.response.edit_message.await_args.kwargs["embed"].description
    await v.children[0].callback(owner)
    assert v.branch=="knight" and v.is_finished()
    assert "Witness its end" in owner.response.edit_message.await_args.kwargs["embed"].description
    for idx,branch in ((0,"accept"),(2,"refuse")):
        x=S.RevelationView(SimpleNamespace(id=55))
        await x.children[idx].callback(owner)
        assert x.branch==branch


@pytest.mark.asyncio
async def test_judgement_owner_locked():
    view=O.JudgementView(55,correct=5)
    assert len(view.children)==12
    owner=SimpleNamespace(user=SimpleNamespace(id=55),response=SimpleNamespace(defer=AsyncMock(),send_message=AsyncMock()))
    await view.children[4].callback(owner)
    assert view.answer==5 and view.is_finished()
    await view.children[0].callback(owner)
    assert view.answer==5

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome",["win","loss","revelation_timeout","abort","upload_failure"])
async def test_live_story_entry_settles_exact_copy(monkeypatch,tmp_path,outcome):
    from cogs.story.story_cog import StoryCog, ChapterPickView
    from utils import database as DB
    from utils.userstore import UserStore
    store=UserStore(str(tmp_path/"org.db"));store.ensure_ready()
    monkeypatch.setattr(DB,"USER_STORE",store)
    from cogs.admin import actions
    from utils import image_generator as renderer
    monkeypatch.setattr(actions,"battle_ui_mode",lambda: "image")
    monkeypatch.setattr(renderer,"CARD_ENABLED",True)
    monkeypatch.setattr(BattleSession,"_battle_card_file",REAL_BATTLE_CARD_FILE)
    monkeypatch.setattr(O,"before_panel",AsyncMock())
    monkeypatch.setattr(S,"revelation",AsyncMock(return_value=outcome!="revelation_timeout"))
    class Channel:
        def __init__(self):self.sent=[];self.failed_upload=False
        async def send(self,*a,**k):
            if outcome=="upload_failure" and k.get("file") and not self.failed_upload:
                self.failed_upload=True
                raise RuntimeError("test image upload failure")
            self.sent.append((a,k))
            return SimpleNamespace(edit=AsyncMock(),delete=AsyncMock())
    p=DB._default_profile("55")
    p["inventory"]=["Victory Valkyrie"]*2;p["active_beyblade"]="Victory Valkyrie"
    store.put_one("55",p)
    initial=await DB.get_user(55)
    iid=initial["active_bey_instance"]
    other=next(x["instance_id"] for x in initial["bey_instances"] if x["instance_id"]!=iid)
    player=SimpleNamespace(id=55,display_name="Player",mention="<@55>",bot=False,send=AsyncMock())
    channel=Channel();battle=SimpleNamespace(active_battles={},pending_picks=set())
    bot=SimpleNamespace(get_cog=lambda _:battle)
    cog=StoryCog(bot)
    interaction=SimpleNamespace(user=player,channel=channel,response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    task=asyncio.create_task(S.run_org(cog,interaction))
    try:
        if outcome=="revelation_timeout":
            await asyncio.wait_for(task,8)
            assert not battle.active_battles
            assert not any(k.get("view") or k.get("file") for _,k in channel.sent)
        else:
            for _ in range(500):
                s=battle.active_battles.get(55)
                if s and s.panel_msg is not None:break
                if task.done():pytest.fail(f"Story ended before starting Unknown Org: {channel.sent}")
                await asyncio.sleep(.01)
            else:pytest.fail("Story failed to start")
            a,b="55","9017"
            assert type(s) is BattleSession
            assert s.blades[a]["component_snapshot"]["instance_id"]==iid
            # The very first session is Unknown Org, never a trial opponent.
            assert O.active(s,b) and O.stage(s)==0
            panels=[k for _,k in channel.sent if k.get("view")]
            assert len(panels)==1
            if outcome=="upload_failure":
                assert channel.failed_upload and not panels[0].get("file")
                assert any("∞" in field.value for field in panels[0]["embed"].fields)
            else:
                assert panels[0].get("file").filename=="battle.jpg"
            if outcome in ("abort","upload_failure"):
                s.finished=True;s.technical_abort=True;s.corruption_forfeit=True
                s.winner_id=None;s._done_event.set();s.corruption_settled.set()
            elif outcome=="loss":
                s.stability_manager.stability[a]=0
                s.moves={a:"defense",b:"attack"}
                await s._resolve_round()
            else:
                for i in range(4):
                    assert O.stage(s)==i
                    s.hp[b]=1;s.moves={a:"attack",b:"charge"}
                    await s._resolve_round()
                    if i<3:assert not s.finished
                assert s.finished and s.winner_id==55
            await asyncio.wait_for(task,8)
        p=await DB.get_user(55)
        assert P.instance(p,other)
        assert not P.risk_instance(p)
        assert not P.owned_record(p,iid)
        assert bool(P.instance(p,iid))==(outcome!="loss")
        assert bool(p.get(O.COMPLETED))==(outcome=="win")
        assert p["inventory"].count(O.REWARD)==int(outcome=="win")
        view=ChapterPickView(cog,player,org_completed=bool(p.get(O.COMPLETED)))
        assert ("unknown_return" in [opt.value for opt in view.children[0].options])==(outcome!="win")
        assert not store.get_one("9017")
        assert not battle.active_battles and not battle.pending_picks
    finally:
        if not task.done():
            task.cancel();await asyncio.gather(task,return_exceptions=True)
        store.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("answer,correct,lost",[(1,1,0),(2,1,1200)])
async def test_due_judgement_real_scheduler(answer,correct,lost):
    s,a,b=await make_battle()
    s.round=2;s._org_next_pause=99
    before=s.hp[a]
    async def answer_wait(view):
        view.answer=answer
        view.correct=correct
    with patch.object(O.JudgementView,"wait",answer_wait):
        await O.before_panel(s,s._BattleSession__resolve_round_body)
    assert s.hp[a]==before-lost and not s.finished
    assert s._org_next_judgement==4
    # Same round cannot grant a second reroll or hit.
    with patch.object(O.JudgementView,"wait",side_effect=AssertionError("duplicate")):
        await O.before_panel(s,s._BattleSession__resolve_round_body)
    assert s.hp[a]==before-lost


@pytest.mark.asyncio
async def test_completed_reward_survives_stale_profile_save(monkeypatch,tmp_path):
    from utils import database as DB
    from utils.userstore import UserStore
    store=UserStore(str(tmp_path/"stale.db"));store.ensure_ready()
    monkeypatch.setattr(DB,"USER_STORE",store)
    try:
        p=DB._default_profile("42");p["inventory"]=["Ace Dragon"];p["active_beyblade"]="Ace Dragon"
        store.put_one("42",p)
        old=await DB.get_user(42)
        assert await DB.mutate_user(42,O.grant_reward)
        with pytest.raises(ValueError,match="Stale Corruption inventory"):
            await DB.update_user(42,old)
        fresh=await DB.get_user(42)
        assert fresh[O.COMPLETED]["claimed"] and fresh["inventory"].count(O.REWARD)==1
        fresh.pop(O.COMPLETED)
        await DB.update_user(42,fresh)
        assert (await DB.get_user(42))[O.COMPLETED]["claimed"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_pre_round_damage_cannot_skip_other_lives():
    s,a,b=await make_battle()
    s.hp[b]=1
    real=s.ability.apply_dot_tick_extras
    def dot(key,blade):
        if key==a:
            s.hp[b]=0  # model a true-damage turn-start ability
        return real(key,blade)
    s.moves={a:"defense",b:"charge"}
    with patch.object(s.ability,"apply_dot_tick_extras",side_effect=dot), patch.object(O,"before_panel",AsyncMock()):
        await s._resolve_round()
    assert O.stage(s)==1 and not s.finished and s.hp[b]>0
