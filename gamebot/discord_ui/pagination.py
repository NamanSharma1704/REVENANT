"""Button-based paginator for slash command results."""

from __future__ import annotations

import discord

NO_MENTIONS = discord.AllowedMentions.none()


class Paginator(discord.ui.View):
    """Shows one page (a list of up to 10 embeds) at a time with navigation buttons.

    Only the user who ran the command can turn pages; buttons disable on timeout.
    """

    def __init__(self, pages: list[list[discord.Embed]], author_id: int, timeout: float = 300) -> None:
        super().__init__(timeout=timeout)
        self.pages = pages
        self.author_id = author_id
        self.index = 0
        self.message: discord.InteractionMessage | discord.WebhookMessage | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        last = len(self.pages) - 1
        self.first.disabled = self.prev.disabled = self.index == 0
        self.next.disabled = self.last.disabled = self.index >= last
        self.counter.label = f"{self.index + 1} / {len(self.pages)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run the command yourself to browse these results.", ephemeral=True)
            return False
        return True

    async def _show(self, interaction: discord.Interaction) -> None:
        self._sync_buttons()
        await interaction.response.edit_message(embeds=self.pages[self.index], view=self)

    @discord.ui.button(label="«", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = 0
        await self._show(interaction)

    @discord.ui.button(label="‹ Prev", style=discord.ButtonStyle.primary)
    async def prev(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        await self._show(interaction)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:  # pragma: no cover
        await interaction.response.defer()

    @discord.ui.button(label="Next ›", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = min(len(self.pages) - 1, self.index + 1)
        await self._show(interaction)

    @discord.ui.button(label="»", style=discord.ButtonStyle.secondary)
    async def last(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = len(self.pages) - 1
        await self._show(interaction)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def send_pages(
    interaction: discord.Interaction,
    pages: list[list[discord.Embed]],
    *,
    empty_message: str,
    ephemeral: bool = True,
    content: str | None = None,
) -> None:
    """Reply to an interaction (deferred or not) with paginated embeds.

    Replies are private by default ("Only you can see this"), so command
    results never clutter a channel. Automatic feed posts are not affected.
    """
    pages = [p for p in pages if p]
    send = interaction.followup.send if interaction.response.is_done() else None
    if not pages:
        embed = discord.Embed(description=empty_message, color=discord.Color.light_grey())
        if send:
            await send(embed=embed, ephemeral=ephemeral, allowed_mentions=NO_MENTIONS)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=ephemeral, allowed_mentions=NO_MENTIONS)
        return

    kwargs = {"embeds": pages[0], "ephemeral": ephemeral, "allowed_mentions": NO_MENTIONS}
    if content:
        kwargs["content"] = content
    if len(pages) == 1:
        if send:
            await send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)
        return

    view = Paginator(pages, author_id=interaction.user.id)
    if send:
        view.message = await send(view=view, wait=True, **kwargs)
    else:
        await interaction.response.send_message(view=view, **kwargs)
        view.message = await interaction.original_response()
