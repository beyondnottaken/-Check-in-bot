# MIT License — Copyright (c) 2026 CrazyBeyond
# Standalone Customizable Discord Roster Bot (With API Role Resolution & Diagnostics)

import asyncio
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

TOKEN = (os.environ.get("DISCORD_TOKEN") or "").strip()
DB_PATH = os.environ.get("DB_PATH", "roster_data.db")

_DUR_RE = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)", re.I)


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

def parse_duration(text: str, default: int = 43200) -> int:
    """Parse duration like '12h', '2d', '30m', or 'permanent' (returns 0)."""
    s = (text or "").strip().lower()
    if s in ("0", "perm", "permanent", "inf", "infinite", "none", "forever"):
        return 0
    if s.isdigit():
        return max(60, int(s))
    total = sum(
        int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u[0].lower()]
        for n, u in _DUR_RE.findall(s)
    )
    return total if total > 0 else default


def format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "Permanent"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m {secs}s" if mins else f"{secs}s"


def parse_hex(color_str: Optional[str], default: int = 0xF59E0B) -> int:
    try:
        return int((color_str or "").strip().lstrip("#"), 16)
    except ValueError:
        return default


def safe_emoji(raw: Optional[str]) -> Optional[discord.PartialEmoji]:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return discord.PartialEmoji.from_str(s)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# INTERACTIVE PANEL VIEW (HANDLED PERSISTENTLY VIA on_interaction)
# ---------------------------------------------------------------------------

class RosterPanelView(discord.ui.View):
    def __init__(self, lists: List[Dict[str, Any]]):
        super().__init__(timeout=None)
        for lst in lists[:20]:
            if not lst.get("self_assign", 1):
                continue
            self.add_item(
                discord.ui.Button(
                    label=str(lst["name"])[:80],
                    emoji=safe_emoji(lst.get("emoji")),
                    style=discord.ButtonStyle.primary,
                    custom_id=f"r_tog:{lst['list_id']}",
                )
            )
        self.add_item(
            discord.ui.Button(
                label="My Status",
                emoji="👤",
                style=discord.ButtonStyle.secondary,
                custom_id="r_me",
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Refresh",
                emoji="🔄",
                style=discord.ButtonStyle.success,
                custom_id="r_ref",
            )
        )


# ---------------------------------------------------------------------------
# CORE ROSTER BOT
# ---------------------------------------------------------------------------

class RosterBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            max_messages=None,
            chunk_guilds_at_startup=False,
        )
        db_dir = os.path.dirname(os.path.abspath(DB_PATH))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self._init_db()

    def _init_db(self):
        c = self.db.cursor()
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=10000"):
            c.execute(f"PRAGMA {p};")
        c.execute("""CREATE TABLE IF NOT EXISTS roster_lists (
            list_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            role_id INTEGER NOT NULL,
            max_slots INTEGER DEFAULT 4,
            duration_seconds INTEGER DEFAULT 43200,
            emoji TEXT DEFAULT '📋',
            required_role_id INTEGER DEFAULT 0,
            self_assign INTEGER DEFAULT 1,
            sort_order INTEGER DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS roster_entries (
            guild_id INTEGER NOT NULL,
            list_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            assigned_at INTEGER NOT NULL,
            expires_at INTEGER DEFAULT 0,
            note TEXT DEFAULT '',
            PRIMARY KEY (guild_id, list_id, user_id)
        ) WITHOUT ROWID""")
        c.execute("""CREATE TABLE IF NOT EXISTS roster_cfg (
            guild_id INTEGER PRIMARY KEY,
            panel_title TEXT DEFAULT '📋 Live Server Roster',
            panel_desc TEXT DEFAULT 'Click a button below to claim or remove your spot on the roster.',
            panel_color TEXT DEFAULT '#f59e0b',
            panel_image TEXT DEFAULT '',
            panel_thumbnail TEXT DEFAULT '',
            log_channel_id INTEGER DEFAULT 0
        ) WITHOUT ROWID""")
        c.execute("""CREATE TABLE IF NOT EXISTS roster_panels (
            message_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL
        ) WITHOUT ROWID""")
        self.db.commit()

    async def resolve_role(self, guild: discord.Guild, role_id: Any) -> Optional[discord.Role]:
        """Checks cache first, then fetches live roles from Discord API on a cache miss."""
        try:
            rid = int(role_id)
        except (TypeError, ValueError):
            return None
        if rid <= 0:
            return None
        role = guild.get_role(rid)
        if role is not None:
            return role
        try:
            fetched = await guild.fetch_roles()
            for r in fetched:
                if r.id == rid:
                    return r
        except discord.HTTPException:
            pass
        return None

    def get_cfg(self, guild_id: int) -> Dict[str, Any]:
        row = self.db.execute(
            "SELECT panel_title, panel_desc, panel_color, panel_image, panel_thumbnail, log_channel_id "
            "FROM roster_cfg WHERE guild_id=?",
            (guild_id,),
        ).fetchone()
        if not row:
            return {
                "panel_title": "📋 Live Server Roster",
                "panel_desc": "Click a button below to claim or remove your spot on the roster.",
                "panel_color": "#f59e0b",
                "panel_image": "",
                "panel_thumbnail": "",
                "log_channel_id": 0,
            }
        return {
            "panel_title": row[0],
            "panel_desc": row[1],
            "panel_color": row[2],
            "panel_image": row[3] or "",
            "panel_thumbnail": row[4] or "",
            "log_channel_id": row[5] or 0,
        }

    def get_lists(self, guild: discord.Guild) -> List[Dict[str, Any]]:
        rows = self.db.execute(
            "SELECT list_id, name, role_id, max_slots, duration_seconds, emoji, required_role_id, self_assign, sort_order "
            "FROM roster_lists WHERE guild_id=? ORDER BY sort_order ASC, list_id ASC",
            (guild.id,),
        ).fetchall()
        out = []
        for lid, name, rid, mslots, dur, em, req_rid, sa, sorder in rows:
            rid_int = int(rid) if str(rid).isdigit() else 0
            role = guild.get_role(rid_int) if rid_int else None
            out.append({
                "list_id": lid,
                "name": name,
                "role_id": rid_int,
                "role_name": role.name if role else f"ID {rid_int}",
                "max_slots": mslots,
                "duration_seconds": dur,
                "duration_fmt": format_duration(dur),
                "emoji": em or "📋",
                "required_role_id": int(req_rid or 0),
                "self_assign": int(sa),
                "sort_order": int(sorder),
            })
        return out

    def build_embed(self, guild: discord.Guild) -> discord.Embed:
        now = int(time.time())
        cfg = self.get_cfg(guild.id)
        lists = self.get_lists(guild)
        rows = self.db.execute(
            "SELECT list_id, user_id, expires_at, note FROM roster_entries "
            "WHERE guild_id=? AND (expires_at=0 OR expires_at>?) ORDER BY assigned_at ASC",
            (guild.id, now),
        ).fetchall()
        by_list: Dict[int, List[Tuple[int, int, str]]] = {}
        for lid, uid, exp, note in rows:
            by_list.setdefault(lid, []).append((uid, exp, note or ""))

        embed = discord.Embed(
            title=cfg["panel_title"][:256],
            description=cfg["panel_desc"][:4000],
            color=discord.Color(parse_hex(cfg["panel_color"])),
            timestamp=discord.utils.utcnow(),
        )
        if cfg["panel_image"]:
            embed.set_image(url=cfg["panel_image"])
        if cfg["panel_thumbnail"]:
            embed.set_thumbnail(url=cfg["panel_thumbnail"])

        if not lists:
            embed.add_field(
                name="No Roster Lists Created Yet",
                value="Use `/roster_list_create` to create your first custom Roster list!",
                inline=False,
            )
            return embed.set_footer(text="Beyond Roster • Custom System")

        for lst in lists[:25]:
            entries = by_list.get(lst["list_id"], [])
            lock_tag = " 🔒 *Staff Only*" if not lst["self_assign"] else ""
            if entries:
                lines = []
                for idx, (uid, exp, note) in enumerate(entries, 1):
                    note_txt = f" — `{note}`" if note else ""
                    timer_txt = "Permanent" if exp == 0 else f"expires <t:{exp}:R>"
                    lines.append(f"`#{idx}` <@{uid}>{note_txt} ({timer_txt})")
                val = "\n".join(lines)
            else:
                val = "*Empty — Click below to claim!*" if lst["self_assign"] else "*Empty*"

            embed.add_field(
                name=f"{lst['emoji']} {lst['name']} ({len(entries)}/{lst['max_slots']}) • {lst['duration_fmt']}{lock_tag}",
                value=val,
                inline=False,
            )
        return embed.set_footer(text="Beyond Roster • Auto-Updating Live Panel")

    async def send_log(self, guild: discord.Guild, text: str):
        cid = self.get_cfg(guild.id).get("log_channel_id", 0)
        if cid and (ch := guild.get_channel(int(cid))):
            try:
                await ch.send(
                    embed=discord.Embed(
                        description=text,
                        color=discord.Color.gold(),
                        timestamp=discord.utils.utcnow(),
                    )
                )
            except discord.HTTPException:
                pass

    async def refresh_panels(self, guild: discord.Guild):
        rows = self.db.execute("SELECT message_id, channel_id FROM roster_panels WHERE guild_id=?", (guild.id,)).fetchall()
        if not rows:
            return
        embed = self.build_embed(guild)
        view = RosterPanelView(self.get_lists(guild))
        for mid, cid in rows:
            ch = guild.get_channel(cid)
            if not ch:
                continue
            try:
                await ch.get_partial_message(mid).edit(embed=embed, view=view)
            except discord.NotFound:
                self.db.execute("DELETE FROM roster_panels WHERE message_id=?", (mid,))
                self.db.commit()
            except discord.HTTPException:
                pass

    async def add_to_list(
        self,
        guild: discord.Guild,
        list_id: int,
        member: discord.Member,
        duration_override: Optional[int] = None,
        note: str = "",
        actor: str = "Self-Assign",
    ) -> Tuple[bool, str]:
        row = self.db.execute(
            "SELECT name, role_id, max_slots, duration_seconds FROM roster_lists WHERE list_id=? AND guild_id=?",
            (list_id, guild.id),
        ).fetchone()
        if not row:
            return False, "❌ That Roster list no longer exists."
        name, rid, mslots, default_dur = row
        role = await self.resolve_role(guild, rid)
        if not role:
            return False, (
                f"❌ Role ID `{rid}` linked to **{name}** was not found in this server. "
                f"Run `/roster_list_edit` and re-select the role to relink it."
            )

        now = int(time.time())
        existing = self.db.execute(
            "SELECT 1 FROM roster_entries WHERE guild_id=? AND list_id=? AND user_id=? AND (expires_at=0 OR expires_at>?)",
            (guild.id, list_id, member.id, now),
        ).fetchone()
        active_cnt = self.db.execute(
            "SELECT COUNT(*) FROM roster_entries WHERE guild_id=? AND list_id=? AND (expires_at=0 OR expires_at>?)",
            (guild.id, list_id, now),
        ).fetchone()[0]
        if active_cnt >= mslots and not existing:
            return False, f"❌ **{name}** is full (`{active_cnt}/{mslots}` slots)."

        dur = default_dur if duration_override is None else duration_override
        exp = 0 if dur <= 0 else (now + dur)
        try:
            if not any(r.id == role.id for r in member.roles):
                await member.add_roles(role, reason=f"Roster ({name}) — {actor}")
        except discord.Forbidden:
            return False, f"❌ Missing permission: move **{guild.me.display_name}**'s role above {role.mention} in Server Settings → Roles and ensure Manage Roles is enabled."
        except discord.HTTPException as exc:
            return False, f"❌ Discord error while assigning {role.mention}: `{exc}`"

        self.db.execute(
            "INSERT OR REPLACE INTO roster_entries (guild_id, list_id, user_id, assigned_at, expires_at, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild.id, list_id, member.id, now, exp, note.strip()[:32]),
        )
        self.db.commit()
        await self.refresh_panels(guild)
        await self.send_log(guild, f"✅ {member.mention} joined **{name}** ({role.mention}) • `{actor}`")
        exp_txt = "Permanent" if exp == 0 else f"expires <t:{exp}:R>"
        return True, f"✅ Added {member.mention} to **{name}** ({role.mention}) — {exp_txt}."

    async def remove_from_list(
        self,
        guild: discord.Guild,
        list_id: int,
        user_id: int,
        actor: str = "Self-Removed",
    ) -> Tuple[bool, str]:
        row = self.db.execute(
            "SELECT name, role_id FROM roster_lists WHERE list_id=? AND guild_id=?",
            (list_id, guild.id),
        ).fetchone()
        if not row:
            return False, "❌ That Roster list no longer exists."
        name, rid = row
        role = await self.resolve_role(guild, rid)
        member = guild.get_member(user_id)
        if member and role and any(r.id == role.id for r in member.roles):
            try:
                await member.remove_roles(role, reason=f"Roster ({name}) — {actor}")
            except discord.HTTPException:
                pass
        self.db.execute(
            "DELETE FROM roster_entries WHERE guild_id=? AND list_id=? AND user_id=?",
            (guild.id, list_id, user_id),
        )
        self.db.commit()
        await self.refresh_panels(guild)
        await self.send_log(guild, f"➖ <@{user_id}> removed from **{name}** • `{actor}`")
        return True, f"➖ Removed <@{user_id}> from **{name}**."

    async def setup_hook(self):
        self.expiry_loop.start()
        try:
            cmds = await self.tree.sync()
            print(f"[Sync] Synced {len(cmds)} global slash commands.", flush=True)
        except Exception as exc:
            print(f"[Sync] Error: {exc}", flush=True)

    @tasks.loop(seconds=15)
    async def expiry_loop(self):
        now = int(time.time())
        expired = self.db.execute(
            "SELECT guild_id, list_id, user_id FROM roster_entries WHERE expires_at > 0 AND expires_at <= ?",
            (now,),
        ).fetchall()
        if not expired:
            return
        touched = set()
        for gid, lid, uid in expired:
            guild = self.get_guild(gid)
            row = self.db.execute("SELECT name, role_id FROM roster_lists WHERE list_id=?", (lid,)).fetchone()
            if guild and row:
                name, rid = row
                member = guild.get_member(uid)
                role = await self.resolve_role(guild, rid)
                if member and role and any(r.id == role.id for r in member.roles):
                    try:
                        await member.remove_roles(role, reason=f"Roster timer expired ({name})")
                    except discord.HTTPException:
                        pass
                touched.add(guild)
            self.db.execute("DELETE FROM roster_entries WHERE guild_id=? AND list_id=? AND user_id=?", (gid, lid, uid))
        self.db.commit()
        for g in touched:
            await self.refresh_panels(g)
            await self.send_log(g, "⏰ Expired Roster slot(s) automatically cleared.")

    @expiry_loop.before_loop
    async def before_expiry(self):
        await self.wait_until_ready()


