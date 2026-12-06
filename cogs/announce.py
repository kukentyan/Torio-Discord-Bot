"""/updatelog: post an update log (release notes) as an embed, written in a form, checked in a preview first.

Flow: /updatelog [channel] [mention] -> form (title, text, release link) -> private preview with
Post / Edit / Cancel -> posted in the channel, the mention above the embed (a mention inside an embed does not ping).
Owners only. The bot needs "Mention @everyone" in the channel for the ping to work.
"""
import asyncio
import os

import discord
from discord import app_commands
from discord.ext import commands

from utils.github_info import RELEASES_URL, get_latest_release

GUILD_ID = os.getenv("GUILD_ID")
OWNER_ROLE_ID = 1447409601107722372
SUPPORT_CHANNEL_URL = "https://discord.com/channels/1447408228798304359/1447414790510346290"
TORIOLOGO = os.getenv("TORIOLOGO", "")
EMBED_COLOR = 0x5865F2

TITLE_MAX = 256
BODY_MAX = 4000  # form limit; embed description allows 4096

MENTIONS = {
    "everyone": ("@everyone", discord.AllowedMentions(everyone=True)),
    "here": ("@here", discord.AllowedMentions(everyone=True)),
    "none": ("", discord.AllowedMentions.none()),
}


class Draft:
    def __init__(self, channel: discord.abc.Messageable, mention: str, title: str, body: str, url: str):
        self.channel = channel
        self.mention = mention
        self.title = title
        self.body = body
        self.url = url

    def embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=self.title[:TITLE_MAX],
            url=self.url or None,
            description=self.body[:4096],
            color=EMBED_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text="Torio Client")
        return embed

    def link_view(self) -> discord.ui.View:
        """The buttons on the posted message: link buttons only, so they keep working after a restart."""
        view = discord.ui.View(timeout=None)
        if self.url:
            view.add_item(discord.ui.Button(label="Release page", url=self.url, emoji="📦"))
        view.add_item(discord.ui.Button(label="Report a bug (#support)", url=SUPPORT_CHANNEL_URL, emoji="💬"))
        return view


class UpdateLogModal(discord.ui.Modal, title="Update log"):
    def __init__(self, draft: Draft):
        super().__init__(timeout=1800)  # time to write the text
        self.draft = draft
        self.title_input = discord.ui.TextInput(
            label="Title", default=draft.title[:TITLE_MAX], max_length=TITLE_MAX,
            placeholder="Pre-release v2.3.0-beta.1",
        )
        self.body_input = discord.ui.TextInput(
            label="Text (Discord markdown)", style=discord.TextStyle.paragraph,
            default=draft.body[:BODY_MAX] or None, max_length=BODY_MAX,
            placeholder="# ✨ Updates\n\n### Version Support\n* Added support for Minecraft **26.65**.",
        )
        self.url_input = discord.ui.TextInput(
            label="Release link (optional)", default=draft.url or None, required=False, max_length=300,
            placeholder=RELEASES_URL,
        )
        self.add_item(self.title_input)
        self.add_item(self.body_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction):
        url = self.url_input.value.strip()
        if url and not url.startswith(("https://", "http://")):
            url = ""
        self.draft.title = self.title_input.value.strip()
        self.draft.body = self.body_input.value.strip()
        self.draft.url = url
        await show_preview(interaction, self.draft)


def preview_text(draft: Draft) -> str:
    where = getattr(draft.channel, "mention", "this channel")
    ping = MENTIONS[draft.mention][0] or "no mention"
    return f"**Preview** — will be posted in {where} with {ping}. Only you can see this."


async def show_preview(interaction: discord.Interaction, draft: Draft):
    view = PreviewView(draft, interaction.user.id)
    if interaction.message is not None and interaction.message.flags.ephemeral:
        # Submitted from "Edit": update the preview that is already there.
        await interaction.response.edit_message(content=preview_text(draft), embed=draft.embed(), view=view)
    else:
        await interaction.response.send_message(preview_text(draft), embed=draft.embed(), view=view, ephemeral=True)


class PreviewView(discord.ui.View):
    def __init__(self, draft: Draft, author_id: int):
        super().__init__(timeout=1800)
        self.draft = draft
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author_id

    @discord.ui.button(label="Post", style=discord.ButtonStyle.success, emoji="📢")
    async def post(self, interaction: discord.Interaction, button: discord.ui.Button):
        mention, allowed = MENTIONS[self.draft.mention]
        try:
            message = await self.draft.channel.send(
                content=mention or None,
                embed=self.draft.embed(),
                view=self.draft.link_view(),
                allowed_mentions=allowed,
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "I cannot post in that channel (missing permission).", ephemeral=True
            )
            return
        self.stop()
        await interaction.response.edit_message(content=f"Posted: {message.jump_url}", embed=None, view=None)

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary, emoji="✏️")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(UpdateLogModal(self.draft))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class Announce(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="updatelog", description="Post an update log as an embed (Owners only)")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.checks.has_role(OWNER_ROLE_ID)
    @app_commands.describe(
        channel="Where to post it (default: this channel)",
        mention="Who to ping above the embed (default: @everyone)",
    )
    @app_commands.choices(mention=[
        app_commands.Choice(name="@everyone", value="everyone"),
        app_commands.Choice(name="@here", value="here"),
        app_commands.Choice(name="No mention", value="none"),
    ])
    async def updatelog(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
        mention: app_commands.Choice[str] | None = None,
    ):
        # Start from the newest GitHub release: "Pre-release vX" / "Release vX" and its page.
        # A form must be opened within 3 seconds: do not wait long on GitHub.
        try:
            rel = await asyncio.wait_for(get_latest_release(), timeout=2)
        except asyncio.TimeoutError:
            rel = {"tag": "", "url": RELEASES_URL, "prerelease": True}
        kind = "Pre-release" if rel.get("prerelease") else "Release"
        title = f"{kind} {rel['tag']} {TORIOLOGO}".strip() if rel["tag"] else ""
        url = rel["url"] if rel["url"] != RELEASES_URL else ""

        draft = Draft(
            channel=channel or interaction.channel,
            mention=mention.value if mention else "everyone",
            title=title,
            body="",
            url=url,
        )
        await interaction.response.send_modal(UpdateLogModal(draft))


async def setup(bot: commands.Bot):
    await bot.add_cog(Announce(bot))
