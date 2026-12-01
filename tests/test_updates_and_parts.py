"""tests/test_updates_and_parts.py — Unit tests for:
1. Update system rewards & feedback
2. Parts stacking & 54/53 inventory calculation
3. Clean trade/market parts detachment without ghosting
4. WhatsNew and update service creation
"""

import os
import tempfile
import pytest

from utils.character_registry import REGISTRY
from utils.userstore import UserStore
from utils import inventory as INV
from utils import bey_components as BC
from cogs.updates import service as SV
from cogs.updates import store as S


@pytest.fixture
def temp_db(tmp_path):
    db_file = str(tmp_path / "test_users.db")
    store = UserStore(db_file)
    store.ensure_ready()
    return store


def test_update_reward_claims(temp_db):
    upd_id = "upd_test_reward_1"
    user_id = "99887766"

    # First claim should succeed
    first = temp_db.update_claim_reward(upd_id, user_id)
    assert first is True

    # Has claimed should be true
    assert temp_db.update_reward_claimed(upd_id, user_id) is True
    assert temp_db.update_reward_claimed(upd_id, "other_user") is False

    # Second claim attempt for same user should fail (deduplication)
    second = temp_db.update_claim_reward(upd_id, user_id)
    assert second is False


def test_update_feedback_recording(temp_db):
    upd_id = "upd_test_feedback_1"
    temp_db.update_record_feedback(upd_id, "u1", "loved")
    temp_db.update_record_feedback(upd_id, "u2", "loved")
    temp_db.update_record_feedback(upd_id, "u3", "good")
    temp_db.update_record_feedback(upd_id, "u4", "issues")

    summary = temp_db.update_feedback_summary(upd_id)
    assert summary["loved"] == 2
    assert summary["good"] == 1
    assert summary["issues"] == 1
    assert summary["total"] == 4

    # Changing vote replaces previous vote
    temp_db.update_record_feedback(upd_id, "u4", "loved")
    summary2 = temp_db.update_feedback_summary(upd_id)
    assert summary2["loved"] == 3
    assert summary2.get("issues", 0) == 0
    assert summary2["total"] == 4


def test_parts_stacking_logic():
    # Simulate raw parts list with 45 copies of Disk "01" and 5 copies of Driver "Accel"
    raw_parts = []
    for i in range(45):
        raw_parts.append({
            "kind": "part",
            "name": "01",
            "instance_id": f"inst_disk_01_{i}",
            "ptype": "disk",
            "stats": {"hp": 0, "attack": 2, "defense": 5, "stamina": 1},
            "equipped": (i == 0),
            "equipped_on": "bey_inst_1" if i < 3 else None,
        })
    for i in range(10):
        raw_parts.append({
            "kind": "part",
            "name": "Accel",
            "instance_id": f"inst_drv_accel_{i}",
            "ptype": "driver",
            "stats": {"hp": 0, "attack": 3, "defense": 0, "stamina": 4},
            "equipped": False,
            "equipped_on": None,
        })

    stacked = {}
    for p in raw_parts:
        key = p["name"].casefold()
        if key not in stacked:
            stacked[key] = {
                "kind": "part",
                "name": p["name"],
                "instance_id": p.get("instance_id"),
                "ptype": p.get("ptype", "?"),
                "stat": p.get("stat"),
                "stats": p.get("stats"),
                "bonus": p.get("bonus", 0),
                "penalties": p.get("penalties") or {},
                "count": 0,
                "equipped_count": 0,
                "equipped": False,
                "instances": [],
                "available_instances": [],
            }
        item = stacked[key]
        item["count"] += 1
        if p.get("equipped"):
            item["equipped"] = True
        if p.get("equipped_on") or p.get("equipped"):
            item["equipped_count"] += 1
        else:
            if p.get("instance_id"):
                item["available_instances"].append(p["instance_id"])
        if p.get("instance_id"):
            item["instances"].append(p["instance_id"])

    parts = list(stacked.values())
    assert len(parts) == 2  # Only two entries instead of 55!

    disk_item = next(it for it in parts if it["name"] == "01")
    assert disk_item["count"] == 45
    assert disk_item["equipped"] is True
    assert disk_item["equipped_count"] == 3
    assert len(disk_item["available_instances"]) == 42

    drv_item = next(it for it in parts if it["name"] == "Accel")
    assert drv_item["count"] == 10
    assert drv_item["equipped"] is False
    assert drv_item["equipped_count"] == 0
    assert len(drv_item["available_instances"]) == 10