bot = RosterBot()


# ---------------------------------------------------------------------------
# EVENTS (PERSISTENT BUTTONS + AUTO-CLEANUP ON MEMBER LEAVE)
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    print(f"[Bot] Logged in as {bot.user} | {len(bot.guilds)} server(s)", flush=True)


@bot.event
async def on_member_remove(member: discord.Member):
    if member.bot:
        return
    rows = bot.db.execute(
        "SELECT 1 FROM roster_entries WHERE guild_id=? AND user_id=?",
        (member.guild.id, member.id),
    ).fetchall()
    if rows:
        bot.db.execute("DELETE FROM roster_entries WHERE guild_id=? AND user_id=?", (member.guild.id, member.id))
        bot.db.commit()
        await bot.refresh_panels(member.guild)
        await bot.send_log(member.guild, f"🚪 {member.mention} left the server — freed `{len(rows)}` Roster slot(s).")


@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type != discord.InteractionType.component or not interaction.data or not interaction.guild:
        return
    cid = str(interaction.data.get("custom_id", ""))
    guild = interaction.guild
    member = interaction.user

    if cid == "r_ref":
        return await interaction.response.edit_message(
            embed=bot.build_embed(guild),
            view=RosterPanelView(bot.get_lists(guild)),
        )

    if cid == "r_me":
        now = int(time.time())
        rows = bot.db.execute(
            "SELECT l.name, e.expires_at, e.note FROM roster_entries e "
            "JOIN roster_lists l ON e.list_id = l.list_id "
            "WHERE e.guild_id=? AND e.user_id=? AND (e.expires_at=0 OR e.expires_at>?)",
            (guild.id, member.id, now),
        ).fetchall()
        if not rows:
            return await interaction.response.send_message("You are not currently on any Roster list.", ephemeral=True)
        lines = [
            f"• **{name}**" + (f" (`{note}`)" if note else "") + (" — Permanent" if exp == 0 else f" — expires <t:{exp}:R>")
            for name, exp, note in rows
        ]
        return await interaction.response.send_message(
            embed=discord.Embed(title="👤 Your Active Roster Slots", description="\n".join(lines), color=discord.Color.gold()),
            ephemeral=True,
        )

    if cid.startswith("r_tog:"):
        raw = cid.split(":", 1)[1]
        if not raw.isdigit():
            return
        await interaction.response.defer(ephemeral=True)
        list_id = int(raw)
        row = bot.db.execute(
            "SELECT name, required_role_id, self_assign FROM roster_lists WHERE list_id=? AND guild_id=?",
            (list_id, guild.id),
        ).fetchone()
        if not row:
            return await interaction.followup.send("❌ That Roster list was deleted.", ephemeral=True)
        name, req_rid, self_assign = row
        if not self_assign:
            return await interaction.followup.send(f"🔒 **{name}** is Staff-Assigned only.", ephemeral=True)

        now = int(time.time())
        already = bot.db.execute(
            "SELECT 1 FROM roster_entries WHERE guild_id=? AND list_id=? AND user_id=? AND (expires_at=0 OR expires_at>?)",
            (guild.id, list_id, member.id, now),
        ).fetchone()

        if already:
            _, msg = await bot.remove_from_list(guild, list_id, member.id, "Self-Removed")
        else:
            if req_rid and not any(r.id == int(req_rid) for r in member.roles):
                return await interaction.followup.send(
                    f"❌ You must have the <@&{req_rid}> role to claim **{name}**.",
                    ephemeral=True,
                )
            _, msg = await bot.add_to_list(guild, list_id, member, None, "", "Self-Claimed")

        if interaction.message:
            try:
                await interaction.message.edit(
                    embed=bot.build_embed(guild),
                    view=RosterPanelView(bot.get_lists(guild)),
                )
            except discord.HTTPException:
                pass
        await interaction.followup.send(msg, ephemeral=True)


