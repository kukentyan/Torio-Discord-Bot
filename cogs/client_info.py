import os
import time
import discord
from discord import app_commands
from discord.ext import commands
from utils.i18n import get_user_locale, get_text, get_modules
from utils.github_info import (
    DOCS_URL, RELEASES_URL, get_latest_release, get_releases, get_supported_versions,
)

GUILD_ID = os.getenv("GUILD_ID")
TORIOLOGO = os.getenv("TORIOLOGO", "")

# (category value in modules.json, locale key for its label, examples shown in the category menu)
CATEGORY_INFO = [
    ("Visual Modules", "cat_visual", "ESP, NameTag, Minimap, Trajectories, Target HUD, etc."),
    ("Combat Modules", "cat_combat", "Reach, Auto Clicker, Silent Aura, Bow Aimbot, etc."),
    ("Movement Modules", "cat_movement", "Velocity, Clutch, Icy Bridge, Safe Walk, etc."),
    ("Utility & Settings", "cat_utility", "Client Settings, Auto Armor, Chest Stealer, Auto Fish, etc."),
    ("Cosmetics", "cat_cosmetic", "Capes, Hats, Pets, Jump Circle, Player Trail, etc."),
]
CATEGORIES = [c for c, _, _ in CATEGORY_INFO]


# Discord allows at most 25 options per select menu
SELECT_LIMIT = 25


def category_keys(category):
    return [key for key, info in get_modules().items() if info["category"] == category]


def docs_url(info: dict, locale: str) -> str | None:
    """The module's page on torioghost.net/docs ("docs": "<category>/<page id>" in modules.json)."""
    path = info.get("docs")
    if not path:
        return None
    category, page = path.split("/", 1)
    url = f"{DOCS_URL}?category={category}&module={page}"
    return url + "&lang=ja" if locale == "ja" else url


def docs_button(info: dict, locale: str, row: int | None = None) -> discord.ui.Button | None:
    url = docs_url(info, locale)
    if not url:
        return None
    label = get_text("features", locale).get("docs_button", "View in Docs")
    return discord.ui.Button(label=label, url=url, style=discord.ButtonStyle.link, emoji="📖", row=row)


def module_embed(info: dict, locale: str, footer: str) -> discord.Embed:
    embed = discord.Embed(
        title=info["title"],
        description=info.get(f"desc_{locale}", info["desc_en"]),
        color=0x5865F2
    )
    embed.set_footer(text=footer)
    return embed


class CategoryModuleSelect(discord.ui.Select):
    def __init__(self, category="Visual Modules", locale="en", keys=None, row=1):
        self.category = category
        self.user_locale = locale
        modules = get_modules()
        if keys is None:
            keys = category_keys(category)[:SELECT_LIMIT]
        options = []
        for key in keys:
            info = modules[key]
            label = info["title"].replace("*", "")
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    description=category[:100],
                    value=key
                )
            )
        t = get_text("features", locale)
        ph = t.get("mod_select_ph", "Select a module...")
        if len(category_keys(category)) > SELECT_LIMIT:
            ph = f"{ph[:120]} ({options[0].label[:1]}–{options[-1].label[:1]})"
        super().__init__(placeholder=ph, options=options, row=row)

    async def callback(self, interaction: discord.Interaction):
        info = get_modules()[self.values[0]]
        locale = get_user_locale(interaction)
        embed = module_embed(info, locale, info["category"])

        # One Docs button at the bottom, for the module shown now.
        for item in list(self.view.children):
            if isinstance(item, discord.ui.Button) and item.url:
                self.view.remove_item(item)
        button = docs_button(info, locale, row=4)
        if button:
            self.view.add_item(button)

        await interaction.response.edit_message(embed=embed, view=self.view)


