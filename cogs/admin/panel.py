"""Admin panel and recovery/admin utility commands."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from ..ui import panel_kit as K
from . import actions as A

log = logging.getLogger("beyblade_bot.admin")
PANEL_TIMEOUT = 300
COLOUR = 0x5865F2
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_ASSET_BYTES = 8 * 1024 * 1024


def _asset_paths():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "data", "beyblades.json"), os.path.join(root, "assets", "beys")


def _asset_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def _safe_asset_stem(name: str) -> str:
    # Keep human-readable names while preventing path traversal / invalid filename chars.
    stem = re.sub(r'[\\/:*?"<>|]+', "_", str(name)).strip().strip(".")
    return stem or "bey"


def _load_asset_state():
    roster_path, assets_dir = _asset_paths()
    from utils.database import load_beyblades
    roster = load_beyblades()
    os.makedirs(assets_dir, exist_ok=True)
    local = set()
    for filename in os.listdir(assets_dir):
        stem, ext = os.path.splitext(filename)
        if ext.lower() in IMAGE_EXTS:
            local.add(_asset_key(stem))
    missing = []
    for roster_key, data in roster.items():
        name = (data or {}).get("name") or roster_key
        if _asset_key(name) not in local and _asset_key(roster_key) not in local:
            missing.append(str(name))
    missing.sort(key=str.casefold)
    return roster, assets_dir, missing


async def _send(interaction: discord.Interaction, result: A.Result) -> None:
    embeds = list(result.embeds) if result.embeds else ([result.embed] if result.embed is not None else [])
    kwargs: dict = {}
    if embeds:
        kwargs["embeds"] = embeds[:10]
    if result.file is not None:
        kwargs["file"] = result.file
    if result.view is not None:
        kwargs["view"] = result.view
    content = result.message or ("" if embeds else "Done.")
    if content:
        kwargs["content"] = content
    if interaction.response.is_done():
        await interaction.followup.send(ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(ephemeral=True, **kwargs)
    for chunk in (embeds[i:i + 10] for i in range(10, len(embeds), 10)):
        await interaction.followup.send(embeds=chunk, ephemeral=True)


class _StaffPanelSpec(K.PanelSpec):
    colour = COLOUR
    timeout = PANEL_TIMEOUT
    placeholder = "Pick an action…"
    scope = "admin"

    def categories(self, user):
        return A.categories_for(user, scope=self.scope)

    def actions(self, category: str, user):
        actions = A.actions_in(category, user, scope=self.scope)
        if category == "codes":
            # The visual builder is the primary route; the old free-text
            # spec remains available as an explicitly advanced option.
            actions.sort(key=lambda action: action.key != "code_builder")
        return [_as_panel_action(a) for a in actions]

    def intro(self, panel) -> str:
        n = sum(len(A.actions_in(k, panel.invoker, scope=self.scope)) for k in A.CATEGORY_ORDER)
        return f"-# {n} action(s) available to you"

    async def execute(self, action, panel, interaction) -> None:
        ctx = A.ActionCtx(bot=panel.bot, guild=panel.guild, invoker=panel.invoker,
                          invoker_id=getattr(panel.invoker, "id", 0), target=panel.target,
                          target_id=panel.target_id, amount=panel.amount, text=panel.text,
                          channel=panel.channel, guild_choice=panel.guild_choice,
                          corruption_form=(getattr(panel, "corruption_form", None)
                                           if self.scope == "admin" and action.key == "givebey" else None),
                          corruption_boost=(getattr(panel, "corruption_boost", None)
                                            if self.scope == "admin" and action.key == "givebey" else None))
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        result = await A.run(action.key, ctx, scope=self.scope)
        log.info("[%s] %s ran %s → %s", self.scope, getattr(panel.invoker, "id", "?"), action.key,
                 "ok" if result.ok else "refused")
        await _send(interaction, result)


class AdminSpec(_StaffPanelSpec):
    title = "🛠️  Admin"
    scope = "admin"

    def may_open(self, user) -> bool:
        return A.is_admin(user)


class StaffSpec(_StaffPanelSpec):
    title = "🛠️  Staff"
    scope = "staff"

    def may_open(self, user) -> bool:
        return A.is_staff(user)

    def intro(self, panel) -> str:
        base = super().intro(panel)
        if not A.is_owner(panel.invoker):
            return f"{base} · up to Ultimate tier"
        return base


def _as_panel_action(a: A.Action) -> K.PanelAction:
    return K.PanelAction(key=a.key, label=a.label, description=a.description,
                         category=a.category, needs=a.needs, confirm=a.confirm,
                         long_text=(a.category == "announce"),
                         draft=(A.update_note if a.key == "announce_update" else None))


class _CorruptionGrantSelect(discord.ui.Select):
    def __init__(self, panel):
        from utils import corruption_awards as CA
        chosen = panel.corruption_form or CA.NORMAL
        super().__init__(placeholder="Corruption form (optional)", row=4,
                         options=[discord.SelectOption(label=label, value=key, default=key == chosen)
                                  for key, label in CA.choices()])
        self.panel = panel

    @K.guard
    async def callback(self, interaction):
        from utils import corruption_awards as CA
        if (interaction.user.id != self.panel.invoker.id or not A.is_owner(interaction.user)
                or self.panel.action_key != "givebey"):
            return await interaction.response.send_message("Not authorized for this grant.", ephemeral=True)
        self.panel.corruption_form = CA.selection(self.values[0])
        self.panel.corruption_boost = None
        await self.panel.refresh(interaction)


class _AdminGiveBeyModal(K.InputModal):
    def __init__(self, panel, action):
        super().__init__(panel, action)
        self.chosen = panel.corruption_form
        self.target_id = panel.target_id
        from utils import corruption_awards as CA
        self.title = f"Give Beyblade ({CA.label(self.chosen) or 'Normal'})"
        self.boost = None
        if CA.boost_unlocked(self.chosen):
            # Five message rows are already used by the admin panel. Put the
            # actual Boost picker next to the Bey name in the grant modal.
            self.remove_item(self.text_field)
            self.add_item(discord.ui.Label(text="Beyblade name or ID", component=self.text_field))
            self.boost = discord.ui.Select(placeholder="Choose Corruption Boost",
                min_values=1, max_values=1,
                options=[discord.SelectOption(label=label, value=key, default=key == "AUTO")
                         for key, label in CA.boost_choices()])
            self.add_item(discord.ui.Label(text="Corruption Boost level", component=self.boost))

    @K.guard
    async def on_submit(self, interaction):
        if (interaction.user.id != self.panel.invoker.id or not A.is_owner(interaction.user)
                or self.panel.action_key != "givebey"
                or self.panel.target_id != self.target_id
                or self.panel.corruption_form != self.chosen):
            return await interaction.response.send_message("Grant selection changed. Reopen the action.", ephemeral=True)
        from utils import corruption_awards as CA
        raw = self.boost.values[0] if self.boost is not None and self.boost.values else "AUTO"
        try:
            selected = None if raw == "AUTO" else CA.validate_boost(self.chosen, raw)
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        self.panel.corruption_boost = selected
        try:
            await super().on_submit(interaction)
        finally:
            self.panel.corruption_boost = None


class _AdminGiveBeyRun(K.RunButton):
    @K.guard
    async def callback(self, interaction):
        panel = self.panel
        action = panel.selected()
        if (interaction.user.id != panel.invoker.id or not A.is_owner(interaction.user)
                or action is None or action.key != "givebey"):
            return await interaction.response.send_message("Not authorized for this grant.", ephemeral=True)
        if panel.target_id is None:
            return await interaction.response.send_message("Pick a recipient first.", ephemeral=True)
        await interaction.response.send_modal(_AdminGiveBeyModal(panel, action))


class AdminPanel(K.PanelView):
    def __init__(self, bot, invoker, guild, channel):
        self.corruption_form = None
        self.corruption_boost = None
        super().__init__(AdminSpec(), bot, invoker, guild, channel)

    def build(self):
        if self.action_key != "givebey":
            self.corruption_form = None
            self.corruption_boost = None
        super().build()
        if self.action_key == "givebey" and A.is_owner(self.invoker):
            for child in list(self.children):
                if isinstance(child, (K.RunButton, K.CloseButton)):
                    self.remove_item(child)
            self.add_item(_AdminGiveBeyRun(self))
            self.add_item(K.CloseButton(self))
            self.add_item(_CorruptionGrantSelect(self))

    def embed(self):
        e = super().embed()
        if self.action_key == "givebey" and A.is_owner(self.invoker):
            from utils import corruption_awards as CA
            e.add_field(name="Corruption form", value=CA.label(self.corruption_form) or "Normal", inline=False)
            if CA.boost_unlocked(self.corruption_form):
                e.add_field(name="Corruption Boost", value="Choose Lv1–10 on Run (default Lv1).", inline=False)
        return e


class StaffPanel(K.PanelView):
    def __init__(self, bot, invoker, guild, channel):
        super().__init__(StaffSpec(), bot, invoker, guild, channel)


class _StaffUserSelect(discord.ui.UserSelect):
    def __init__(self, view: "StaffManageView") -> None:
        super().__init__(placeholder="Pick a user to add or remove…", min_values=1, max_values=1, row=0)
        self.panel = view

    async def callback(self, interaction: discord.Interaction) -> None:
        user = self.values[0]
        self.panel.selected_id = user.id
        self.panel.note = ""
        await interaction.response.edit_message(embed=self.panel.embed(), view=self.panel)


class StaffManageView(discord.ui.View):
    """Master-only single-panel picker to add, remove, and list Staff users."""

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.selected_id: int | None = None
        self.note = ""
        self.add_item(_StaffUserSelect(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not A.is_master(interaction.user):
            await interaction.response.send_message("Only the bot master owner can manage Staff.", ephemeral=True)
            return False
        return True

    def embed(self) -> discord.Embed:
        users = A.staff_users()
        lines = [f"• <@{uid}> (`{uid}`)" for uid in users[:40]]
        if len(users) > 40:
            lines.append(f"…and **{len(users) - 40}** more.")
        desc = "\n".join(lines) if lines else "*No non-owner Staff granted yet.*"
        if self.selected_id:
            desc += f"\n\nSelected: <@{self.selected_id}> (`{self.selected_id}`)"
        if self.note:
            desc += f"\n{self.note}"
        e = discord.Embed(title="🛠️  Manage Staff", description=desc[:4096], colour=COLOUR)
        e.set_footer(text="Only the bot master owner can add or remove Staff. Server roles do not grant access.")
        return e

    @discord.ui.button(label="Add Staff", emoji="➕", style=discord.ButtonStyle.success, row=1)
    async def add_staff(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        if not self.selected_id:
            self.note = "⚠️ Pick a user first."
        elif A.grant_staff_access(self.selected_id):
            self.note = f"🛠️ Added <@{self.selected_id}> to **Staff**."
        else:
            self.note = f"ℹ️ <@{self.selected_id}> already has **Staff** access."
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Remove Staff", emoji="➖", style=discord.ButtonStyle.danger, row=1)
    async def remove_staff(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        if not self.selected_id:
            self.note = "⚠️ Pick a user first."
        elif A.revoke_staff_access(self.selected_id):
            self.note = f"✅ Removed <@{self.selected_id}> from **Staff**."
        else:
            self.note = f"ℹ️ <@{self.selected_id}> does not have **Staff** access."
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        self.note = ""
        await interaction.response.edit_message(embed=self.embed(), view=self)


class MissingBeySelect(discord.ui.Select):
    def __init__(self, names: list[str]):
        options = [discord.SelectOption(label=n[:100], value=n) for n in names[:25]]
        super().__init__(placeholder="Choose a missing Bey…", min_values=1, max_values=1,
                         options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        view: AssetUploadView = self.view
        view.selected_bey = self.values[0]
        await interaction.response.edit_message(content=view.content(), view=view)


class AssetUploadView(discord.ui.View):
    """Interactive missing-art picker. Upload uses Discord's native attachment option."""
    def __init__(self, owner_id: int, total: int, missing: list[str]):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.total = total
        self.missing = missing
        self.selected_bey = missing[0] if len(missing) == 1 else None
        if missing:
            self.add_item(MissingBeySelect(missing))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not A.is_admin(interaction.user):
            await interaction.response.send_message("Not authorized.", ephemeral=True)
            return False
        return True

    def content(self) -> str:
        found = self.total - len(self.missing)
        selected = f"\nSelected: **{self.selected_bey}**" if self.selected_bey else "\nChoose a Bey above, then press **Upload Photo**."
        preview = "\n".join(f"• {n}" for n in self.missing[:15])
        more = f"\n…and **{len(self.missing)-15}** more." if len(self.missing) > 15 else ""
        return (f"🖼️ **Bey Asset Check**\nDatabase: **{self.total}** · Found: **{found}** · "
                f"Missing: **{len(self.missing)}**{selected}\n\n{preview}{more}")

    @discord.ui.button(label="Upload Photo", emoji="📤", style=discord.ButtonStyle.primary, row=1)
    async def upload(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_bey:
            return await interaction.response.send_message("Choose a missing Bey first.", ephemeral=True)
        await interaction.response.send_modal(AssetUploadModal(self, self.selected_bey))

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            roster, _, missing = _load_asset_state()
        except (OSError, json.JSONDecodeError) as exc:
            return await interaction.response.send_message(f"⚠️ Asset check failed: `{type(exc).__name__}`", ephemeral=True)
        self.total = len(roster)
        self.missing = missing
        self.selected_bey = None
        self.clear_items()
        if missing:
            self.add_item(MissingBeySelect(missing))
            self.add_item(self.upload)
            self.add_item(self.refresh)
            await interaction.response.edit_message(content=self.content(), view=self)
        else:
            await interaction.response.edit_message(content=f"✅ **Bey Asset Check**\nAll **{self.total}** database Beys now have local artwork.", view=None)


class AssetUploadModal(discord.ui.Modal, title="Upload Bey Photo"):
    # discord.py supports FileUpload in modals on versions exposing this component.
    def __init__(self, parent: AssetUploadView, bey_name: str):
        super().__init__(timeout=180)
        self.parent_view = parent
        self.bey_name = bey_name
        file_upload_cls = getattr(discord.ui, "FileUpload", None)
        if file_upload_cls is None:
            self.photo = None
            self.url = discord.ui.TextInput(label="Image URL", placeholder="Paste a direct PNG/JPG/WEBP URL", required=True)
            self.add_item(self.url)
        else:
            self.photo = file_upload_cls(label="Bey image", required=True, min_values=1, max_values=1)
            self.add_item(self.photo)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.owner_id or not A.is_admin(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)

        _, assets_dir, _ = _load_asset_state()

        if self.photo is not None:
            attachment = self.photo.values[0]
            ext = os.path.splitext(attachment.filename or "")[1].lower()
            if ext not in IMAGE_EXTS:
                return await interaction.response.send_message("❌ Use PNG, JPG, JPEG, or WEBP.", ephemeral=True)
            if attachment.size and attachment.size > MAX_ASSET_BYTES:
                return await interaction.response.send_message("❌ Image is too large. Maximum size is 8 MB.", ephemeral=True)
            if attachment.content_type and not attachment.content_type.startswith("image/"):
                return await interaction.response.send_message("❌ The uploaded file must be an image.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                destination = os.path.join(assets_dir, _safe_asset_stem(self.bey_name) + ext)
                temp = destination + ".uploading"
                await attachment.save(temp)
                os.replace(temp, destination)
            except Exception as exc:
                log.exception("Failed to save Bey asset for %s", self.bey_name)
                return await interaction.followup.send(f"❌ Upload failed: `{type(exc).__name__}`", ephemeral=True)
        else:
            url_str = (self.url.value or "").strip()
            parsed = urllib.parse.urlparse(url_str)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return await interaction.response.send_message("❌ Invalid image URL. Must start with http:// or https://.", ephemeral=True)

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url_str) as resp:
                        if resp.status != 200:
                            return await interaction.followup.send(f"❌ Could not download image (HTTP {resp.status}).", ephemeral=True)
                        content_type = (resp.headers.get("Content-Type") or "").lower()
                        path_ext = os.path.splitext(parsed.path)[1].lower()
                        if path_ext in IMAGE_EXTS:
                            ext = path_ext
                        elif "png" in content_type:
                            ext = ".png"
                        elif "jpeg" in content_type or "jpg" in content_type:
                            ext = ".jpg"
                        elif "webp" in content_type:
                            ext = ".webp"
                        else:
                            return await interaction.followup.send("❌ URL must point to a PNG, JPG, JPEG, or WEBP image.", ephemeral=True)

                        data = await resp.read()
                        if len(data) > MAX_ASSET_BYTES:
                            return await interaction.followup.send("❌ Image is too large. Maximum size is 8 MB.", ephemeral=True)
                        if not data:
                            return await interaction.followup.send("❌ Downloaded image file was empty.", ephemeral=True)

                        destination = os.path.join(assets_dir, _safe_asset_stem(self.bey_name) + ext)
                        temp = destination + ".uploading"
                        with open(temp, "wb") as f:
                            f.write(data)
                        os.replace(temp, destination)
            except Exception as exc:
                log.exception("Failed to download Bey asset from %s for %s", url_str, self.bey_name)
                return await interaction.followup.send(f"❌ Download failed: `{type(exc).__name__}`", ephemeral=True)

        # Invalidate in-memory art caches so battle cards and info cards immediately detect the new asset
        try:
            import utils.image_generator
            utils.image_generator.clear_cache()
        except Exception:
            pass
        try:
            import utils.info_card
            utils.info_card.refresh_art_index()
        except Exception:
            pass

        try:
            roster, _, missing = _load_asset_state()
        except Exception:
            roster, missing = {}, []

        self.parent_view.total = len(roster)
        self.parent_view.missing = missing
        self.parent_view.selected_bey = None
        await interaction.followup.send(
            f"✅ **{self.bey_name}** artwork uploaded to `assets/beys/`.\n"
            f"Missing assets remaining: **{len(missing)}**.\nRun `/checkbeyassets` again or press **Refresh** on the checker.",
            ephemeral=True)


class AdminCog(commands.Cog, name="Admin"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return A.is_admin(ctx.author)

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if isinstance(error, (commands.CheckFailure, commands.MissingRequiredArgument, commands.BadArgument)):
            return
        log.error("[admin] %s", error, exc_info=error)

    @app_commands.command(name="admin", description="[Admin] Every admin action, in one panel")
    async def admin(self, interaction: discord.Interaction) -> None:
        if not A.is_admin(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        panel = AdminPanel(self.bot, interaction.user, interaction.guild, interaction.channel)
        await interaction.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)

    @app_commands.command(name="staff", description="[Staff] Server tools & redeem codes (up to Ultimate)")
    async def staff(self, interaction: discord.Interaction) -> None:
        if not A.is_staff(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        panel = StaffPanel(self.bot, interaction.user, interaction.guild, interaction.channel)
        await interaction.response.send_message(embed=panel.embed(), view=panel, ephemeral=True)

    @app_commands.command(name="checkbeyassets", description="[Admin] Find and upload missing Bey artwork")
    async def check_bey_assets(self, interaction: discord.Interaction) -> None:
        if not A.is_admin(interaction.user):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            roster, _, missing = _load_asset_state()
        except (OSError, json.JSONDecodeError) as exc:
            return await interaction.followup.send(f"⚠️ Could not read Bey assets: `{type(exc).__name__}`", ephemeral=True)
        total = len(roster)
        if not missing:
            return await interaction.followup.send(
                f"✅ **Bey Asset Check**\nAll **{total}** database Beys have a local asset in `assets/beys/`.", ephemeral=True)
        view = AssetUploadView(interaction.user.id, total, missing)
        await interaction.followup.send(view.content(), view=view, ephemeral=True)

    @commands.command(name="sync", hidden=True)
    async def sync(self, ctx: commands.Context, scope: str = "guild") -> None:
        res = await A.do_sync(self.bot, ctx.guild, scope)
        await ctx.send(res.message or "Done.")

    @commands.command(name="reload", hidden=True)
    async def reload_cogs(self, ctx: commands.Context) -> None:
        res = await A.do_reload(self.bot)
        await ctx.send(content=res.message or None, embed=res.embed)

    @commands.command(name="version", aliases=["build", "ver"], hidden=True)
    async def version(self, ctx: commands.Context) -> None:
        res = await A.do_version(self.bot)
        await ctx.send(content=res.message or None, embed=res.embed)

    @commands.group(name="admin", hidden=True, invoke_without_command=True)
    async def admin_prefix(self, ctx: commands.Context) -> None:
        return

    @admin_prefix.group(name="system", hidden=True, invoke_without_command=True)
    async def admin_system_prefix(self, ctx: commands.Context) -> None:
        return

    async def _dispatch_uid_access(
        self,
        ctx: commands.Context,
        mode: str,
        target: str,
        *,
        grant_key: str,
        revoke_key: str,
        list_key: str,
        usage: str,
    ) -> None:
        if not A.may_run(A.REGISTRY[grant_key], ctx.author):
            return
        op = (mode or "list").strip().lower()
        if op == "list":
            res = await A.run(
                list_key,
                A.ActionCtx(bot=self.bot, guild=ctx.guild, invoker=ctx.author, invoker_id=ctx.author.id),
            )
            return await ctx.send(content=res.message or None, embed=res.embed)
        digits = re.sub(r"\D+", "", target or "")
        if not digits:
            return await ctx.send(usage)
        uid = int(digits)
        if op in ("grant", "add"):
            action_key = grant_key
        elif op in ("revoke", "remove"):
            action_key = revoke_key
        else:
            return await ctx.send(usage)
        res = await A.run(
            action_key,
            A.ActionCtx(bot=self.bot, guild=ctx.guild, invoker=ctx.author, invoker_id=ctx.author.id, target_id=uid),
        )
        await ctx.send(content=res.message or None, embed=res.embed)

    @admin_system_prefix.command(name="corruption", hidden=True)
    async def admin_system_corruption(
        self, ctx: commands.Context, mode: str = "list", target: str = ""
    ) -> None:
        """Owner/admin-only Corruption Mode access control; silent for unauthorized users."""
        await self._dispatch_uid_access(
            ctx, mode, target,
            grant_key="corruption_grant",
            revoke_key="corruption_revoke",
            list_key="corruption_list",
            usage="Usage: `;admin system corruption <grant|revoke|list> <user_id>`",
        )

    @admin_prefix.command(name="staff", hidden=True)
    async def admin_staff(self, ctx: commands.Context, mode: str = "list", target: str = "") -> None:
        """Master-only Staff access control; silent for unauthorized users."""
        if not A.is_master(ctx.author):
            return
        await self._dispatch_uid_access(
            ctx, mode, target,
            grant_key="staff_grant",
            revoke_key="staff_revoke",
            list_key="staff_list",
            usage="Usage: `;admin staff <add|remove|list> <@user|user_id>`",
        )

    @commands.command(name="staffrole", aliases=["staffaccess"], hidden=True)
    async def staffrole(self, ctx: commands.Context, mode: str = "list", target: str = "") -> None:
        """Master-only Staff access control; silent for unauthorized users."""
        if not A.is_master(ctx.author):
            return
        await self._dispatch_uid_access(
            ctx, mode, target,
            grant_key="staff_grant",
            revoke_key="staff_revoke",
            list_key="staff_list",
            usage="Usage: `;staffrole <add|remove|list> <@user|user_id>`",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot))