@bot.event
async def on_command_error(ctx, err):
    if isinstance(err, commands.CommandNotFound):
        return
    err = err.original if isinstance(err, commands.HybridCommandError) else err
    if isinstance(err, (commands.MissingPermissions, commands.MissingRequiredArgument, commands.BadArgument)):
        await ctx.send(f"❌ {err}", ephemeral=True)


# ---------------------------------------------------------------------------
# AUTOCOMPLETE & COMMANDS
# ---------------------------------------------------------------------------

async def list_autocomplete(interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
    if not interaction.guild:
        return []
    cur = current.lower()
    out = []
    for lst in bot.get_lists(interaction.guild):
        label = f"{lst['name']} (@{lst['role_name']})"
        if cur in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=str(lst["list_id"])))
    return out[:25]


@bot.command(name="sync")
@commands.has_permissions(administrator=True)
async def sync_cmd(ctx: commands.Context):
    bot.tree.clear_commands(guild=ctx.guild)
    await bot.tree.sync(guild=ctx.guild)
    cmds = await bot.tree.sync()
    await ctx.send(f"✅ Synced **{len(cmds)}** clean global slash commands!")


@bot.hybrid_command(name="roster", description="View the live customizable Roster & interactive buttons")
async def roster_cmd(ctx: commands.Context):
    await ctx.send(embed=bot.build_embed(ctx.guild), view=RosterPanelView(bot.get_lists(ctx.guild)))


