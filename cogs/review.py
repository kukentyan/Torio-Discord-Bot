"""Anonymous reviews in #rate-the-client: the bot posts them as "Anonymous person".

- /reviewsetup (Owners) posts the "Anonymous Rating" panel in REVIEW_CHANNEL_ID with a "Write a review" button.
- Anti-spam: one review per person per 24h, account >= 7 days old, in the server >= 24h, at most 5 reviews per
  10 minutes from everyone, no links, no repeated text, and /reviewblock for people who abuse it.
- Button -> pick 1-5 stars (only you see it) -> a form for the text -> the bot posts the review with no name.
- The panel moves back to the bottom of the channel after each review, so the button is always easy to find.
- Who wrote which review is kept in data/reviews.json for AUTHOR_RETENTION (7 days) only, so Owners can stop abuse
  (/reviewauthor); then it is erased. Members never see it. The panel says so.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

logger = logging.getLogger("bot.review")

GUILD_ID = os.getenv("GUILD_ID")
REVIEW_CHANNEL_ID = 1548206782223220746
OWNER_ROLE_ID = 1447409601107722372
REVIEW_COOLDOWN = 24 * 3600
PANEL_DELAY = 5  # seconds of quiet before the panel moves back to the bottom
AUTHOR_RETENTION = 7 * 24 * 3600  # who wrote a review is erased after this

# Anti-spam
MIN_ACCOUNT_AGE = 7 * 24 * 3600     # Discord account at least 7 days old
MIN_MEMBER_AGE = 24 * 3600          # in the server for at least 24 hours
BURST_LIMIT, BURST_WINDOW = 5, 600  # at most 5 reviews from everyone together per 10 minutes
_LINK_RE = re.compile(
    r"(https?://|www\.|discord\.gg|discord(app)?\.com/invite|\b[a-z0-9-]+\.(com|net|org|gg|io|xyz|ru|me)\b)",
    re.IGNORECASE,
)
WRITE_ID = "review:write"
COLOR = 0xF5B700

DATA_DIR = Path(__file__).parent.parent / "data"
DATA_FILE = DATA_DIR / "reviews.json"


def stars(n: int) -> str:
    return "⭐" * n + "☆" * (5 - n)


class PanelView(discord.ui.View):
    def __init__(self, cog: "Review"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Write a review", emoji="✍️", style=discord.ButtonStyle.primary, custom_id=WRITE_ID)
    async def write(self, interaction: discord.Interaction, button: discord.ui.Button):
        problem = self.cog.check_member(interaction.user)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.send_message(
            "How many stars do you give Torio Client?", view=StarView(self.cog), ephemeral=True
        )


class StarSelect(discord.ui.Select):
    def __init__(self, cog: "Review"):
        self.cog = cog
        labels = {5: "Excellent", 4: "Good", 3: "Okay", 2: "Bad", 1: "Terrible"}
        options = [discord.SelectOption(label=f"{n} - {labels[n]}", emoji="⭐", description=stars(n), value=str(n))
                   for n in (5, 4, 3, 2, 1)]
        super().__init__(placeholder="Choose a rating...", options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReviewModal(self.cog, int(self.values[0])))


class StarView(discord.ui.View):
    def __init__(self, cog: "Review"):
        super().__init__(timeout=600)
        self.add_item(StarSelect(cog))


class ReviewModal(discord.ui.Modal):
    def __init__(self, cog: "Review", rating: int):
        super().__init__(title=f"Your review ({rating}/5)", timeout=1800)
        self.cog = cog
        self.rating = rating
        self.text = discord.ui.TextInput(
            label="What do you think of the client?", style=discord.TextStyle.paragraph,
            min_length=10, max_length=1000,
            placeholder="What you like, what could be better... Your name will not be shown.",
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.post_review(interaction, self.rating, self.text.value.strip())


class Review(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.data = {"next_id": 1, "panel_message_id": None, "reviews": []}
        self._panel_lock = asyncio.Lock()
        self._repost_task: asyncio.Task | None = None
        self._load()

    async def cog_load(self):
        self.bot.add_view(PanelView(self))
        self.purge_loop.start()

    async def cog_unload(self):
        self.purge_loop.cancel()

    def purge_authors(self):
        """Erases who wrote each review once it is older than AUTHOR_RETENTION."""
        cutoff = time.time() - AUTHOR_RETENTION
        changed = False
        for r in self.data["reviews"]:
            if r.get("user_id") and r["time"] < cutoff:
                r["user_id"] = None
                changed = True
        if changed:
            self._save()

    @tasks.loop(hours=1)
    async def purge_loop(self):
        self.purge_authors()

    def _load(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not DATA_FILE.exists():
            return
        try:
            self.data.update(json.loads(DATA_FILE.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            logger.exception("Failed to load reviews")

    def _save(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        DATA_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def check_member(self, member: discord.abc.User) -> str | None:
        """Why this person cannot post a review now, or None."""
        now = time.time()
        if member.id in self.data.setdefault("blocked", []):
            return "You cannot post reviews."
        left = self.cooldown_left(member.id)
        if left:
            return f"You can post one review every 24 hours. Try again in about {max(1, round(left / 3600))} hour(s)."
        if now - member.created_at.timestamp() < MIN_ACCOUNT_AGE:
            return "Your Discord account is too new to post reviews."
        joined = getattr(member, "joined_at", None)
        if joined is None or now - joined.timestamp() < MIN_MEMBER_AGE:
            return "You can post a review after you have been in the server for 24 hours."
        recent = [r for r in self.data["reviews"] if now - r["time"] < BURST_WINDOW]
        if len(recent) >= BURST_LIMIT:
            return "Many reviews were posted just now. Please try again in a few minutes."
        return None

    @staticmethod
    def text_hash(text: str) -> str:
        normalized = re.sub(r"\W+", "", text.lower())
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()

    def check_text(self, text: str) -> str | None:
        """Why this review text is refused, or None."""
        if _LINK_RE.search(text):
            return "Links are not allowed in reviews."
        h = self.text_hash(text)
        if any(r.get("hash") == h for r in self.data["reviews"][-200:]):
            return "The same review was already posted."
        return None

    def cooldown_left(self, user_id: int) -> float:
        last = max((r["time"] for r in self.data["reviews"] if r["user_id"] == user_id), default=0)
        return max(0.0, REVIEW_COOLDOWN - (time.time() - last))

    # ------------------------------------------------------------ panel

    def panel_embed(self) -> discord.Embed:
        return discord.Embed(
            title="Anonymous Rating",
            description=(
                "Your review is posted as **Anonymous person**.\n"
                "-# 1 per 24h • No links • Logs are kept for 7 days to prevent abuse"
            ),
            color=COLOR,
        )

    async def channel(self) -> discord.TextChannel | None:
        channel = self.bot.get_channel(REVIEW_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(REVIEW_CHANNEL_ID)
            except discord.HTTPException:
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def repost_panel(self, channel: discord.TextChannel):
        """Deletes the old panel and posts it again at the bottom of the channel."""
        async with self._panel_lock:  # a review and a typed message at once must not leave two panels
            old_id = self.data.get("panel_message_id")
            if old_id:
                try:
                    await channel.get_partial_message(old_id).delete()
                except discord.HTTPException:
                    pass
            message = await channel.send(embed=self.panel_embed(), view=PanelView(self))
            self.data["panel_message_id"] = message.id
            self._save()

    def schedule_repost(self, channel: discord.TextChannel):
        """Moves the panel down PANEL_DELAY seconds after the last message, so a burst of messages moves it once."""
        if self._repost_task and not self._repost_task.done():
            self._repost_task.cancel()

        async def later():
            await asyncio.sleep(PANEL_DELAY)
            try:
                await self.repost_panel(channel)
            except discord.HTTPException:
                logger.warning("Could not move the review panel")

        self._repost_task = asyncio.create_task(later())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Anything written by hand in the channel (staff, or anyone allowed to type) pushes the panel up: put it back.
        if message.channel.id != REVIEW_CHANNEL_ID or message.author.id == self.bot.user.id:
            return
        if not self.data.get("panel_message_id"):
            return  # no panel set up yet
        self.schedule_repost(message.channel)

    # ------------------------------------------------------------ posting

    async def post_review(self, interaction: discord.Interaction, rating: int, text: str):
        problem = self.check_member(interaction.user) or self.check_text(text)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        channel = await self.channel()
        if channel is None:
            await interaction.response.send_message("The review channel could not be found.", ephemeral=True)
            return

        rid = self.data["next_id"]
        embed = discord.Embed(title=f"{stars(rating)}  {rating}/5", description=text, color=COLOR,
                              timestamp=discord.utils.utcnow())
        embed.set_author(name="Anonymous person")
        embed.set_footer(text=f"Review #{rid}")
        try:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await interaction.response.send_message("I cannot post in the review channel.", ephemeral=True)
            return

        self.data["reviews"].append({
            "id": rid, "user_id": interaction.user.id, "stars": rating,
            "message_id": message.id, "time": int(time.time()), "hash": self.text_hash(text),
        })
        self.data["next_id"] = rid + 1
        self._save()
        await interaction.response.send_message(f"✅ Your review was posted anonymously: {message.jump_url}",
                                                ephemeral=True)
        try:
            await self.repost_panel(channel)
        except discord.HTTPException:
            logger.warning("Could not move the review panel")

    # ------------------------------------------------------------ commands

    @app_commands.command(name="reviewsetup", description="Post the anonymous review panel (Owners only)")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.checks.has_role(OWNER_ROLE_ID)
    async def reviewsetup(self, interaction: discord.Interaction):
        channel = await self.channel()
        if channel is None:
            await interaction.response.send_message("The review channel could not be found.", ephemeral=True)
            return
        await interaction.response.send_message(f"Review panel posted in {channel.mention}.", ephemeral=True)
        await self.repost_panel(channel)

    @app_commands.command(name="reviewauthor", description="See who wrote a review, to stop abuse (Owners only)")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.checks.has_role(OWNER_ROLE_ID)
    @app_commands.describe(review="The review number (Review #N)")
    async def reviewauthor(self, interaction: discord.Interaction, review: int):
        self.purge_authors()
        r = next((r for r in self.data["reviews"] if r["id"] == review), None)
        if r is None:
            await interaction.response.send_message("No review with that number.", ephemeral=True)
            return
        if not r.get("user_id"):
            await interaction.response.send_message(
                f"Review #{review} is older than 7 days: its author was erased.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"Review #{review} ({r['stars']}/5) was written by <@{r['user_id']}> (`{r['user_id']}`) "
            f"<t:{r['time']}:R>. Only you can see this.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="reviewblock", description="Block or unblock someone from posting reviews (Owners only)")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.checks.has_role(OWNER_ROLE_ID)
    @app_commands.describe(user="The member to block or unblock")
    async def reviewblock(self, interaction: discord.Interaction, user: discord.User):
        blocked = self.data.setdefault("blocked", [])
        if user.id in blocked:
            blocked.remove(user.id)
            msg = f"{user.mention} can post reviews again."
        else:
            blocked.append(user.id)
            msg = f"{user.mention} can no longer post reviews."
        self._save()
        await interaction.response.send_message(msg, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        # A deleted review no longer counts toward the average (the author's cooldown stays).
        for r in self.data["reviews"]:
            if r["message_id"] == payload.message_id and not r.get("deleted"):
                r["deleted"] = True
                self._save()
                break


async def setup(bot: commands.Bot):
    await bot.add_cog(Review(bot))