def test_inventory_equipped_54_53_overflow(monkeypatch):
    # Set BASE_INVENTORY_SLOTS to 53 for this test
    monkeypatch.setattr(INV, "BASE_INVENTORY_SLOTS", 53)

    profile = {
        "inventory": [f"Blade_{i}" for i in range(54)], # 54 total blades
        "active_beyblade": "Blade_0",
        "active_bey_instance": "inst_0",
        "marketplace_listings": [],
    }

    # Total used slots including equipped item
    assert INV.used(profile) == 54
    assert INV.capacity(profile) == 53
    # Used slots in storage (excluding the active equipped item)
    assert INV.stored_used(profile) == 53
    # Storage is full for adding new drops (since 53 stored == 53 capacity)
    assert INV.free(profile) == 0
    assert INV.can_add(profile) is False

    # Now if player has 53 items total (52 stored + 1 equipped)
    profile["inventory"].pop()
    assert INV.used(profile) == 53
    assert INV.stored_used(profile) == 52
    assert INV.free(profile) == 1
    assert INV.can_add(profile) is True


def test_clean_detach_bey_and_attach():
    # Setup sender profile with a Beyblade and parts
    blade_name = "Dynamite Belial"
    blade = REGISTRY.find_bey(blade_name)
    assert blade is not None

    sender = {
        "inventory": [blade_name],
        "active_beyblade": blade_name,
        "parts": ["Destroy Driver"], # purchased part
        "equipped_parts": ["Destroy Driver"],
    }
    BC.reconcile(sender)

    # Equip Destroy Driver on Storm Pegasus
    BC.equip(sender, "Destroy Driver")
    inst = sender["bey_instances"][0]
    assert "driver" in inst["parts"]
    attached_driver_id = inst["parts"]["driver"]
    assert any(i["instance_id"] == attached_driver_id for i in sender["part_instances"])

    # Detach the Beyblade (as happens in /trade and ;sellbey)
    bundle = BC.detach_bey(sender, blade_name)
    assert bundle["item"] == blade_name
    assert len(bundle["part_instances"]) == 2  # disk and driver

    # Verify detached parts are completely gone from sender
    sender_instances = [i["instance_id"] for i in sender.get("part_instances", [])]
    for p_inst in bundle["part_instances"]:
        assert p_inst["instance_id"] not in sender_instances

    # Verify purchased part is removed from sender["parts"] and sender["equipped_parts"]
    assert "Destroy Driver" not in sender.get("parts", [])
    assert "Destroy Driver" not in sender.get("equipped_parts", [])

    # Reconciling sender must NOT re-grant the detached part
    BC.reconcile(sender)
    assert not any(i["instance_id"] == attached_driver_id for i in sender.get("part_instances", []))

    # Recipient receives the Bey and parts
    recipient = {"inventory": [], "parts": []}
    BC.attach_bey(recipient, bundle)

    assert blade_name in recipient["inventory"]
    assert any(i["instance_id"] == attached_driver_id for i in recipient["part_instances"])
    assert "Destroy Driver" in recipient["parts"]


def test_service_create_and_metadata(monkeypatch, temp_db):
    from utils import database as DB
    monkeypatch.setattr(DB, "USER_STORE", temp_db)
    row = SV.create(
        event="UPDATE_RELEASED",
        title="v1.56 Mega Balance Patch",
        body="Major improvements to stadiums and abilities.",
        version="v1.56",
        reward={"coins": 1000, "exp": 100},
        broadcast_mode="both",
        fixed_reports=["rep_1234"]
    )
    assert row["update_id"].startswith("upd_")
    upd = S.get_update(row["update_id"])
    assert upd is not None
    assert upd["title"] == "v1.56 Mega Balance Patch"
    aud = upd.get("audience", {})
    assert aud.get("broadcast_mode") == "both"
    assert aud.get("reward") == {"coins": 1000, "exp": 100}
    assert aud.get("fixed_reports") == ["rep_1234"]

    # Passing broadcast_mode inside audience without kwarg must NOT silently revert to dms
    row2 = SV.create(
        event="UPDATE_RELEASED",
        title="Audience Mode Preserved",
        body="Test",
        audience={"kind": "all", "skip_no_beys": True, "broadcast_mode": "both"},
    )
    assert row2["audience"]["broadcast_mode"] == "both"
    assert row2["audience"]["scope"] == "public"


