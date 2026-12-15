"""Automated tests for the revamped Visual Story Mode & Story Studio."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from types import SimpleNamespace

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _make_png_bytes(size=(800, 600), color=(220, 60, 80, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _install_temp_store(tmp_path):
    from utils import database as DB
    from utils.userstore import UserStore

    store = UserStore(str(tmp_path / "story_test.db"))
    store.ensure_ready()
    old_store = DB.USER_STORE
    DB.USER_STORE = store
    return old_store, store


def _restore_store(old_store, temp_store) -> None:
    from utils import database as DB
    temp_store.close()
    DB.USER_STORE = old_store


def test_userstore_and_mysql_parity():
    from utils.userstore import UserStore
    from utils.mysql_store import MySQLStore

    required = (
        "story_config_get",
        "story_config_put",
        "story_asset_put",
        "story_asset_get",
        "story_asset_list",
        "story_asset_delete",
        "story_char_put",
        "story_char_get",
        "story_char_list",
        "story_char_delete",
        "story_chapter_put",
        "story_chapter_get",
        "story_chapter_list",
        "story_chapter_delete",
        "story_scene_put",
        "story_scene_get",
        "story_scene_list",
        "story_scene_delete",
        "story_scene_reorder",
    )
    for name in required:
        assert callable(getattr(UserStore, name, None)), f"UserStore missing {name}"
        assert callable(getattr(MySQLStore, name, None)), f"MySQLStore missing {name}"


def test_story_store_crud_and_image_ingest(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from cogs.story import story_store as SS

        # Invalid image rejections
        for bad in (b"", b"not-an-image"):
            try:
                SS.ingest_image_bytes(bad, "avatar")
                assert False, "Expected ImageIngestError"
            except SS.ImageIngestError:
                pass

        # Valid avatar & bg ingestion
        av_asset = SS.save_asset("avatar", "Valt Portrait", _make_png_bytes((1200, 900)), created_by=123)
        assert av_asset["mime"] == "image/webp"
        loaded_av = SS.get_asset(av_asset["asset_id"])
        assert loaded_av is not None
        with Image.open(io.BytesIO(loaded_av["data"])) as im:
            assert max(im.size) <= 640

        bg_asset = SS.save_asset("bg", "Rooftop", _make_png_bytes((1600, 1000)), created_by=123)
        loaded_bg = SS.get_asset(bg_asset["asset_id"])
        with Image.open(io.BytesIO(loaded_bg["data"])) as im:
            assert im.size == (1280, 720)

        # Characters
        ch = SS.save_character("Valt Aoi", tagline="School Ace", accent_color="red",
                               asset_id=av_asset["asset_id"], created_by=123)
        assert ch["accent_color"] == "#EF4444"
        assert len(SS.list_characters()) == 1

        # Chapters (draft vs published) + prerequisite
        ch1 = SS.save_chapter("Ep 1: Bell", "Meet Valt", published=True,
                              reward_coins=500, reward_xp=120, created_by=123)
        ch2 = SS.save_chapter("Ep 2: Rival", "Secret match", published=False,
                              unlock_chapter_id=ch1["chapter_id"], created_by=123)
        assert [c["chapter_id"] for c in SS.list_chapters(published_only=True)] == [ch1["chapter_id"]]
        assert len(SS.list_chapters(published_only=False)) == 2

        # Scenes + reorder + cascade delete
        s1 = SS.save_scene(
            ch1["chapter_id"],
            left_type="player",
            right_type="npc",
            right_ref=ch["char_id"],
            active_side="right",
            dialogue="Hey! Ready for a Beyblade battle?",
            bg_asset_id=bg_asset["asset_id"],
        )
        s2 = SS.save_scene(
            ch1["chapter_id"],
            left_type="player",
            right_type="bey",
            right_ref="Victory Valkyrie",
            active_side="left",
            dialogue="Let's rip!",
            battle_json={"blade": "Victory Valkyrie", "avatar_id": "avatar_s107",
                         "level": 80, "difficulty": "elite", "victory_target": 3},
        )
        assert [s["scene_id"] for s in SS.list_scenes(ch1["chapter_id"])] == [s1["scene_id"], s2["scene_id"]]
        SS.reorder_scenes(ch1["chapter_id"], [s2["scene_id"], s1["scene_id"]])
        assert [s["scene_id"] for s in SS.list_scenes(ch1["chapter_id"])] == [s2["scene_id"], s1["scene_id"]]

        assert SS.delete_chapter(ch1["chapter_id"]) is True
        assert SS.list_scenes(ch1["chapter_id"]) == []
        assert ch2["chapter_id"] in [c["chapter_id"] for c in SS.list_chapters()]
    finally:
        _restore_store(old, store)


def test_catalog_search_any_blade_and_avatar():
    from cogs.story import story_store as SS

    beys = SS.search_beys("Valkyrie", limit=10)
    assert any("Valkyrie" in b["name"] for b in beys)

    avatars = SS.search_avatars("Valt", limit=10)
    assert any("Valt" in str(a.get("name", "")) for a in avatars)


def test_story_scene_card_renderer(tmp_path):
    from utils.story_card import render_story_scene_card

    npc_bytes = _make_png_bytes((400, 400), (59, 130, 246, 255))
    bg_bytes = _make_png_bytes((1280, 720), (30, 40, 70, 255))

    # 1. NPC vs Player ("You") with background + battle badge
    buf1 = render_story_scene_card(
        chapter_title="Chapter 1: School Rooftop",
        scene_index=0,
        total_scenes=4,
        dialogue="Hey! Think you can keep up with Victory Valkyrie's speed?",
        active_side="right",
        left_speaker={"name": "BladerZero", "accent": "#3B82F6", "avatar_url": None},
        right_speaker={"name": "Valt Aoi", "accent": "#EF4444", "image_bytes": npc_bytes},
        bg_bytes=bg_bytes,
        battle_label="Valt (Victory Valkyrie)",
    )
    assert buf1 is not None
    with Image.open(buf1) as im:
        assert im.size == (1280, 720)

    # 2. Beyblade spirit vs Avatar + Narrator long text wrap
    buf2 = render_story_scene_card(
        chapter_title="Chapter 2: Spirit Resonance",
        scene_index=2,
        total_scenes=5,
        dialogue=("The stadium shook as both Beyblades collided in the center ring. " * 6),
        active_side="narrator",
        left_speaker={"name": "Victory Valkyrie", "accent": "#F59E0B", "blade_name": "Victory Valkyrie"},
        right_speaker=None,
    )
    assert buf2 is not None
    with Image.open(buf2) as im:
        assert im.size == (1280, 720)


def test_storywriter_permissions(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from cogs.story import story_permissions as SP
        from cogs.admin.actions import MASTER_ID

        admin = SimpleNamespace(id=MASTER_ID, roles=[])
        writer_by_name = SimpleNamespace(id=501, roles=[SimpleNamespace(id=10, name="Storywriter")])
        writer_by_cfg_role = SimpleNamespace(id=502, roles=[SimpleNamespace(id=999, name="Lore Master")])
        writer_by_uid = SimpleNamespace(id=503, roles=[])
        plain_user = SimpleNamespace(id=504, roles=[SimpleNamespace(id=20, name="Member")])

        assert SP.is_storywriter(admin) is True
        assert SP.is_storywriter(writer_by_name) is True
        assert SP.is_storywriter(writer_by_cfg_role) is False
        assert SP.is_storywriter(writer_by_uid) is False
        assert SP.is_storywriter(plain_user) is False

        SP.set_storywriter_role_id(999)
        assert SP.add_storywriter_user(503) is True
        assert SP.add_storywriter_user(503) is False

        assert SP.is_storywriter(writer_by_cfg_role) is True
        assert SP.is_storywriter(writer_by_uid) is True
        assert SP.is_storywriter(plain_user) is False

        assert SP.can_edit_rewards(writer_by_uid) is True
        SP.set_storywriter_rewards_allowed(False)
        assert SP.can_edit_rewards(writer_by_uid) is False
        assert SP.can_edit_rewards(admin) is True

        assert SP.remove_storywriter_user(503) is True
        assert SP.is_storywriter(writer_by_uid) is False
    finally:
        _restore_store(old, store)


def test_story_reader_resolution_rewards_and_battle(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from utils import database as DB
        from cogs.story import story_store as SS
        from cogs.story import story_reader as SR
        from cogs.story import story_match as SM

        av = SS.save_asset("avatar", "Shu", _make_png_bytes((300, 300)))
        npc = SS.save_character("Shu Kurenai", asset_id=av["asset_id"])
        ch1 = SS.save_chapter(
            "Intro", "First chapter", published=True,
            reward_coins=750, reward_xp=100,
            reward_blade="Victory Valkyrie", reward_avatar_id="avatar_s107",
        )
        ch2 = SS.save_chapter("Locked", "Next", published=True, unlock_chapter_id=ch1["chapter_id"])

        player = SimpleNamespace(id=777001, display_name="HeroBlader", display_avatar=None)
        profile = DB._get_user_sync(player.id)
        unlocked, _ = SS.is_chapter_unlocked(profile, ch2)
        assert unlocked is False

        # Speaker resolution across all types
        p_pay = asyncio.run(SR.resolve_speaker_payload(None, "player", None, player))
        n_pay = asyncio.run(SR.resolve_speaker_payload(None, "npc", npc["char_id"], player))
        a_pay = asyncio.run(SR.resolve_speaker_payload(None, "avatar", "avatar_s107", player))
        b_pay = asyncio.run(SR.resolve_speaker_payload(None, "bey", "Victory Valkyrie", player))
        assert p_pay["name"] == "HeroBlader"
        assert n_pay["name"] == "Shu Kurenai" and n_pay["image_bytes"] is not None
        assert a_pay["name"] == "Valt Aoi"
        assert b_pay["blade_name"] == "Victory Valkyrie"

        # First-clear rewards are atomic and one-time
        r1 = SR.claim_chapter_rewards(player.id, ch1)
        assert r1["first_clear"] is True
        assert r1["coins"] == 750
        assert r1["xp"] == 100
        assert r1["blade"] == "Victory Valkyrie"
        assert r1["avatar_name"] == "Valt Aoi"

        coins_after_first = DB._get_user_sync(player.id)["coins"]
        assert coins_after_first >= 750  # 750 reward + any trainer level-up coins

        r2 = SR.claim_chapter_rewards(player.id, ch1)
        assert r2["first_clear"] is False
        assert r2["coins"] == 0
        assert r2["blade"] is None

        prof_after = DB._get_user_sync(player.id)
        assert prof_after["coins"] == coins_after_first
        assert "Victory Valkyrie" in prof_after["inventory"]
        assert "story_campaign:" + ch1["chapter_id"] in prof_after.get("avatar_rewards", {})
        unlocked_after, _ = SS.is_chapter_unlocked(prof_after, ch2)
        assert unlocked_after is True

        # Battle checkpoint builder
        built = SM.build_opponent_blade("Victory Valkyrie", level=90)
        assert built is not None
        blade, _gain = built
        match = SM.StoryBattleMatch(
            None, None, player, blade,
            title="Intro", opponent_name="Valt", opponent_blade_name="Victory Valkyrie",
            level=90, difficulty="elite", avatar_id="avatar_s107", victory_target=3,
        )
        assert match.decided() is False
    finally:
        _restore_store(old, store)


def test_story_reader_busy_guard_and_battle_reservation(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from unittest.mock import AsyncMock, patch
        from cogs.story import story_reader as SR

        ch = {"chapter_id": "ch_test", "title": "Test"}
        scenes = [
            {"scene_id": "s1", "scene_order": 0, "dialogue": "One"},
            {"scene_id": "s2", "scene_order": 1, "dialogue": "Two",
             "battle_json": {"blade": "Victory Valkyrie", "level": 50}},
        ]
        user = SimpleNamespace(id=777002, display_name="Reader", display_avatar=None)
        active = set()
        cog = SimpleNamespace(bot=None, _active=active, release=lambda uid: active.discard(int(uid)))

        async def scenario():
            view = SR.StoryReaderView(cog, user, ch, scenes)
            gate = asyncio.Event()
            started = asyncio.Event()

            async def slow_update(_inter):
                started.set()
                await gate.wait()

            view._update_message = slow_update
            inter1 = SimpleNamespace(
                user=user,
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            )
            inter2 = SimpleNamespace(
                user=user,
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            )

            t1 = asyncio.create_task(view._on_next(inter1))
            await started.wait()
            assert view._busy is True
            await view._on_next(inter2)
            inter2.response.send_message.assert_awaited_once()
            gate.set()
            await t1
            assert view._busy is False
            assert view.idx == 1

            # Double-clicking Battle reserves cog._active before background task awaits
            battle_gate = asyncio.Event()
            async def slow_battle_task(*_a, **_kw):
                try:
                    await battle_gate.wait()
                finally:
                    cog.release(user.id)

            view._run_battle_task = slow_battle_task
            b_inter1 = SimpleNamespace(
                user=user, channel=SimpleNamespace(),
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            )
            b_inter2 = SimpleNamespace(
                user=user, channel=SimpleNamespace(),
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            )
            with patch("cogs.battle.boss.boss_copy.has_equipped_blade", AsyncMock(return_value=True)):
                await view._on_battle(b_inter1)
                assert user.id in active
                await view._on_battle(b_inter2)
                b_inter2.response.send_message.assert_awaited_once()
                battle_gate.set()
                await asyncio.sleep(0)
            assert user.id not in active

        asyncio.run(scenario())
    finally:
        _restore_store(old, store)


def test_story_studio_url_validation_and_subview_permissions(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from unittest.mock import AsyncMock
        from cogs.story import story_permissions as SP
        from cogs.story import story_store as SS
        from cogs.story import story_studio as ST

        async def scenario():
            for bad_url in (
                "ftp://example.com/a.png",
                "http://localhost/secret.png",
                "http://127.0.0.1:8080/x.png",
                "http://169.254.169.254/latest/meta-data",
                "http://10.0.0.1/internal.png",
            ):
                try:
                    await ST._validate_public_image_url(bad_url)
                    assert False, f"Expected rejection for {bad_url}"
                except SS.ImageIngestError:
                    pass

            owner = SimpleNamespace(id=601, roles=[SimpleNamespace(id=1, name="Storywriter")])
            stranger = SimpleNamespace(id=602, roles=[SimpleNamespace(id=1, name="Storywriter")])
            studio = SimpleNamespace(user=owner)
            scene = {"scene_id": "s1", "chapter_id": "c1", "scene_order": 0}
            ch = {"chapter_id": "c1", "title": "Ch"}

            slot_view = ST.SlotPickerView(studio, scene, "left")
            other_inter = SimpleNamespace(
                user=stranger,
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            assert await slot_view.interaction_check(other_inter) is False
            other_inter.response.send_message.assert_awaited_once()

            SP.set_storywriter_rewards_allowed(False)
            reward_view = ST.ChapterRewardPickerView(studio, ch)
            owner_inter = SimpleNamespace(
                user=owner,
                response=SimpleNamespace(send_message=AsyncMock()),
            )
            assert await reward_view.interaction_check(owner_inter) is False
            owner_inter.response.send_message.assert_awaited_once()

        asyncio.run(scenario())
    finally:
        _restore_store(old, store)


def test_story_studio_upload_modal_and_url_assets(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from unittest.mock import AsyncMock, patch
        import discord
        from cogs.story import story_reader as SR
        from cogs.story import story_store as SS
        from cogs.story import story_studio as ST

        async def scenario():
            owner = SimpleNamespace(id=601, roles=[SimpleNamespace(id=1, name="Storywriter")])
            studio = SimpleNamespace(user=owner)

            # 1. Both modals instantiate cleanly in discord.py >= 2.6/2.7 (Label + FileUpload)
            char_modal = ST.CharacterModal(studio, None, require_photo=True)
            bg_modal = ST.BackgroundModal(studio)
            char_payload = char_modal.to_dict()
            bg_payload = bg_modal.to_dict()
            assert len(char_payload["components"]) <= 5
            assert len(bg_payload["components"]) <= 5
            if getattr(discord.ui, "FileUpload", None) is not None:
                assert any(
                    c.get("type") == 18 and c.get("component", {}).get("type") == 19
                    for c in char_payload["components"]
                )
                assert any(
                    c.get("type") == 18 and c.get("component", {}).get("type") == 19
                    for c in bg_payload["components"]
                )

            # 2. URL asset stores 0 blob bytes and resolves in story_reader + preview
            url_asset = SS.save_url_asset(
                "avatar", "Free De La Hoya", "https://cdn.example.com/free.png",
                created_by=601,
            )
            loaded = SS.get_asset(url_asset["asset_id"])
            assert loaded["data"] == b""
            assert loaded["image_url"] == "https://cdn.example.com/free.png"
            assert loaded["mime"] == "image/url"

            listed = SS.list_assets("avatar")
            assert listed[0]["image_url"] == "https://cdn.example.com/free.png"

            npc = SS.save_character("Free", asset_id=url_asset["asset_id"], created_by=601)
            payload = await SR.resolve_speaker_payload(None, "npc", npc["char_id"], owner)
            assert payload["image_bytes"] is None
            assert payload["avatar_url"] == "https://cdn.example.com/free.png"

            # 3. _save_modal_asset handles upload bytes, URL-only, and edit preservation
            fake_att = SimpleNamespace(
                size=128,
                content_type="image/png",
                read=AsyncMock(return_value=_make_png_bytes((200, 200))),
            )
            aid_upload = await ST._save_modal_asset(
                "bg", "Uploaded BG",
                SimpleNamespace(values=[fake_att]),
                SimpleNamespace(value=""),
                created_by=601,
            )
            assert len(SS.get_asset(aid_upload)["data"]) > 0
            assert SS.get_asset(aid_upload)["image_url"] is None

            with patch.object(ST, "_verify_image_url", AsyncMock(return_value="https://cdn.example.com/arena.webp")):
                aid_url = await ST._save_modal_asset(
                    "bg", "Linked BG",
                    SimpleNamespace(values=[]),
                    SimpleNamespace(value="https://cdn.example.com/arena.webp"),
                    created_by=601,
                )
            assert SS.get_asset(aid_url)["data"] == b""
            assert SS.get_asset(aid_url)["image_url"] == "https://cdn.example.com/arena.webp"

            # Editing without re-uploading preserves existing asset
            preserved = await ST._save_modal_asset(
                "bg", "Linked BG",
                SimpleNamespace(values=[]),
                SimpleNamespace(value=""),
                created_by=601,
                existing_asset=SS.get_asset(aid_url),
            )
            assert preserved == aid_url

            # New asset with neither file nor URL raises ImageIngestError
            try:
                await ST._save_modal_asset(
                    "bg", "Empty",
                    SimpleNamespace(values=[]),
                    SimpleNamespace(value=""),
                    created_by=601,
                )
                assert False, "Expected ImageIngestError"
            except SS.ImageIngestError:
                pass

        asyncio.run(scenario())
    finally:
        _restore_store(old, store)


def test_storywriter_restricted_reward_blades(tmp_path):
    old, store = _install_temp_store(tmp_path)
    try:
        from unittest.mock import AsyncMock, patch
        import discord
        from utils import database as DB
        from cogs.admin.actions import ADMIN_ROLE, MASTER_ID
        from cogs.story import story_permissions as SP
        from cogs.story import story_reader as SR
        from cogs.story import story_store as SS
        from cogs.story import story_studio as ST

        writer = SimpleNamespace(id=801, roles=[SimpleNamespace(id=1, name="Storywriter")])
        admin_master = SimpleNamespace(id=MASTER_ID, roles=[])
        admin_role = SimpleNamespace(id=802, roles=[SimpleNamespace(id=2, name=ADMIN_ROLE)])

        # 1. Rarity detection & search filtering
        assert SS.is_restricted_reward_blade("Ultimate Valkyrie") is True
        assert SS.is_restricted_reward_blade("Shadow Dragon King") is True
        assert SS.is_restricted_reward_blade("Victory Valkyrie") is False
        with patch.object(DB, "beyblade_ref", return_value={"name": "State Test", "rarity": "State Exclusive"}):
            assert SS.is_restricted_reward_blade("State Test") is True

        assert SP.can_set_reward_blade(writer, "Ultimate Valkyrie") is False
        assert SP.can_set_reward_blade(writer, "Shadow Dragon King") is False
        assert SP.can_set_reward_blade(writer, "Victory Valkyrie") is True
        assert SP.can_set_reward_blade(admin_master, "Ultimate Valkyrie") is True
        assert SP.can_set_reward_blade(admin_role, "Shadow Dragon King") is True

        writer_excluded = SP.excluded_reward_rarities(writer)
        assert writer_excluded == SS.RESTRICTED_REWARD_RARITIES
        assert SP.excluded_reward_rarities(admin_role) == frozenset()

        valkyries_writer = SS.search_beys("Valkyrie", limit=25, exclude_rarities=writer_excluded)
        assert any(b["name"] == "Victory Valkyrie" for b in valkyries_writer)
        assert not any(b["name"] == "Ultimate Valkyrie" for b in valkyries_writer)

        excl_writer = SS.search_beys("Shadow Dragon King", limit=25, exclude_rarities=writer_excluded)
        assert excl_writer == []

        # Blades with non-restricted rarities (e.g. Mythic with event_exclusive flag) remain eligible
        mythic_writer = SS.search_beys("Diablo Fusion", limit=25, exclude_rarities=writer_excluded)
        assert any(b["name"] == "Diablo Fusion" for b in mythic_writer)

        valkyries_admin = SS.search_beys("Ultimate Valkyrie", limit=25, exclude_rarities=SP.excluded_reward_rarities(admin_role))
        assert any(b["name"] == "Ultimate Valkyrie" for b in valkyries_admin)

        # 2. save_chapter enforcement
        for restricted_name in ("Ultimate Valkyrie", "Shadow Dragon King"):
            try:
                SS.save_chapter("Writer Attempt", reward_blade=restricted_name, edited_by=writer)
                assert False, f"Expected PermissionError for {restricted_name}"
            except PermissionError:
                pass

        admin_ch = SS.save_chapter(
            "Admin Ultimate Chapter",
            published=False,
            reward_coins=250,
            reward_blade="Ultimate Valkyrie",
            created_by=admin_role.id,
            edited_by=admin_role,
        )
        assert SS.is_restricted_reward_blade_approved(
            admin_ch["chapter_id"], "Ultimate Valkyrie", created_by=admin_ch.get("created_by")
        ) is True

        # Non-admin Storywriter can publish / edit metadata on an admin-created chapter without wiping approval
        published_ch = SS.save_chapter(
            "Admin Ultimate Chapter (Published)",
            chapter_id=admin_ch["chapter_id"],
            published=True,
            reward_coins=250,
            reward_blade=admin_ch["reward_blade"],
            edited_by=writer,
        )
        assert published_ch["reward_blade"] == "Ultimate Valkyrie"
        assert SS.is_restricted_reward_blade_approved(
            published_ch["chapter_id"], "Ultimate Valkyrie", created_by=published_ch.get("created_by")
        ) is True

        # 3. Story Studio views (ChapterRewardPickerView restricted; SlotPickerView & BattleSetupView unrestricted)
        async def ui_scenario():
            writer_studio = SimpleNamespace(user=writer, refresh_host_message=AsyncMock())
            admin_studio = SimpleNamespace(user=admin_role, refresh_host_message=AsyncMock())

            w_ch = SS.save_chapter("Writer Chapter", reward_coins=100, edited_by=writer)
            reward_view = ST.ChapterRewardPickerView(writer_studio, w_ch)
            assert "Bot Admin-only" in reward_view.summary()

            search_inter = SimpleNamespace(user=writer, edit_original_response=AsyncMock())
            await reward_view.apply_search(search_inter, "bey", "Ultimate Valkyrie")
            select_item = [c for c in reward_view.children if isinstance(c, discord.ui.Select)][0]
            assert [o.value for o in select_item.options] == ["__none__"]
            assert "Bot Admin-only" in search_inter.edit_original_response.call_args.kwargs["content"]

            # Even a forged callback value is rejected for non-admins
            forged_inter = SimpleNamespace(
                user=writer,
                data={"values": ["Ultimate Valkyrie"]},
                response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
            )
            await reward_view._on_pick("bey")(forged_inter)
            forged_inter.response.send_message.assert_awaited_once()
            forged_inter.response.edit_message.assert_not_awaited()
            assert SS.get_chapter(w_ch["chapter_id"])["reward_blade"] is None

            # Admin picker includes Ultimate Valkyrie and approves it on pick
            admin_reward_view = ST.ChapterRewardPickerView(admin_studio, w_ch)
            admin_search_inter = SimpleNamespace(user=admin_role, edit_original_response=AsyncMock())
            await admin_reward_view.apply_search(admin_search_inter, "bey", "Ultimate Valkyrie")
            admin_select = [c for c in admin_reward_view.children if isinstance(c, discord.ui.Select)][0]
            assert "Ultimate Valkyrie" in [o.value for o in admin_select.options]

            admin_pick_inter = SimpleNamespace(
                user=admin_role,
                data={"values": ["Ultimate Valkyrie"]},
                response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
            )
            await admin_reward_view._on_pick("bey")(admin_pick_inter)
            admin_pick_inter.response.edit_message.assert_awaited_once()
            assert SS.get_chapter(w_ch["chapter_id"])["reward_blade"] == "Ultimate Valkyrie"
            assert SS.is_restricted_reward_blade_approved(w_ch["chapter_id"], "Ultimate Valkyrie") is True

            # ChapterModal reloads fresh chapter so clearing a restricted reward mid-edit does not crash a writer
            stale_snap = SS.get_chapter(w_ch["chapter_id"])
            assert stale_snap["reward_blade"] == "Ultimate Valkyrie"
            modal = ST.ChapterModal(writer_studio, writer, stale_snap)
            modal.title_input._value = "Updated Title"
            modal.desc_input._value = "Updated Desc"
            # Admin clears the reward while the modal is open
            SS.save_chapter(
                stale_snap["title"], stale_snap["description"],
                chapter_id=stale_snap["chapter_id"],
                reward_coins=stale_snap["reward_coins"],
                reward_xp=stale_snap["reward_xp"],
                reward_blade=None,
                edited_by=admin_role,
            )
            modal_inter = SimpleNamespace(
                user=writer,
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await modal.on_submit(modal_inter)
            modal_inter.followup.send.assert_awaited_once()
            after_modal = SS.get_chapter(w_ch["chapter_id"])
            assert after_modal["title"] == "Updated Title"
            assert after_modal["reward_blade"] is None

            # SlotPickerView & BattleSetupView still allow Exclusive/Ultimate for Storywriters
            scene = {"scene_id": "scn_1", "chapter_id": w_ch["chapter_id"], "scene_order": 0}
            slot_view = ST.SlotPickerView(writer_studio, scene, "left")
            await slot_view.apply_search(SimpleNamespace(edit_original_response=AsyncMock()), "bey", "Ultimate Valkyrie")
            slot_sel = [c for c in slot_view.children if isinstance(c, discord.ui.Select)][0]
            assert "Ultimate Valkyrie" in [o.value for o in slot_sel.options]

            battle_view = ST.BattleSetupView(writer_studio, scene)
            await battle_view.apply_search(SimpleNamespace(edit_original_response=AsyncMock()), "bey", "Shadow Dragon King")
            battle_sel = [c for c in battle_view.children if isinstance(c, discord.ui.Select)][0]
            assert "Shadow Dragon King" in [o.value for o in battle_sel.options]

        asyncio.run(ui_scenario())

        # Normal chapter save does not read story_config unnecessarily
        with patch.object(SS, "_set_admin_approved_reward_blade") as mock_set_approved:
            normal_ch = SS.save_chapter("Normal Chapter", reward_blade="Victory Valkyrie", edited_by=writer)
            SS.save_chapter("Normal Chapter 2", chapter_id=normal_ch["chapter_id"], edited_by=writer)
        mock_set_approved.assert_not_called()

        # 4. Claim-time enforcement & blocked indicator in Studio UI
        player = SimpleNamespace(id=777901, display_name="ClaimTester", display_avatar=None)
        res_ok = SR.claim_chapter_rewards(player.id, published_ch)
        assert res_ok["first_clear"] is True
        assert res_ok["coins"] == 250
        assert res_ok["blade"] == "Ultimate Valkyrie"
        assert "Ultimate Valkyrie" in DB._get_user_sync(player.id)["inventory"]

        # Legacy unapproved chapter saved directly in DB by a non-admin writer
        legacy_row = {
            "chapter_id": "chp_legacy_unapproved",
            "sort_order": 99,
            "title": "Legacy Restricted",
            "description": "",
            "cover_asset_id": None,
            "published": True,
            "unlock_chapter_id": None,
            "reward_coins": 300,
            "reward_xp": 0,
            "reward_blade": "Shadow Dragon King",
            "reward_avatar_id": None,
            "created_by": str(writer.id),
            "updated_at": 1.0,
        }
        store.story_chapter_put(legacy_row)
        legacy_picker = ST.ChapterRewardPickerView(SimpleNamespace(user=admin_role), legacy_row)
        assert "blocked" in legacy_picker.summary()
        studio_view = ST.StoryStudioView(SimpleNamespace(), admin_role, tab="chapters")
        studio_view.selected_chapter_id = legacy_row["chapter_id"]
        assert "blocked" in studio_view.embed().fields[0].value

        res_blocked = SR.claim_chapter_rewards(player.id, legacy_row)
        assert res_blocked["first_clear"] is True
        assert res_blocked["coins"] == 300
        assert res_blocked["blade"] is None
        assert "Shadow Dragon King" not in DB._get_user_sync(player.id)["inventory"]

        # Delete chapter cleans up admin approval record
        assert SS.delete_chapter(published_ch["chapter_id"]) is True
        assert published_ch["chapter_id"] not in SS._get_admin_approved_reward_blades()

        # Staff access (Owner-granted only): can set Ultimate in Story Studio, not Exclusive or owner-bound
        from cogs.admin import actions as A
        old_state_path = A.STATE_PATH
        A.STATE_PATH = str(tmp_path / "story_admin_state.json")
        A.reload_state()
        try:
            staff_user = SimpleNamespace(id=803, roles=[])
            assert SP.is_storywriter(SimpleNamespace(id=804, roles=[SimpleNamespace(id=3, name="Staff")])) is False
            A.grant_staff_access(staff_user.id)

            assert SP.is_storywriter(staff_user) is True
            assert SP.can_edit_rewards(staff_user) is True
            assert SP.excluded_reward_rarities(staff_user) == SS.ADMIN_ONLY_REWARD_RARITIES
            assert SP.can_set_reward_blade(staff_user, "Ultimate Valkyrie") is True
            assert SP.can_set_reward_blade(staff_user, "Shadow Dragon King") is False
            assert SP.can_set_reward_blade(staff_user, "Janus Bahamut") is False

            for bad_blade in ("Shadow Dragon King", "Janus Bahamut"):
                try:
                    SS.save_chapter("Staff Restricted Attempt", reward_blade=bad_blade, edited_by=staff_user)
                    assert False, f"Expected PermissionError for {bad_blade} by Staff"
                except PermissionError:
                    pass

            staff_ch = SS.save_chapter("Staff Ultimate Chapter", reward_coins=50, edited_by=staff_user)

            async def staff_studio_scenario():
                staff_studio = SimpleNamespace(user=staff_user, refresh_host_message=AsyncMock())
                staff_picker = ST.ChapterRewardPickerView(staff_studio, staff_ch)
                assert "Exclusive Beyblades are Bot Admin-only" in staff_picker.summary()

                await staff_picker.apply_search(SimpleNamespace(user=staff_user, edit_original_response=AsyncMock()), "bey", "Shadow Dragon King")
                excl_sel = [c for c in staff_picker.children if isinstance(c, discord.ui.Select)][0]
                assert [o.value for o in excl_sel.options] == ["__none__"]

                await staff_picker.apply_search(SimpleNamespace(user=staff_user, edit_original_response=AsyncMock()), "bey", "Janus Bahamut")
                owner_sel = [c for c in staff_picker.children if isinstance(c, discord.ui.Select)][0]
                assert [o.value for o in owner_sel.options] == ["__none__"]

                await staff_picker.apply_search(SimpleNamespace(user=staff_user, edit_original_response=AsyncMock()), "bey", "Ultimate Valkyrie")
                ult_sel = [c for c in staff_picker.children if isinstance(c, discord.ui.Select)][0]
                assert "Ultimate Valkyrie" in [o.value for o in ult_sel.options]

                pick_inter = SimpleNamespace(
                    user=staff_user,
                    data={"values": ["Ultimate Valkyrie"]},
                    response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
                )
                await staff_picker._on_pick("bey")(pick_inter)
                pick_inter.response.edit_message.assert_awaited_once()
                assert SS.get_chapter(staff_ch["chapter_id"])["reward_blade"] == "Ultimate Valkyrie"
                assert SS.is_restricted_reward_blade_approved(staff_ch["chapter_id"], "Ultimate Valkyrie") is True

            asyncio.run(staff_studio_scenario())
            staff_player = SimpleNamespace(id=777902, display_name="StaffClaimTester", display_avatar=None)
            staff_claim = SR.claim_chapter_rewards(staff_player.id, SS.get_chapter(staff_ch["chapter_id"]))
            assert staff_claim["blade"] == "Ultimate Valkyrie"
        finally:
            A.STATE_PATH = old_state_path
            A.reload_state()
    finally:
        _restore_store(old, store)