@bot.hybrid_command(name="roster_debug", description="Admin: Inspect linked Role IDs and bot permissions for all lists")
@commands.has_permissions(administrator=True)
async def roster_debug(ctx: commands.Context):
    await ctx.defer(ephemeral=True)
    lists = bot.get_lists(ctx.guild)
    if not lists:
        return await ctx.send("No Roster lists exist yet. Run `/roster_list_create` first.", ephemeral=True)
    lines = []
    bot_top = ctx.guild.me.top_role
    for lst in lists:
        role = await bot.resolve_role(ctx.guild, lst["role_id"])
        if not role:
            status = f"❌ Missing (Stored ID: `{lst['role_id']}` — relink with `/roster_list_edit`)"
        elif role >= bot_top:
            status = f"⚠️ Found {role.mention}, but it is ABOVE or EQUAL to bot's top role ({bot_top.mention})"
        else:
            status = f"✅ Ready ({role.mention} • ID: `{role.id}`)"
        lines.append(f"**{lst['name']}** (`#{lst['list_id']}`): {status}")
    embed = discord.Embed(title="🔧 Roster Role Diagnostics", description="\n".join(lines), color=discord.Color.blurple())
    await ctx.send(embed=embed, ephemeral=True)


@bot.hybrid_command(name="roster_panel", description="Post an auto-updating Roster Panel embed in a channel")
@commands.has_permissions(administrator=True)
async def roster_panel(ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
    target = channel or ctx.channel
    msg = await target.send(embed=bot.build_embed(ctx.guild), view=RosterPanelView(bot.get_lists(ctx.guild)))
    bot.db.execute("INSERT OR REPLACE INTO roster_panels VALUES (?, ?, ?)", (msg.id, ctx.guild.id, target.id))
    bot.db.commit()
    await ctx.send(f"✅ Live auto-updating Roster Panel posted in {target.mention}!", ephemeral=True)


@bot.hybrid_command(name="roster_config", description="Customize Roster panel title, description, color, images & log channel")
@commands.has_permissions(administrator=True)
async def roster_config(
    ctx: commands.Context,
    title: Optional[str] = None,
    description: Optional[str] = None,
    color: Optional[str] = None,
    image_url: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    log_channel: Optional[discord.TextChannel] = None,
):
    cur = bot.get_cfg(ctx.guild.id)
    bot.db.execute(
        "INSERT OR REPLACE INTO roster_cfg VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            ctx.guild.id,
            title[:100] if title is not None else cur["panel_title"],
            description[:1000] if description is not None else cur["panel_desc"],
            color.strip() if color is not None else cur["panel_color"],
            "" if (image_url and image_url.lower() == "none") else (image_url.strip() if image_url is not None else cur["panel_image"]),
            "" if (thumbnail_url and thumbnail_url.lower() == "none") else (thumbnail_url.strip() if thumbnail_url is not None else cur["panel_thumbnail"]),
            log_channel.id if log_channel is not None else cur["log_channel_id"],
        ),
    )
    bot.db.commit()
    await bot.refresh_panels(ctx.guild)
    await ctx.send("✅ Roster appearance & config saved and applied to all live panels!", ephemeral=True)