def test_verification_deduplication_and_stats(monkeypatch, temp_db):
    from utils import database as DB
    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    upd_id = "upd_verify_test_1"
    assert S.verify_update(upd_id, "111") is True
    assert S.is_verified(upd_id, "111") is True
    assert S.verify_update(upd_id, "111") is False  # deduplicated
    assert S.verify_update(upd_id, "222") is True

    stats = S.verification_stats(upd_id)
    assert stats["count"] == 2
    assert {r["user_id"] for r in stats["recent"]} == {"111", "222"}


@pytest.mark.asyncio
async def test_public_updates_filter_and_whatsnew_sections(monkeypatch, temp_db):
    from types import SimpleNamespace
    from utils import database as DB
    from cogs.updates import cog as UC
    from cogs.updates import worker as W

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    # Seed a released public update with sections
    pub = SV.create(
        event="UPDATE_RELEASED",
        title="v1.7 Update",
        body="Intro line\n\n## ✨ Features\n- New Arena\n\n## ⚖️ Balance\n- Attack +5\n\n## 🐛 Fixes\n- Fixed crash",
        version="v1.7",
        state=SV.DONE,
        broadcast_mode="both",
        scope="public",
    )
    # Seed a DRAFT, a CANCELLED, a future scheduled update, and 30 private notify_user DMs
    draft = SV.create(event="UPDATE_RELEASED", title="Secret Draft", body="Hidden", state=SV.DRAFT)
    cancelled = SV.create(event="UPDATE_RELEASED", title="Cancelled", body="Hidden", state=SV.CANCELLED)
    future = SV.create(
        event="UPDATE_RELEASED", title="Future", body="Hidden",
        state=SV.QUEUED, scheduled_at=9999999999.0,
    )
    for i in range(30):
        await SV.notify_user(None, 5000 + i, event="IMPORTANT_NOTICE", title=f"Private DM {i}", body="Secret")

    public_rows = S.list_public_updates(25)
    pub_ids = [r["update_id"] for r in public_rows]
    assert pub["update_id"] in pub_ids
    assert draft["update_id"] not in pub_ids
    assert cancelled["update_id"] not in pub_ids
    assert future["update_id"] not in pub_ids
    assert all((r.get("audience") or {}).get("scope") != "private" for r in public_rows)

    view = UC.WhatsNewView(None, author_id=12345)
    assert [u["update_id"] for u in view.updates] == [pub["update_id"]]
    assert "New Arena" in view.build_embed().description

    view.filter_cat = "FEATURES"
    feat_desc = view.build_embed().description
    assert "New Arena" in feat_desc
    assert "Fixed crash" not in feat_desc

    view.filter_cat = "BALANCE"
    bal_desc = view.build_embed().description
    assert "Attack +5" in bal_desc
    assert "New Arena" not in bal_desc

    view.filter_cat = "FIXES"
    fix_desc = view.build_embed().description
    assert "Fixed crash" in fix_desc
    assert "Attack +5" not in fix_desc

    # Author guard blocks hijacking from other users
    class _FakeResp:
        def __init__(self):
            self.msg = None

        async def send_message(self, content, ephemeral=False):
            self.msg = (content, ephemeral)

    other = SimpleNamespace(user=SimpleNamespace(id=99999), response=_FakeResp())
    assert await view.interaction_check(other) is False
    assert other.response.msg is not None and other.response.msg[1] is True

    # Invalid image URL is sanitized cleanly
    assert SV.clean_image_url("not-a-url") is None
    assert SV.clean_image_url("https://example.com/banner.png") == "https://example.com/banner.png"
    assert W.build_embed({**pub, "image_url": "bad-url"}).image.url is None


