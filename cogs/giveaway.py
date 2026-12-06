"""Giveaways in the giveaway channel: /giveaway start | end | reroll | cancel.

The giveaway message:  🎉 Giveaway / 🎉 Giveaway ended, the prize as a heading, Ends | Winners | Entries,
Requirements, How the prize is paid (optional), "Giveaway #N" and four buttons:
- 🎉 Enter: join (press again to leave). Checks the required role, if one was set.
- 👥 Entries: shows who entered (only to the person who pressed it).
- 🎁 Claim prize: only on an ended giveaway with "How the prize is paid"; for the winners, it shows those
  instructions and tells the host in the channel that the prize was claimed.
- 🔔 Giveaway ping: gives or takes the "Giveaway ping" role, which new giveaways ping.

When the time is up (or /giveaway end) winners are drawn and announced with a "Giveaway winner" embed, the winners
pinged above it. reroll draws new winners from entrants who have not won yet.

Survives restarts: giveaways are saved in data/giveaways.json, the buttons are persistent and a background loop ends
giveaways whose time has passed (also those that ended while the bot was offline).
Commands: Owners (or administrators) only, and only in GIVEAWAY_CHANNEL_ID.
"""
import datetime
import json
import logging
import os
import random
import re
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

logger = logging.getLogger("bot.giveaway")

GUILD_ID = os.getenv("GUILD_ID")
GIVEAWAY_CHANNEL_ID = 1553574231537750078
OWNER_ROLE_ID = 1447409601107722372
PING_ROLE_NAME = "Giveaway ping"
COLOR = 0xB8E62E
ENDED_COLOR = 0x4F545C
MAX_DURATION = 60 * 60 * 24 * 60  # 60 days

ENTER_ID = "giveaway:join"
ENTRIES_ID = "giveaway:entries"
CLAIM_ID = "giveaway:claim"
PING_ID = "giveaway:ping"

DATA_DIR = Path(__file__).parent.parent / "data"
DATA_FILE = DATA_DIR / "giveaways.json"

_DURATION_RE = re.compile(r"(\d+)\s*(w|d|h|m|s)", re.IGNORECASE)
_UNIT = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> int | None:
    """"1d12h", "30m", "2w", "1h 30m" -> seconds. None if not understood."""
    text = text.strip().lower()
    if not text or _DURATION_RE.sub("", text).strip():
        return None
    seconds = sum(int(n) * _UNIT[u] for n, u in _DURATION_RE.findall(text))
    return seconds or None


def is_host(member: discord.Member) -> bool:
    return member.guild_permissions.administrator or any(r.id == OWNER_ROLE_ID for r in member.roles)


def mentions(ids: list[int]) -> str:
    return ", ".join(f"<@{u}>" for u in ids)