@bot.hybrid_command(name="roster_list_create", description="Create a new custom Roster list")
@commands.has_permissions(administrator=True)
async def roster_list_create(
    ctx: commands.Context,
    name: str,
    role: discord.Role,
    max_slots: int = 4,
    duration: str = "12h",
    emoji: str = "📋",
    required_role: Optional[discord.Role] = None,
    self_assign: bool = True,
    sort_order: int = 0,
):
    cnt = bot.db.execute("SELECT COUNT(*) FROM roster_lists WHERE guild_id=?", (ctx.guild.id,)).fetchone()[0]
    if cnt >= 20:
        return await ctx.send("❌ Maximum 20 custom lists per server.", ephemeral=True)
    dur_sec = parse_duration(duration, 43200)
    bot.db.execute(
        "INSERT INTO roster_lists (guild_id, name, role_id, max_slots, duration_seconds, emoji, required_role_id, self_assign, sort_order) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ctx.guild.id,
            name.strip()[:40],
            int(role.id),
            max(1, min(100, max_slots)),
            dur_sec,
            emoji.strip()[:32] or "📋",
            int(required_role.id) if required_role else 0,
            1 if self_assign else 0,
            sort_order,
        ),
    )
    bot.db.commit()
    await bot.refresh_panels(ctx.guild)
    await ctx.send(
        f"✅ Created **{name}** linked to {role.mention} (`ID: {role.id}` • `{max_slots}` slots • `{format_duration(dur_sec)}` • {'Self-Assign' if self_assign else 'Staff Only'})."
    )