@pytest.mark.asyncio
async def test_compose_view_layout_reward_parser_and_checks_panel(monkeypatch, temp_db):
    from utils import database as DB
    from cogs.updates import update_panel as UP
    from cogs.updates import worker as W

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    assert UP.parse_reward_input("500 coins, 50 xp") == {"coins": 500, "exp": 50}
    assert UP.parse_reward_input("50 xp") == {"exp": 50}
    assert UP.parse_reward_input("250 c") == {"coins": 250}

    row = SV.create(
        event="UPDATE_RELEASED",
        title="Composer Check",
        body="Body",
        version="v1.7",
        reward={"coins": 500, "exp": 50},
        broadcast_mode="both",
        state=SV.DONE,
    )
    # Must construct without raising ValueError: item would not fit at row 2
    cv = UP.ComposeView(row["update_id"])
    assert any(type(c).__name__ == "BroadcastModeSelect" and c.row == 2 for c in cv.children)
    assert any(type(c).__name__ == "SkipNoBeysButton" and c.row == 3 for c in cv.children)
    assert any(type(c).__name__ == "SendButton" and c.row == 4 for c in cv.children)

    # Verify & ChecksTrackerView
    S.verify_update(row["update_id"], "4242")
    dm_v = W.update_dm_view(4242, row["update_id"])
    assert any(type(c).__name__ == "UpdateVerifyButton" for c in dm_v.children)

    tracker = UP.ChecksTrackerView(None, None, selected_id=row["update_id"])
    emb = tracker.build_embed()
    assert "Checks & Verify" in emb.title
    assert any("1" in (f.value or "") and "Verify" in (f.value or "") for f in emb.fields)


@pytest.mark.asyncio
async def test_claim_reward_blocks_draft_and_grants_xp_level(monkeypatch, temp_db):
    from types import SimpleNamespace
    from utils import database as DB
    from cogs.updates import worker as W

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    class _Resp:
        def __init__(self):
            self.sent = None

        async def send_message(self, content, ephemeral=False):
            self.sent = (content, ephemeral)

    # Draft update must refuse reward claim
    draft = SV.create(
        event="UPDATE_RELEASED", title="Draft", body="b",
        reward={"coins": 100, "exp": 500}, state=SV.DRAFT,
    )
    btn_draft = W.UpdateClaimButton(draft["update_id"])
    it1 = SimpleNamespace(user=SimpleNamespace(id=7771), response=_Resp())
    await btn_draft.callback(it1)
    assert "not available" in it1.response.sent[0]
    assert temp_db.update_reward_claimed(draft["update_id"], "7771") is False

    # Released update grants coins and updates level via grant_xp
    temp_db.put_one("7772", {"user_id": "7772", "coins": 0, "xp": 0, "level": 0, "inventory": ["Valkyrie"]})
    pub = SV.create(
        event="UPDATE_RELEASED", title="Live", body="b",
        reward={"coins": 250, "exp": 5000}, state=SV.DONE,
    )
    btn_pub = W.UpdateClaimButton(pub["update_id"])
    it2 = SimpleNamespace(user=SimpleNamespace(id=7772), response=_Resp())
    await btn_pub.callback(it2)
    prof = temp_db.get_one("7772")
    assert prof["coins"] >= 250
    assert prof["xp"] == 5000
    assert prof["level"] > 0
    assert "Reward Claimed" in it2.response.sent[0]


@pytest.mark.asyncio
async def test_compose_modal_discord_limits_and_error_recovery(monkeypatch, temp_db):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import discord
    from utils import database as DB
    from cogs.admin import actions as A
    from cogs.updates import cog as UC
    from cogs.updates import update_panel as UP

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    # Every modal in the /update flow must obey Discord's strict component limits
    draft = SV.create(event="UPDATE_RELEASED", title="T", body="B", state=SV.DRAFT)
    for modal in (
        UP.ComposeModal(None),
        UP.EditDraftModal(draft["update_id"], upd=draft),
        UP.SectionsModal(draft["update_id"], upd=draft),
    ):
        assert 1 <= len(modal.title) <= 45
        assert 1 <= len(modal.children) <= 5
        for child in modal.children:
            assert 1 <= len(child.label) <= 45, f"label too long: {child.label!r}"
            if child.placeholder:
                assert len(child.placeholder) <= 100
            if child.max_length:
                assert child.max_length <= 4000
                if child.default:
                    assert len(child.default) <= child.max_length

    # Selecting "create" sends ComposeModal directly without deferring first
    owner = SimpleNamespace(id=A.MASTER_ID)
    actions = UC.UpdateActions(SimpleNamespace(bot=None))
    actions._values = ["create"]

    sent_modals = []

    class _Resp:
        def __init__(self, fail_modal=False):
            self.done = False
            self.fail_modal = fail_modal
            self.deferred = False
            self.sent = []

        def is_done(self):
            return self.done

        async def defer(self, **kw):
            self.deferred = True
            self.done = True

        async def send_modal(self, modal):
            if self.fail_modal:
                raise discord.HTTPException(
                    SimpleNamespace(status=400, reason="Bad Request"), "bad modal"
                )
            sent_modals.append(modal)
            self.done = True

        async def send_message(self, content, ephemeral=False):
            self.sent.append((content, ephemeral))
            self.done = True

    it_ok = SimpleNamespace(user=owner, response=_Resp(), followup=SimpleNamespace(send=AsyncMock()))
    await actions.callback(it_ok)
    assert not it_ok.response.deferred
    assert len(sent_modals) == 1 and isinstance(sent_modals[0], UP.ComposeModal)

    # If send_modal fails, UpdateActions must still answer the interaction ephemerally
    it_fail = SimpleNamespace(user=owner, response=_Resp(fail_modal=True), followup=SimpleNamespace(send=AsyncMock()))
    await actions.callback(it_fail)
    assert it_fail.response.sent and it_fail.response.sent[0][1] is True

    # ComposeModal.on_submit defers with thinking=True and creates a draft
    modal = sent_modals[0]
    modal.title_in._value = "v1.6.1 Hotfix"
    modal.body_in._value = "## ✨ Features\n- Fixed /update modal"
    modal.image_in._value = ""
    modal.reward_in._value = "250 coins"
    submit_followups = []

    class _Followup:
        async def send(self, *args, **kwargs):
            submit_followups.append((args, kwargs))

    it_sub = SimpleNamespace(user=owner, response=_Resp(), followup=_Followup())
    await modal.on_submit(it_sub)
    assert it_sub.response.deferred is True
    assert len(submit_followups) == 1
    assert submit_followups[0][1]["ephemeral"] is True
    assert isinstance(submit_followups[0][1]["view"], UP.ComposeView)


