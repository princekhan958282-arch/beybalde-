"""Inventory-owned, paginated multiselect and explicit bulk-sale confirmation."""
from __future__ import annotations

import logging

import discord

from utils.database import get_user, mutate_user
from utils.bey_bulk_sale import build_quote, restrict_quote, settle_bulk_sale
from utils.mobile_ui import trunc

PAGE_SIZE = 12
log = logging.getLogger(__name__)


class BulkSalePanel:
    def __init__(self, view, groups):
        self.view = view
        self.groups = groups
        self.selected = set()
        self.page = 0
        self.preview = None
        self.receipt = None
        self.busy = False

    def _shown(self):
        return self.preview if self.preview is not None else self.groups

    def _pages(self):
        return max(1, -(-len(self._shown()) // PAGE_SIZE))

    def _page_groups(self):
        self.page = max(0, min(self.page, self._pages() - 1))
        return self._shown()[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]

    def _chosen(self):
        return [g for g in self.groups if g.key in self.selected]

    def _totals(self):
        groups = self.preview if self.preview is not None else self._chosen()
        return sum(g.count for g in groups), sum(g.value for g in groups)

    def build_embed(self):
        if self.receipt is not None:
            sold, earned, balance, requested = self.receipt
            skipped = requested - sold
            text = (f"Sold **{sold:,} Beyblade(s)** for 🪙 **{earned:,}**.\n"
                    f"New balance: **{balance:,} coins**.")
            if skipped:
                text += f"\n**{skipped:,}** protected, changed or missing copies were skipped."
            return discord.Embed(title="Bulk Sell — Complete" if sold else "Bulk Sell — Nothing sold",
                                 description=text, color=discord.Color.green() if sold else discord.Color.orange())

        count, coins = self._totals()
        lines = []
        for group in self._page_groups():
            mark = "✅" if self.preview is not None or group.key in self.selected else "▫️"
            line = f"{mark} **{trunc(group.name, 85)} ×{group.count:,}** — {group.value:,} coins"
            if group.owned > group.count:
                line += f" ({group.owned - group.count:,} kept)"
            lines.append(line)
        if self.preview is not None:
            head = ("**Confirm irreversible sale.** Only the previewed copies can be sold. "
                    "Any newly protected copy will be skipped.")
            title = "Bulk Sell — Review & Confirm"
        else:
            head = ("Select Beyblade types to sell their entire eligible stack, or use Select All "
                    "across every page. ⭐ Favorites, equipped, Exclusive and other protected Beys are excluded.")
            title = "💰 Bulk Sell — Select Beys"
        body = head + "\n\n" + ("\n".join(lines) or "*No eligible Beyblades.*")
        body += f"\n\n**Selected: {count:,} Beys • 🪙 {coins:,} coins**\n"
        body += "Mounted parts return to your parts inventory."
        e = discord.Embed(title=title, description=body, color=discord.Color.orange())
        e.set_footer(text=f"Page {self.page + 1}/{self._pages()} • Select All includes all pages")
        return e

    async def _valid(self, interaction):
        if (interaction.user.id == self.view.owner.id and self.view.can_edit and
                self.view.bulk_sale is self and not self.view.is_finished() and not self.busy):
            return True
        await self.view._error(interaction, "This bulk-sale panel is no longer available or is processing.")
        return False

    def _button(self, label, row, callback, *, style=discord.ButtonStyle.secondary, disabled=False):
        button = discord.ui.Button(label=label, row=row, style=style, disabled=disabled)
        async def run(interaction):
            if await self._valid(interaction):
                await callback(interaction)
        button.callback = run
        self.view.add_item(button)

    def _nav(self, row):
        async def previous(interaction):
            self.page = max(0, self.page - 1)
            await self.view._refresh(interaction)
        async def following(interaction):
            self.page = min(self._pages() - 1, self.page + 1)
            await self.view._refresh(interaction)
        self._button("◀ Previous", row, previous, disabled=self.page == 0)
        self.view.add_item(discord.ui.Button(label=f"Page {self.page + 1}/{self._pages()}",
                                             row=row, disabled=True))
        self._button("Next ▶", row, following, disabled=self.page >= self._pages() - 1)

    def build_components(self):
        if self.receipt is not None:
            self._button("↩ Return to Inventory", 0, self._back)
            return
        if self.preview is not None:
            snapshot = self.preview
            count, _ = self._totals()
            self._nav(0)
            async def confirm(interaction):
                if self.preview is not snapshot or not snapshot:
                    return await self.view._error(interaction, "This sale preview changed. Review it again.")
                await self._confirm(interaction, snapshot)
            self._button(f"Confirm Sell {count:,} Beys", 1, confirm,
                         style=discord.ButtonStyle.danger, disabled=not count)
            self._button("Edit Selection", 1, self._edit_selection)
            self._button("Cancel", 1, self._back)
            return

        groups = self._page_groups()
        if groups:
            options = [discord.SelectOption(label=f"{trunc(g.name, 73)} ×{g.count:,}",
                       value=g.key, description=f"{g.count:,} of {g.owned:,} eligible • {g.value:,} coins",
                       default=g.key in self.selected) for g in groups]
            select = discord.ui.Select(placeholder="Select Beyblade types to sell…", options=options,
                                        min_values=0, max_values=len(options), row=0)
            keys = {g.key for g in groups}
            page = self.page
            async def change(interaction):
                if not await self._valid(interaction):
                    return
                if self.preview is not None or page != self.page:
                    return await self.view._error(interaction, "The sale selection page changed.")
                values = set(interaction.data.get("values") or [])
                if not values <= keys:
                    return await self.view._error(interaction, "Choose only the Beyblade types on this page.")
                self.selected.difference_update(keys)
                self.selected.update(values)
                await self.view._refresh(interaction)
            select.callback = change
            self.view.add_item(select)
        self._nav(1)
        self._button("Select All", 2, self._select_all, disabled=not self.groups)
        self._button("Clear Selection", 2, self._clear, disabled=not self.selected)
        self._button("Preview Sale", 2, self._preview, style=discord.ButtonStyle.primary,
                     disabled=not self.selected)
        self._button("↩ Back", 2, self._back)

    async def _select_all(self, interaction):
        if self.preview is not None:
            return await self.view._error(interaction, "Return to selection first.")
        self.selected = {g.key for g in self.groups}
        await self.view._refresh(interaction)

    async def _clear(self, interaction):
        if self.preview is not None:
            return await self.view._error(interaction, "Return to selection first.")
        self.selected.clear()
        await self.view._refresh(interaction)

    async def _preview(self, interaction):
        if self.preview is not None or not self.selected:
            return await self.view._error(interaction, "Select at least one Beyblade type.")
        self.busy = True
        chosen = self._chosen()
        try:
            await self.view._defer_update(interaction)
            fresh = build_quote(await get_user(self.view.owner.id), self.view.owner.id)
            self.preview = restrict_quote(chosen, fresh)
            self.page = 0
            await self.view._refresh(interaction)
        except Exception:
            log.exception("Could not refresh bulk-sale preview")
            await self.view._error(interaction, "Couldn't refresh the sale preview. Reopen inventory and try again.")
        finally:
            self.busy = False

    async def _edit_selection(self, interaction):
        self.preview = None
        self.page = 0
        await self.view._refresh(interaction)

    async def _confirm(self, interaction, snapshot):
        self.busy = True
        requested = sum(g.count for g in snapshot)
        try:
            await self.view._defer_update(interaction)
            try:
                sold, earned, balance = await mutate_user(
                    self.view.owner.id,
                    lambda p: settle_bulk_sale(p, self.view.owner.id, snapshot))
            except Exception:
                log.exception("Bulk-sale settlement failed")
                # Do not silently repeat a destructive transaction if the
                # connection failed while returning its result.
                self.preview = None
                self.selected.clear()
                await self.view._error(interaction, "Couldn't verify the sale. Reopen inventory to check your balance before retrying.")
                return
            self.receipt = (len(sold), earned, balance, requested)
            self.preview = None
            self.selected.clear()
            try:
                await self.view._refresh(interaction)
            except discord.HTTPException:
                # The transaction is already committed. A broken message edit
                # must not lose the receipt or repeat the sale.
                log.warning("Bulk-sale receipt edit failed; sending follow-up")
                await interaction.followup.send(
                    f"Sold {len(sold):,} Bey(s) for {earned:,} coins. New balance: {balance:,}. "
                    f"{requested-len(sold):,} skipped. Reopen `;inv` to refresh.",
                    ephemeral=True)
        finally:
            self.busy = False

    async def _back(self, interaction):
        self.busy = True
        try:
            await self.view._defer_update(interaction)
            await self.view._load_cache()
            self.view.bulk_sale = None
            self.view.copy_group, self.view.copy_page = None, 0
            self.view.detail = None
            self.view.category, self.view.page = "bey", 0
            self.view.rarity = None
            await self.view._refresh(interaction)
        finally:
            self.busy = False