@app_commands.command(name="roster_list_edit", description="Edit any setting of an existing custom Roster list")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_list_edit(
    interaction: discord.Interaction,
    list_name: str,
    new_name: Optional[str] = None,
    role: Optional[discord.Role] = None,
    max_slots: Optional[int] = None,
    duration: Optional[str] = None,
    emoji: Optional[str] = None,
    required_role: Optional[discord.Role] = None,
    self_assign: Optional[bool] = None,
    sort_order: Optional[int] = None,
):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list from the dropdown.", ephemeral=True)
    row = bot.db.execute("SELECT * FROM roster_lists WHERE list_id=? AND guild_id=?", (int(list_name), interaction.guild.id)).fetchone()
    if not row:
        return await interaction.response.send_message("❌ List not found.", ephemeral=True)
    _, _, old_name, old_rid, old_max, old_dur, old_em, old_req, old_sa, old_ord = row
    bot.db.execute(
        "UPDATE roster_lists SET name=?, role_id=?, max_slots=?, duration_seconds=?, emoji=?, required_role_id=?, self_assign=?, sort_order=? WHERE list_id=?",
        (
            new_name.strip()[:40] if new_name else old_name,
            int(role.id) if role else int(old_rid),
            max(1, min(100, max_slots)) if max_slots is not None else old_max,
            parse_duration(duration, old_dur) if duration is not None else old_dur,
            emoji.strip()[:32] if emoji else old_em,
            int(required_role.id) if required_role else int(old_req),
            (1 if self_assign else 0) if self_assign is not None else old_sa,
            sort_order if sort_order is not None else old_ord,
            int(list_name),
        ),
    )
    bot.db.commit()
    await bot.refresh_panels(interaction.guild)
    await interaction.response.send_message("✅ Updated Roster list & refreshed live panels!", ephemeral=True)


@app_commands.command(name="roster_list_delete", description="Delete a custom Roster list")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_list_delete(interaction: discord.Interaction, list_name: str):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list.", ephemeral=True)
    lid = int(list_name)
    bot.db.execute("DELETE FROM roster_entries WHERE list_id=? AND guild_id=?", (lid, interaction.guild.id))
    bot.db.execute("DELETE FROM roster_lists WHERE list_id=? AND guild_id=?", (lid, interaction.guild.id))
    bot.db.commit()
    await bot.refresh_panels(interaction.guild)
    await interaction.response.send_message("🗑️ Deleted Roster list.", ephemeral=True)


@app_commands.command(name="roster_add", description="Admin: Add a member to a Roster list with optional timer & tag")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_add(
    interaction: discord.Interaction,
    member: discord.Member,
    list_name: str,
    duration: Optional[str] = None,
    note: str = "",
):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list.", ephemeral=True)
    await interaction.response.defer()
    dur_override = parse_duration(duration) if duration is not None else None
    _, msg = await bot.add_to_list(interaction.guild, int(list_name), member, dur_override, note, f"Added by {interaction.user}")
    await interaction.followup.send(msg)


@app_commands.command(name="roster_remove", description="Admin: Remove a member from a Roster list")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_remove(interaction: discord.Interaction, member: discord.Member, list_name: str):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list.", ephemeral=True)
    await interaction.response.defer()
    _, msg = await bot.remove_from_list(interaction.guild, int(list_name), member.id, f"Removed by {interaction.user}")
    await interaction.followup.send(msg)


@app_commands.command(name="roster_note", description="Admin: Set or clear a tag/note next to a member on a Roster list")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_note(interaction: discord.Interaction, member: discord.Member, list_name: str, note: str = ""):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list.", ephemeral=True)
    lid = int(list_name)
    cur = bot.db.execute(
        "UPDATE roster_entries SET note=? WHERE guild_id=? AND list_id=? AND user_id=?",
        (note.strip()[:32], interaction.guild.id, lid, member.id),
    )
    bot.db.commit()
    if cur.rowcount == 0:
        return await interaction.response.send_message("❌ That member is not on that Roster list.", ephemeral=True)
    await bot.refresh_panels(interaction.guild)
    await interaction.response.send_message(f"✏️ Updated note for {member.mention} to `{note.strip()[:32] or 'None'}`.")


@app_commands.command(name="roster_clear", description="Admin: Clear all members from a specific Roster list")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.autocomplete(list_name=list_autocomplete)
async def roster_clear(interaction: discord.Interaction, list_name: str):
    if not list_name.isdigit():
        return await interaction.response.send_message("❌ Pick a valid list.", ephemeral=True)
    await interaction.response.defer()
    lid = int(list_name)
    rows = bot.db.execute("SELECT user_id FROM roster_entries WHERE guild_id=? AND list_id=?", (interaction.guild.id, lid)).fetchall()
    for (uid,) in rows:
        await bot.remove_from_list(interaction.guild, lid, uid, f"Cleared by {interaction.user}")
    await interaction.followup.send(f"🧹 Cleared **{len(rows)}** member(s) from the list.")


for _cmd in (roster_list_edit, roster_list_delete, roster_add, roster_remove, roster_note, roster_clear):
    bot.tree.add_command(_cmd)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing!")
    bot.run(TOKEN)