@pytest.mark.asyncio
async def test_worker_rate_limit_bot_and_batch_isolation(monkeypatch, temp_db):
    import asyncio
    from types import SimpleNamespace
    import discord
    from utils import database as DB
    from cogs.updates import worker as W

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    temp_db.put_one("1001", {"user_id": "1001", "inventory": ["Valkyrie"]})
    temp_db.put_one("1002", {"user_id": "1002", "inventory": ["Valkyrie"]})
    temp_db.put_one("1003", {"user_id": "1003", "inventory": ["Valkyrie"]})
    temp_db.put_one("1004", {"user_id": "1004", "inventory": ["Valkyrie"]})

    upd = SV.create(
        event="UPDATE_RELEASED", title="DM Resilience", body="Testing",
        audience={"kind": "users", "ids": [1001, 1002, 1003, 1004], "skip_no_beys": False},
    )
    uid = upd["update_id"]
    S.enqueue(uid, ["not_an_int", 1001, 1002, 1003, 1004])

    delivered = []
    slept = []

    async def fake_sleep(sec, *a, **kw):
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class _Bot:
        guilds = []

        def get_user(self, user_id):
            if user_id == 1001:
                return SimpleNamespace(id=1001, bot=True)
            if user_id == 1004:
                async def _ok_send(**kw):
                    delivered.append(user_id)
                return SimpleNamespace(id=1004, bot=False, send=_ok_send)
            return None

        async def fetch_user(self, user_id):
            if user_id == 1002:
                raise discord.RateLimited(1.5)
            if user_id == 1003:
                raise RuntimeError("transient network drop")
            if user_id == 999999:
                raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
            raise AssertionError(f"unexpected fetch_user({user_id})")

    wk = W.DeliveryWorker(_Bot())
    res = await wk.run_batch(uid)

    # Bad id and bot account must be BLOCKED; RateLimited and RuntimeError must be RETRY;
    # and user 1004 in the same batch must still be delivered without getting stranded.
    assert res["claimed"] == 5
    assert delivered == [1004]
    assert 1.5 in slept
    counts = S.counts(uid)
    assert counts.get("SENDING", 0) == 0
    assert counts.get("SENT", 0) == 1
    assert counts.get("BLOCKED", 0) == 2
    assert counts.get("RETRY", 0) == 2
    # Preference check must not create phantom profile rows for unknown IDs
    state_unknown, note_unknown = await wk._send_one(upd, "999999")
    assert state_unknown == W.BLOCKED and "no such user" in note_unknown
    assert temp_db.has("999999") is False
    # Cancelled updates cannot be re-queued
    SV.cancel(uid)
    with pytest.raises(ValueError):
        SV.queue(_Bot(), uid)