class CategorySelect(discord.ui.Select):
    def __init__(self, locale="en"):
        self.user_locale = locale
        t = get_text("features", locale)
        options = [
            discord.SelectOption(label=t.get(key, category), description=examples, value=category)
            for category, key, examples in CATEGORY_INFO
        ]
        super().__init__(placeholder=t.get("cat_select_ph", "Select a category..."), options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        selected_category = self.values[0]
        locale = get_user_locale(interaction)
        t = get_text("features", locale)
        modules = get_modules()

        category_modules = [
            info["title"].replace("*", "")
            for info in modules.values()
            if info["category"] == selected_category
        ]
        modules_text = ", ".join(category_modules)

        embed = discord.Embed(
            title=f"Torio Client — {selected_category} ({len(category_modules)})",
            description=f"{t.get('available_mods', '**Available Modules:**')}\n{modules_text}\n\n{t.get('select_below', '')}",
            color=0x5865F2
        )
        embed.set_footer(text=f"Torio Client • Total {len(modules)} Modules ({len(category_modules)} in this category)")

        self.view.clear_items()
        self.view.add_item(CategorySelect(locale))
        add_module_selects(self.view, selected_category, locale)

        await interaction.response.edit_message(embed=embed, view=self.view)


def add_module_selects(view, category, locale):
    keys = category_keys(category)
    for i in range(0, len(keys), SELECT_LIMIT):
        view.add_item(CategoryModuleSelect(category, locale, keys[i:i + SELECT_LIMIT], row=1 + i // SELECT_LIMIT))


class FeatureView(discord.ui.View):
    def __init__(self, author_id, current_category="Visual Modules", locale="en"):
        super().__init__(timeout=None)
        self.author_id = author_id
        self.cooldowns = {}

        self.add_item(CategorySelect(locale))
        add_module_selects(self, current_category, locale)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        locale = get_user_locale(interaction)
        gen_t = get_text("general", locale)

        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                gen_t.get("menu_author_only", "This menu can only be used by the person who ran the command."),
                ephemeral=True
            )
            return False

        user_id = interaction.user.id
        now = time.time()
        last = self.cooldowns.get(user_id, 0)

        if now - last < 2:
            wait = round(2 - (now - last), 1)
            msg = gen_t.get("menu_cooldown", "Please wait {wait}s before using the menu again.").format(wait=wait)
            await interaction.response.send_message(msg, ephemeral=True)
            return False

        self.cooldowns[user_id] = now
        return True


CHANGELOG_PAGE_CHARS = 3800  # embed description limit is 4096


def format_release_body(body: str) -> str:
    """GitHub markdown -> Discord: headings become bold lines, bullets become •."""
    lines = []
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped.startswith("#"):
            text = stripped.lstrip("#").strip()
            line = f"\n__**{text}**__" if stripped.startswith("## ") else f"\n**{text}**"
        elif stripped.startswith(("* ", "- ")):
            line = "• " + stripped[2:]
        lines.append(line)
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def split_pages(text: str, limit: int = CHANGELOG_PAGE_CHARS) -> list[str]:
    """Splits at section starts (bold heading lines), then at lines, so a page never cuts a line in half."""
    blocks, current = [], []
    for line in text.split("\n"):
        if line.startswith("**") and line.endswith("**") and current:
            blocks.append("\n".join(current))
            current = []
        current.append(line)
    if current:
        blocks.append("\n".join(current))

    pages, page = [], ""
    for block in blocks:
        parts = [block] if len(block) <= limit else block.split("\n")
        for part in parts:
            part = part[:limit]
            if page and len(page) + len(part) + 1 > limit:
                pages.append(page.strip())
                page = ""
            page += part + "\n"
    if page.strip():
        pages.append(page.strip())
    return pages or ["-"]


class ChangelogView(discord.ui.View):
    def __init__(self, author_id: int, release: dict, pages: list[str], locale: str):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.release = release
        self.pages = pages
        self.locale = locale
        self.index = 0
        self.message: discord.Message | None = None
        t = get_text("changelog", locale)
        self.prev_button.label = t.get("prev", "Previous")
        self.next_button.label = t.get("next", "Next")
        self.add_item(discord.ui.Button(
            label=t.get("github_button", "View on GitHub"), url=release["url"], style=discord.ButtonStyle.link
        ))
        self._update_buttons()

    def embed(self) -> discord.Embed:
        t = get_text("changelog", self.locale)
        rel = self.release
        embed = discord.Embed(
            title=f"{t.get('title', 'Torio Client — Changelog')} {rel['tag']}",
            url=rel["url"],
            description=self.pages[self.index],
            color=0x5865F2
        )
        footer = f"{self.index + 1}/{len(self.pages)}"
        if rel.get("published"):
            footer += f" • {rel['published'][:10]}"
        if rel.get("prerelease"):
            footer += " • Pre-release"
        embed.set_footer(text=footer)
        return embed

    def _update_buttons(self):
        self.prev_button.disabled = self.index == 0
        self.next_button.disabled = self.index >= len(self.pages) - 1
        if len(self.pages) == 1:
            self.remove_item(self.prev_button)
            self.remove_item(self.next_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            gen_t = get_text("general", get_user_locale(interaction))
            await interaction.response.send_message(
                gen_t.get("menu_author_only", "This menu can only be used by the person who ran the command."),
                ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = max(0, self.index - 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._update_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self):
        for item in self.children:
            if not (isinstance(item, discord.ui.Button) and item.url):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


async def release_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    releases = await get_releases()
    return [
        app_commands.Choice(name=r["tag"], value=r["tag"])
        for r in releases if current.lower() in r["tag"].lower()
    ][:25]


async def feature_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    choices = []
    modules = get_modules()

    # Category is a required argument, retrieve it from the interaction namespace
    selected_category = None
    if interaction.namespace:
        selected_category = getattr(interaction.namespace, "category", None)

    for key, info in modules.items():
        if selected_category and info.get("category") != selected_category:
            continue

        title = info["title"].replace("*", "")
        if not current or current.lower() in key or current.lower() in title.lower():
            choices.append(app_commands.Choice(name=title, value=key))

    return choices[:25]


class ClientInfoCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.hybrid_command(name="features", description="Display all features of Torio Client")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    async def features(self, ctx: commands.Context):
        if ctx.interaction and not ctx.interaction.response.is_done():
            await ctx.defer()

        locale = get_user_locale(ctx)
        t = get_text("features", locale)
        modules = get_modules()

        total_count = len(modules)
        desc_text = t.get("description", "")
        if desc_text:
            desc_text = f"**Total: {total_count} Modules**\n\n{desc_text}"
        else:
            desc_text = f"**Total: {total_count} Modules**"

        embed = discord.Embed(
            title=t.get("title", "Torio Client — Features"),
            description=desc_text,
            color=0x5865F2
        )

        for category, key, _ in CATEGORY_INFO:
            titles = [m["title"].replace("*", "") for m in modules.values() if m["category"] == category]
            embed.add_field(
                name=f"{t.get(key, category)} ({len(titles)})",
                value=", ".join(titles)[:1024],
                inline=False
            )
        embed.set_footer(text=f"Torio Client • {total_count} Modules Available")

        await ctx.send(embed=embed, view=FeatureView(ctx.author.id, locale=locale))

    @commands.hybrid_command(name="feature", description="Search details for a specific module of Torio Client")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.describe(
        category="The module category to choose from",
        module="The module to view details for"
    )
    @app_commands.choices(category=[app_commands.Choice(name=c, value=c) for c in CATEGORIES])
    @app_commands.autocomplete(module=feature_autocomplete)
    async def feature(self, ctx: commands.Context, category: str, module: str):
        locale = get_user_locale(ctx)
        modules = get_modules()
        module_key = module.lower().replace(" ", "")
        info = modules.get(module_key)

        if not info:
            for key, val in modules.items():
                if category and val.get("category") != category:
                    continue
                if module_key in key or module_key in val["title"].lower():
                    info = val
                    break

        if not info:
            gen_t = get_text("general", locale)
            not_found_msg = gen_t.get(
                "not_found",
                "Module `{module}` not found. Use `/features` to see all modules."
            ).format(module=module)
            await ctx.send(not_found_msg, ephemeral=True)
            return

        embed = module_embed(info, locale, f"{info['category']} • Total {len(modules)} Modules")
        button = docs_button(info, locale)
        if button:
            view = discord.ui.View()
            view.add_item(button)
            await ctx.send(embed=embed, view=view)
        else:
            await ctx.send(embed=embed)

    @commands.hybrid_command(name="download", description="Get the download link for the Torio Client")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    async def download(self, ctx: commands.Context):
        if ctx.interaction and not ctx.interaction.response.is_done():
            await ctx.defer()

        locale = get_user_locale(ctx)
        t = get_text("download", locale)
        rel = await get_latest_release()

        title = f"{t.get('title', 'Download Torio Client')} {TORIOLOGO}".strip()
        embed = discord.Embed(
            title=title,
            description=t.get("description", ""),
            color=0x5865F2
        )
        embed.add_field(
            name=t.get("latest", "Latest Version"),
            value=f"**[{rel['tag']}]({rel['url']})**",
            inline=False
        )
        embed.add_field(
            name="GitHub Releases",
            value=f"**[{t.get('all_releases', 'All Releases')}]({RELEASES_URL})**",
            inline=False
        )

        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            label=f"{t.get('button', 'Download')} {rel['tag']}",
            url=rel["exe"] or rel["url"],
            style=discord.ButtonStyle.link
        ))
        await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="version", description="Look at what version of Minecraft Torio Client Supports")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    async def version(self, ctx: commands.Context):
        if ctx.interaction and not ctx.interaction.response.is_done():
            await ctx.defer()

        locale = get_user_locale(ctx)
        t = get_text("version", locale)
        rel = await get_latest_release()
        supported = await get_supported_versions()

        embed = discord.Embed(
            title=t.get("title", "Torio Client — Version Information"),
            description=t.get("description", ""),
            color=0x5865F2
        )
        embed.add_field(
            name=t.get("field", "Supported Bedrock Versions"),
            value=f"**{supported}**",
            inline=False
        )
        embed.add_field(
            name=t.get("client_field", "Latest Client Version"),
            value=f"**[{rel['tag']}]({rel['url']})**",
            inline=False
        )
        embed.set_footer(text="Source: github.com/Uncle-Awrt/Torio-Client")

        await ctx.send(embed=embed)

    @commands.hybrid_command(name="changelog", description="Show what changed in the latest Torio Client release")
    @app_commands.guilds(discord.Object(id=GUILD_ID))
    @app_commands.describe(version="Release to show (default: the latest)")
    @app_commands.autocomplete(version=release_autocomplete)
    async def changelog(self, ctx: commands.Context, version: str | None = None):
        if ctx.interaction and not ctx.interaction.response.is_done():
            await ctx.defer()

        locale = get_user_locale(ctx)
        t = get_text("changelog", locale)
        releases = await get_releases()

        if not releases:
            await ctx.send(t.get("unavailable", "Could not reach GitHub. Please try again later."), ephemeral=True)
            return

        release = releases[0]
        if version:
            wanted = version.strip().lower().lstrip("v")
            release = next((r for r in releases if r["tag"].lower().lstrip("v") == wanted), None)
            if release is None:
                await ctx.send(
                    t.get("not_found", "Release `{version}` not found.").format(version=version),
                    ephemeral=True
                )
                return

        pages = split_pages(format_release_body(release["body"] or "-"))
        view = ChangelogView(ctx.author.id, release, pages, locale)
        view.message = await ctx.send(embed=view.embed(), view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(ClientInfoCog(bot))