class GiveawayView(discord.ui.View):
    """The buttons under a giveaway. Registered once without a message as the persistent handler for every
    giveaway (custom_id decides), and built per message with only the buttons that message should show."""

    def __init__(self, cog: "Giveaway", g: dict | None = None):
        super().__init__(timeout=None)
        self.cog = cog
        if g is None:
            return  # persistent handler: every button
        if g["ended"]:
            self.enter.disabled = True
        if not (g["ended"] and not g.get("cancelled") and g.get("prize_info") and g["winner_ids"]):
            self.remove_item(self.claim)

    @discord.ui.button(label="Enter", emoji="🎉", style=discord.ButtonStyle.success, custom_id=ENTER_ID)
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.toggle_entry(interaction)

    @discord.ui.button(label="Entries", emoji="👥", style=discord.ButtonStyle.secondary, custom_id=ENTRIES_ID)
    async def entries(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_entries(interaction)

    @discord.ui.button(label="Claim prize", emoji="🎁", style=discord.ButtonStyle.primary, custom_id=CLAIM_ID)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.claim_prize(interaction)

    @discord.ui.button(label="Giveaway ping", emoji="🔔", style=discord.ButtonStyle.secondary, custom_id=PING_ID)
    async def ping(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.toggle_ping_role(interaction)


class Giveaway(commands.GroupCog, group_name="giveaway", group_description="Giveaways (Owners only)"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.data = {"next_id": 1, "giveaways": {}}
        self.dirty: set[str] = set()  # giveaways whose entry count changed since the last message edit
        self._load()

    async def cog_load(self):
        self.bot.add_view(GiveawayView(self))
        self.end_loop.start()

    async def cog_unload(self):
        self.end_loop.cancel()

    # ------------------------------------------------------------ storage

    def _load(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not DATA_FILE.exists():
            return
        try:
            self.data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            self.data.setdefault("next_id", 1)
            self.data.setdefault("giveaways", {})
        except (OSError, json.JSONDecodeError):
            logger.exception("Failed to load giveaways")

    def _save(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        DATA_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get(self, gid: int) -> dict | None:
        return self.data["giveaways"].get(str(gid))

    def by_message(self, message: discord.Message | None) -> dict | None:
        if message is None:
            return None
        return next((g for g in self.data["giveaways"].values() if g["message_id"] == message.id), None)

    # ------------------------------------------------------------ embeds

    def giveaway_embed(self, g: dict) -> discord.Embed:
        ended = g["ended"]
        lines = [f"## {g['prize']}"]
        if g.get("description"):
            lines.append(g["description"])
        if ended:
            if g.get("cancelled"):
                lines.append("❌ This giveaway was cancelled.")
            elif g["winner_ids"]:
                label = "Winners" if len(g["winner_ids"]) > 1 else "Winner"
                lines.append(f"{label}: {mentions(g['winner_ids'])}")
            else:
                lines.append("No valid entries, so there is no winner.")

        embed = discord.Embed(
            title="🎉 Giveaway ended" if ended else "🎉 Giveaway",
            description="\n".join(lines),
            color=ENDED_COLOR if ended else COLOR,
            timestamp=datetime.datetime.fromtimestamp(g["ends_at"], tz=datetime.timezone.utc),
        )
        embed.add_field(name="Ended" if ended else "Ends",
                        value=f"<t:{g['ends_at']}:R>\n<t:{g['ends_at']}:f>", inline=True)
        embed.add_field(name="Winners", value=f"**{g['winners']}**", inline=True)
        embed.add_field(name="Entries", value=f"**{len(g['entrants'])}**", inline=True)

        role_id = g.get("required_role_id")
        requirement = f"• Must have the <@&{role_id}> role" if role_id else "• Anyone in the server can enter"
        embed.add_field(name="Requirements", value=requirement, inline=False)
        if g.get("prize_info"):
            embed.add_field(name="How the prize is paid", value=g["prize_info"], inline=False)
        embed.set_footer(text=f"Giveaway #{g['id']}")
        return embed

    def winner_embed(self, g: dict, winner_ids: list[int], jump_url: str | None) -> discord.Embed:
        lines = [f"**{g['prize']}**", "", f"Congratulations to {mentions(winner_ids)}!"]
        if g.get("prize_info"):
            lines.append("Press **🎁 Claim prize** on the giveaway to get your prize.")
        if jump_url:
            lines.append(jump_url)
        embed = discord.Embed(title="🎉 Giveaway winner", description="\n".join(lines), color=COLOR)
        embed.set_footer(text=f"Giveaway #{g['id']}")
        return embed

    async def fetch_message(self, g: dict) -> discord.Message | None:
        channel = self.bot.get_channel(g["channel_id"])
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(g["channel_id"])
            except discord.HTTPException:
                return None
        try:
            return await channel.fetch_message(g["message_id"])
        except discord.HTTPException:
            return None

    async def refresh(self, g: dict):
        message = await self.fetch_message(g)
        if message:
            try:
                await message.edit(embed=self.giveaway_embed(g), view=GiveawayView(self, g))
            except discord.HTTPException:
                logger.warning("Could not edit giveaway #%s", g["id"])
        return message

    # ------------------------------------------------------------ buttons

    async def toggle_entry(self, interaction: discord.Interaction):
        g = self.by_message(interaction.message)
        if g is None or g["ended"] or g["ends_at"] <= time.time():
            await interaction.response.send_message("This giveaway has ended.", ephemeral=True)
            return
        role_id = g.get("required_role_id")
        if role_id and not any(r.id == role_id for r in getattr(interaction.user, "roles", [])):
            await interaction.response.send_message(
                f"You need the <@&{role_id}> role to enter this giveaway.", ephemeral=True
            )
            return
        uid = interaction.user.id
        if uid in g["entrants"]:
            g["entrants"].remove(uid)
            msg = f"You left the giveaway for **{g['prize']}**."
        else:
            g["entrants"].append(uid)
            msg = f"🎉 You entered the giveaway for **{g['prize']}**! Good luck. (Press **Enter** again to leave.)"
        self._save()
        self.dirty.add(str(g["id"]))  # the count on the message is updated by the loop
        await interaction.response.send_message(msg, ephemeral=True)

    async def show_entries(self, interaction: discord.Interaction):
        g = self.by_message(interaction.message)
        if g is None:
            await interaction.response.send_message("Giveaway not found.", ephemeral=True)
            return
        ids = g["entrants"]
        if not ids:
            text = "No entries yet."
        else:
            shown, length = [], 0
            for u in ids:
                item = f"<@{u}>"
                if length + len(item) + 2 > 3800:
                    break
                shown.append(item)
                length += len(item) + 2
            text = ", ".join(shown)
            if len(shown) < len(ids):
                text += f"\n… and {len(ids) - len(shown)} more"
            if interaction.user.id in ids:
                text = "✅ You are entered.\n\n" + text
        embed = discord.Embed(title=f"👥 Entries ({len(ids)})", description=text, color=COLOR)
        embed.set_footer(text=f"Giveaway #{g['id']}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def claim_prize(self, interaction: discord.Interaction):
        g = self.by_message(interaction.message)
        if g is None or not g["ended"] or not g.get("prize_info"):
            await interaction.response.send_message("There is no prize to claim here.", ephemeral=True)
            return
        uid = interaction.user.id
        if uid not in g["winner_ids"]:
            await interaction.response.send_message("Only the winner can claim this prize.", ephemeral=True)
            return
        first_time = uid not in g.setdefault("claimed_ids", [])
        if first_time:
            g["claimed_ids"].append(uid)
            self._save()
        embed = discord.Embed(title="🎁 Claim your prize", color=COLOR,
                              description=f"**{g['prize']}**\n\n{g['prize_info']}")
        embed.set_footer(text=f"Giveaway #{g['id']}")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        if first_time:
            await interaction.channel.send(
                f"🎁 <@{uid}> claimed **{g['prize']}** (Giveaway #{g['id']}). <@{g['host_id']}>",
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(g["host_id"])]),
            )

    async def ping_role(self, guild: discord.Guild, create: bool) -> discord.Role | None:
        role = discord.utils.get(guild.roles, name=PING_ROLE_NAME)
        if role is None and create:
            try:
                role = await guild.create_role(name=PING_ROLE_NAME, mentionable=True,
                                               reason="Giveaway ping role (opt-in)")
            except discord.Forbidden:
                return None
        return role

    async def toggle_ping_role(self, interaction: discord.Interaction):
        member = interaction.user
        if interaction.guild is None or not isinstance(member, discord.Member):
            return
        role = await self.ping_role(interaction.guild, create=True)
        if role is None:
            await interaction.response.send_message(
                "The Giveaway ping role is not available (the bot needs Manage Roles).", ephemeral=True
            )
            return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Giveaway ping off")
                msg = "🔕 You will no longer be pinged for new giveaways."
            else:
                await member.add_roles(role, reason="Giveaway ping on")
                msg = "🔔 You will be pinged for new giveaways."
        except discord.Forbidden:
            msg = "I cannot change that role (it must be below the bot's highest role)."
        await interaction.response.send_message(msg, ephemeral=True)

    # ------------------------------------------------------------ drawing

    def draw(self, g: dict, count: int, exclude: set[int]) -> list[int]:
        guild = self.bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
        pool = [u for u in g["entrants"] if u not in exclude and (guild is None or guild.get_member(u) is not None)]
        return random.sample(pool, min(count, len(pool)))

    async def announce(self, g: dict, winner_ids: list[int], message: discord.Message | None, reroll=False):
        channel = message.channel if message else self.bot.get_channel(g["channel_id"])
        if channel is None or not winner_ids:
            return  # "no winner" is shown on the giveaway itself
        await channel.send(
            content=" ".join(f"<@{u}>" for u in winner_ids) + (" (reroll)" if reroll else ""),
            embed=self.winner_embed(g, winner_ids, message.jump_url if message else None),
            allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
        )

    async def finish(self, g: dict, cancelled: bool = False):
        g["ended"] = True
        g["cancelled"] = cancelled
        g["ends_at"] = min(g["ends_at"], int(time.time()))
        g["winner_ids"] = [] if cancelled else self.draw(g, g["winners"], set())
        self._save()
        self.dirty.discard(str(g["id"]))
        message = await self.refresh(g)
        if not cancelled:
            await self.announce(g, g["winner_ids"], message)

    @tasks.loop(seconds=10)
    async def end_loop(self):
        now = time.time()
        for g in list(self.data["giveaways"].values()):
            if g["ended"]:
                continue
            try:
                if g["ends_at"] <= now:
                    await self.finish(g)
                elif str(g["id"]) in self.dirty:
                    self.dirty.discard(str(g["id"]))
                    await self.refresh(g)
            except Exception:
                logger.exception("Giveaway loop failed for #%s", g["id"])

    @end_loop.before_loop
    async def before_end_loop(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------ commands

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.channel_id != GIVEAWAY_CHANNEL_ID:
            await interaction.response.send_message(
                f"Giveaway commands can only be used in <#{GIVEAWAY_CHANNEL_ID}>.", ephemeral=True
            )
            return False
        if not isinstance(interaction.user, discord.Member) or not is_host(interaction.user):
            await interaction.response.send_message("Only Owners can manage giveaways.", ephemeral=True)
            return False
        return True

    async def giveaway_autocomplete(self, interaction: discord.Interaction, current: str):
        items = sorted(self.data["giveaways"].values(), key=lambda g: -g["id"])
        return [
            app_commands.Choice(name=(f"#{g['id']} {g['prize']}" + (" (ended)" if g["ended"] else ""))[:100],
                                value=g["id"])
            for g in items if current in str(g["id"]) or current.lower() in g["prize"].lower()
        ][:25]

    @app_commands.command(name="start", description="Start a giveaway")
    @app_commands.describe(
        prize="What the winner gets (e.g. Discord Nitro)",
        duration="How long it runs: 30m, 12h, 1d, 1d12h, 1w",
        winners="Number of winners (default 1)",
        description="Extra text under the prize (optional)",
        prize_info="How the prize is paid / how to claim it. Adds the Claim prize button (optional)",
        required_role="Only members with this role can enter (optional)",
        ping="Ping the Giveaway ping role (default: yes)",
    )
    async def start(self, interaction: discord.Interaction, prize: str, duration: str,
                    winners: app_commands.Range[int, 1, 20] = 1, description: str | None = None,
                    prize_info: str | None = None, required_role: discord.Role | None = None,
                    ping: bool = True):
        seconds = parse_duration(duration)
        if seconds is None or seconds < 10 or seconds > MAX_DURATION:
            await interaction.response.send_message(
                "Duration not understood. Use for example `30m`, `12h`, `1d`, `1d12h` or `1w` (max 60 days).",
                ephemeral=True,
            )
            return
        if len(prize) > 200 or len(description or "") > 1000 or len(prize_info or "") > 1000:
            await interaction.response.send_message(
                "Too long: prize up to 200 characters, description and prize info up to 1000.", ephemeral=True
            )
            return

        gid = self.data["next_id"]
        g = {
            "id": gid, "channel_id": interaction.channel_id, "message_id": 0,
            "prize": prize, "description": description or "", "prize_info": prize_info or "",
            "required_role_id": required_role.id if required_role else None,
            "winners": winners, "host_id": interaction.user.id, "ends_at": int(time.time()) + seconds,
            "entrants": [], "ended": False, "cancelled": False,
            "winner_ids": [], "past_winner_ids": [], "claimed_ids": [],
        }

        content, allowed = None, discord.AllowedMentions.none()
        if ping and interaction.guild:
            role = await self.ping_role(interaction.guild, create=False)
            if role:
                content, allowed = role.mention, discord.AllowedMentions(roles=[role])

        await interaction.response.send_message(
            content=content, embed=self.giveaway_embed(g), view=GiveawayView(self, g), allowed_mentions=allowed
        )
        message = await interaction.original_response()
        g["message_id"] = message.id
        self.data["giveaways"][str(gid)] = g
        self.data["next_id"] = gid + 1
        self._save()

    @app_commands.command(name="end", description="End a giveaway now and draw the winners")
    @app_commands.describe(giveaway="The giveaway to end")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def end(self, interaction: discord.Interaction, giveaway: int):
        g = self.get(giveaway)
        if g is None or g["ended"]:
            await interaction.response.send_message("That giveaway is not running.", ephemeral=True)
            return
        await interaction.response.send_message(f"Ending giveaway #{giveaway}…", ephemeral=True)
        await self.finish(g)

    @app_commands.command(name="reroll", description="Draw new winners for an ended giveaway")
    @app_commands.describe(giveaway="The ended giveaway", winners="How many new winners (default 1)")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def reroll(self, interaction: discord.Interaction, giveaway: int,
                     winners: app_commands.Range[int, 1, 20] = 1):
        g = self.get(giveaway)
        if g is None or not g["ended"] or g.get("cancelled"):
            await interaction.response.send_message("Only an ended giveaway can be rerolled.", ephemeral=True)
            return
        past = set(g.get("past_winner_ids", [])) | set(g["winner_ids"])
        new = self.draw(g, winners, past)
        if not new:
            await interaction.response.send_message("No entrants left who have not won yet.", ephemeral=True)
            return
        g["past_winner_ids"] = sorted(past)
        g["winner_ids"] = new
        self._save()
        await interaction.response.send_message(f"Rerolled giveaway #{giveaway}.", ephemeral=True)
        message = await self.refresh(g)
        await self.announce(g, new, message, reroll=True)

    @app_commands.command(name="cancel", description="Cancel a running giveaway without winners")
    @app_commands.describe(giveaway="The giveaway to cancel")
    @app_commands.autocomplete(giveaway=giveaway_autocomplete)
    async def cancel(self, interaction: discord.Interaction, giveaway: int):
        g = self.get(giveaway)
        if g is None or g["ended"]:
            await interaction.response.send_message("That giveaway is not running.", ephemeral=True)
            return
        await interaction.response.send_message(f"Cancelled giveaway #{giveaway}.", ephemeral=True)
        await self.finish(g, cancelled=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Giveaway(bot), guild=discord.Object(id=int(GUILD_ID)) if GUILD_ID else None)