@pytest.mark.asyncio
async def test_edit_and_sections_modals_empty_queue_and_chunk_fallback(monkeypatch, temp_db):
    import asyncio
    from types import SimpleNamespace
    import discord
    from utils import database as DB
    from cogs.admin import actions as A
    from cogs.updates import targeting as T
    from cogs.updates import update_panel as UP

    monkeypatch.setattr(DB, "USER_STORE", temp_db)

    owner = SimpleNamespace(id=A.MASTER_ID)
    draft = SV.create(
        event="UPDATE_RELEASED", title="Original", body="Intro",
        audience={"kind": T.ALL, "skip_no_beys": True}, state=SV.DRAFT,
    )
    did = draft["update_id"]

    class _ModalResp:
        def __init__(self):
            self.deferred = False
            self.sent = []

        def is_done(self):
            return self.deferred or bool(self.sent)

        async def defer(self, **kw):
            self.deferred = True

        async def send_message(self, content, ephemeral=False):
            self.sent.append((content, ephemeral))

    class _Followup:
        def __init__(self):
            self.sent = []

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    edits = []

    def _make_inter():
        async def edit_original_response(**kw):
            edits.append(kw)
        return SimpleNamespace(
            user=owner,
            response=_ModalResp(),
            followup=_Followup(),
            edit_original_response=edit_original_response,
        )

    # EditDraftModal updates draft via defer() + edit_original_response()
    em = UP.EditDraftModal(did, upd=draft)
    em.title_in._value = "Updated Title"
    em.body_in._value = "Updated Body"
    em.image_in._value = "https://example.com/banner.png"
    em.reward_in._value = "100 coins"
    it_edit = _make_inter()
    await em.on_submit(it_edit)
    assert it_edit.response.deferred is True
    assert len(edits) == 1 and "Updated Title" in edits[0]["embed"].title

    # SectionsModal updates sections via defer() + edit_original_response()
    sm = UP.SectionsModal(did, upd=S.get_update(did))
    sm.features_in._value = "- Faster DMs"
    sm.balance_in._value = ""
    sm.fixes_in._value = "- Fixed modal label"
    it_sec = _make_inter()
    await sm.on_submit(it_sec)
    assert it_sec.response.deferred is True
    assert len(edits) == 2 and "Features" in S.get_update(did)["body"]

    # Missing draft returns an ephemeral followup instead of crashing
    em_gone = UP.EditDraftModal("upd_missing", upd={})
    em_gone.image_in._value = ""
    it_gone = _make_inter()
    await em_gone.on_submit(it_gone)
    assert it_gone.followup.sent and "no longer exists" in it_gone.followup.sent[0][0][0]

    # ensure_guild_members must swallow chunk errors instead of failing Preview/Send
    async def _fail_chunk():
        raise discord.ClientException("members intent disabled")

    bad_guild = SimpleNamespace(chunked=False, chunk=_fail_chunk)
    await T.ensure_guild_members(
        SimpleNamespace(get_guild=lambda _gid: bad_guild),
        {"kind": T.SERVER, "guild_id": 42},
    )

    # Empty DM audience transitions to DONE (not stuck in QUEUED), and threaded SendButton
    # safely schedules guild broadcasts on the running event loop.
    empty_dm = SV.create(
        event="UPDATE_RELEASED", title="No Recipients", body="Empty",
        audience={"kind": T.USERS, "ids": [], "skip_no_beys": False},
        broadcast_mode="dms",
    )
    res_empty = SV.queue(None, empty_dm["update_id"])
    assert res_empty["queued"] == 0
    assert S.get_update(empty_dm["update_id"])["state"] == SV.DONE

    # Threaded SendButton with broadcast_mode='both' schedules broadcast_guilds cleanly
    temp_db.put_one("8881", {"user_id": "8881", "inventory": ["Valkyrie"]})
    both_upd = SV.create(
        event="UPDATE_RELEASED", title="Both", body="Body",
        audience={"kind": T.USERS, "ids": [8881], "skip_no_beys": False},
        broadcast_mode="both",
    )
    bot_with_loop = SimpleNamespace(
        guilds=[],
        loop=asyncio.get_running_loop(),
        get_guild=lambda _g: None,
    )
    cog_obj = SimpleNamespace(bot=bot_with_loop, wake=lambda: None)
    send_btn = UP.SendButton(both_upd["update_id"], cog_obj)
    it_send = _make_inter()
    await send_btn.callback(it_send)
    await asyncio.sleep(0)
    assert it_send.followup.sent and "queued" in it_send.followup.sent[0][0][0].lower()
    assert S.get_update(both_upd["update_id"])["state"] == SV.QUEUED
