"""Push-up challenge bot: a fixed-length challenge (default 30 days) with a live scoreboard,
buttons for logging, and personal daily / weekly / total goals."""
import asyncio
import os
import sqlite3
import threading
import time
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID = os.environ.get("GUILD_ID")
CHALLENGE_TIMEZONE = ZoneInfo(os.environ.get("CHALLENGE_TIMEZONE", "UTC"))
DB_PATH = os.path.join(os.path.dirname(__file__), "pushups.db")
COLOR = 0xE8590C
MEDALS = ["🥇", "🥈", "🥉"]


def today() -> date:
    return datetime.now(CHALLENGE_TIMEZONE).date()

# ---------- storage ----------

db = sqlite3.connect(DB_PATH)
db.executescript("""
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS boards (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT 'Push-up Challenge'
);
CREATE TABLE IF NOT EXISTS goals (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    daily INTEGER,
    total INTEGER,
    PRIMARY KEY (guild_id, user_id)
);
""")


def _add_column(table: str, column: str, decl: str):
    if column not in [c[1] for c in db.execute(f"PRAGMA table_info({table})")]:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# columns added over time; databases from older versions get upgraded in place
_add_column("boards", "start_day", "TEXT")
_add_column("boards", "length", "INTEGER")
_add_column("boards", "announced", "INTEGER NOT NULL DEFAULT 0")
_add_column("boards", "message_ids", "TEXT NOT NULL DEFAULT ''")
_add_column("goals", "weekly", "INTEGER")
db.execute("UPDATE boards SET start_day=COALESCE(start_day, ?), length=COALESCE(length, 30)", (today().isoformat(),))
db.commit()


class Board:
    """The challenge in one server: where its scoreboard lives and which days it covers."""

    def __init__(self, row):
        (self.guild_id, self.channel_id, self.message_id, self.title,
         start, self.length, self.announced, message_ids) = row
        self.extra_message_ids = [int(value) for value in message_ids.split(",") if value]
        self.start = date.fromisoformat(start)
        self.end = self.start + timedelta(days=self.length - 1)

    @property
    def message_ids(self) -> list[int]:
        return ([self.message_id] if self.message_id else []) + self.extra_message_ids

    def day_number(self) -> int:
        return (today() - self.start).days + 1

    @property
    def status(self) -> str:
        n = self.day_number()
        return "upcoming" if n < 1 else "ended" if n > self.length else "active"

    @property
    def weeks(self) -> int:
        return (self.length + 6) // 7

    def week(self) -> tuple[int, date, date]:
        """(week number, first day, last day) of the current challenge week. Weeks count from the start date."""
        d = min(max(today(), self.start), self.end)
        w = (d - self.start).days // 7
        first = self.start + timedelta(days=7 * w)
        return w + 1, first, min(first + timedelta(days=6), self.end)


def get_board(guild_id: int) -> Board | None:
    row = db.execute(
        "SELECT guild_id, channel_id, message_id, title, start_day, length, announced, message_ids "
        "FROM boards WHERE guild_id=?", (guild_id,)
    ).fetchone()
    return Board(row) if row else None


def get_goals(guild_id: int, user_id: int) -> tuple[int | None, int | None, int | None]:
    """(daily, weekly, total) personal goals; None means not set."""
    row = db.execute(
        "SELECT daily, weekly, total FROM goals WHERE guild_id=? AND user_id=?", (guild_id, user_id)
    ).fetchone()
    return tuple(row) if row else (None, None, None)


def set_goals(guild_id: int, user_id: int, daily, weekly, total):
    db.execute(
        "INSERT OR REPLACE INTO goals (guild_id, user_id, daily, weekly, total) VALUES (?,?,?,?,?)",
        (guild_id, user_id, daily, weekly, total),
    )
    db.commit()


def add_log(guild_id: int, user_id: int, amount: int):
    db.execute(
        "INSERT INTO logs (guild_id, user_id, amount, day, created_at) VALUES (?,?,?,?,?)",
        (guild_id, user_id, amount, today().isoformat(), datetime.now(CHALLENGE_TIMEZONE).isoformat(timespec="seconds")),
    )
    db.commit()


def undo_last(b: Board, user_id: int) -> int | None:
    row = db.execute(
        "SELECT id, amount FROM logs WHERE guild_id=? AND user_id=? AND day BETWEEN ? AND ? ORDER BY id DESC LIMIT 1",
        (b.guild_id, user_id, b.start.isoformat(), b.end.isoformat()),
    ).fetchone()
    if not row:
        return None
    db.execute("DELETE FROM logs WHERE id=?", (row[0],))
    db.commit()
    return row[1]


def user_stats(b: Board, user_id: int) -> dict:
    """One person's numbers for the current challenge (logs outside its dates are ignored)."""
    rows = db.execute(
        "SELECT day, SUM(amount) FROM logs WHERE guild_id=? AND user_id=? AND day BETWEEN ? AND ? GROUP BY day",
        (b.guild_id, user_id, b.start.isoformat(), b.end.isoformat()),
    ).fetchall()
    per_day = {d: n for d, n in rows if n > 0}
    _, wk_first, wk_last = b.week()
    daily, weekly, total_goal = get_goals(b.guild_id, user_id)

    streak, d = 0, today()
    if d.isoformat() not in per_day:  # today isn't over yet, so the streak can still continue from yesterday
        d -= timedelta(days=1)
    while d.isoformat() in per_day:
        streak += 1
        d -= timedelta(days=1)

    return {
        "total": sum(per_day.values()),
        "today": per_day.get(today().isoformat(), 0),
        "week": sum(n for day, n in per_day.items() if wk_first.isoformat() <= day <= wk_last.isoformat()),
        "best": max(per_day.values(), default=0),
        "streak": streak,
        "active_days": len(per_day),
        "daily_hits": sum(1 for n in per_day.values() if daily and n >= daily),
        "goals": (daily, weekly, total_goal),
    }


def participants(b: Board) -> list[int]:
    """Everyone who logged during the challenge or has set a goal."""
    rows = db.execute(
        "SELECT user_id FROM logs WHERE guild_id=? AND day BETWEEN ? AND ? "
        "UNION SELECT user_id FROM goals WHERE guild_id=?",
        (b.guild_id, b.start.isoformat(), b.end.isoformat(), b.guild_id),
    ).fetchall()
    return [r[0] for r in rows]


def standings(b: Board) -> list[tuple[int, dict]]:
    stats = [(uid, user_stats(b, uid)) for uid in participants(b)]
    return sorted(stats, key=lambda s: s[1]["total"], reverse=True)


# ---------- scoreboard ----------

def progress_bar(value: int, goal: int, width: int = 12) -> str:
    filled = min(width, round(width * value / goal)) if goal else 0
    return "█" * filled + "░" * (width - filled)


def pct(value: int, goal: int) -> int:
    return min(100, value * 100 // goal) if goal else 0


def fmt_date(d: date) -> str:
    return f"{d:%b} {d.day}"


async def participant_name(guild_id: int, user_id: int) -> str:
    guild = bot.get_guild(guild_id)
    member = guild.get_member(user_id) if guild else None
    if member:
        return member.display_name
    if guild:
        try:
            return (await guild.fetch_member(user_id)).display_name
        except discord.HTTPException:
            pass
    user = bot.get_user(user_id)
    if user:
        return getattr(user, "global_name", None) or user.name
    return f"User {user_id}"


def person_lines(rank: str, name: str, s: dict, status: str, days_elapsed: int) -> str:
    daily, weekly, total_goal = s["goals"]
    head = f"{rank} {name} — **{s['total']:,}**"
    if total_goal:
        head += f" / {total_goal:,}" + (" ✅" if s["total"] >= total_goal else "")
    lines = [head]
    if total_goal:
        lines.append(f"`{progress_bar(s['total'], total_goal)}` {pct(s['total'], total_goal)}%")

    parts = []
    if status == "active":
        parts.append(f"Today {s['today']}" + (f"/{daily}" + (" 🔥" if s["today"] >= daily else "") if daily else ""))
        parts.append(f"Week {s['week']}" + (f"/{weekly}" + (" 🔥" if s["week"] >= weekly else "") if weekly else ""))
    if daily:
        parts.append(f"daily goal hit {s['daily_hits']}/{days_elapsed} days")
    if not any(s["goals"]):
        parts.append("no goals set")
    lines.append(" · ".join(parts))
    return "\n".join(lines)


async def build_embeds(guild_id: int) -> list[discord.Embed]:
    b = get_board(guild_id)
    embed = discord.Embed(title=f"💪 {b.title}", color=COLOR)
    rows = standings(b)
    group_total = sum(s["total"] for _, s in rows)
    group_today = sum(s["today"] for _, s in rows)

    if b.status == "upcoming":
        days_to_go = (b.start - today()).days
        header = f"⏳ Starts **{fmt_date(b.start)}** (in {days_to_go} day{'s' if days_to_go != 1 else ''}) · runs {b.length} days"
        days_elapsed = 0
    elif b.status == "ended":
        header = f"🏁 **Challenge finished** · {fmt_date(b.start)} – {fmt_date(b.end)}"
        days_elapsed = b.length
    else:
        n = b.day_number()
        left = b.length - n
        week_no, *_ = b.week()
        header = (
            f"📅 **Day {n} of {b.length}** · Week {week_no} of {b.weeks} · "
            f"{left} day{'s' if left != 1 else ''} left (ends {fmt_date(b.end)})\n"
            f"`{progress_bar(n, b.length, 16)}`"
        )
        days_elapsed = n

    desc = [header, "", f"**Group total:** {group_total:,}" + (f"   ·   **Today:** {group_today:,}" if b.status == "active" else "")]
    footer = {
        "active": "Tap a button to log push-ups · 🎯 Goals sets your own daily, weekly and total targets",
        "upcoming": "Set your goals with 🎯 now · logging opens on day 1",
        "ended": "Thanks for taking part! 💪",
    }[b.status]

    def new_embed() -> discord.Embed:
        page = discord.Embed(title=f"💪 {b.title}", description="\n".join(desc), color=COLOR)
        page.set_footer(text=footer)
        page.timestamp = datetime.now(CHALLENGE_TIMEZONE)
        embeds.append(page)
        return page

    embeds = []
    page = new_embed()
    if not rows:
        page.add_field(name="Scoreboard", value="Nobody's on the board yet. Set your goals with 🎯 and start logging!", inline=False)
        return embeds

    fields = []
    for i, (uid, stats) in enumerate(rows):
        if i == 3:
            fields.append(("Rest of the board", "\u200b"))
        name = await participant_name(guild_id, uid)
        lines = person_lines(MEDALS[i] if i < 3 else f"`{i + 1:>2}.`", name, stats, b.status, days_elapsed).splitlines()
        fields.append((lines[0], "\n".join(lines[1:]) or "\u200b"))

    for name, value in fields:
        if len(page.fields) >= 25 or len(page) + len(name) + len(value) > 5800:
            page = new_embed()
        page.add_field(name=name, value=value, inline=False)
    return embeds


async def refresh_board(guild_id: int):
    b = get_board(guild_id)
    channel = bot.get_channel(b.channel_id) if b else None
    if channel is None and b:
        try:
            channel = await bot.fetch_channel(b.channel_id)
        except discord.HTTPException as exc:
            print(f"[refresh_board] Could not fetch channel {b.channel_id}: {exc}")
            return
    if channel is None:
        return
    posted = []
    try:
        for index, embed in enumerate(await build_embeds(guild_id)):
            view = BoardView(logging_open=b.status == "active") if index == 0 else None
            posted.append(await channel.send(embed=embed, view=view))
    except discord.HTTPException as exc:
        for msg in posted:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
        print(f"[refresh_board] Could not replace scoreboard message {b.message_id}: {exc}")
        return

    try:
        new_ids = [msg.id for msg in posted]
        db.execute(
            "UPDATE boards SET message_id=?, message_ids=? WHERE guild_id=?",
            (new_ids[0], ",".join(str(message_id) for message_id in new_ids[1:]), guild_id),
        )
        db.commit()
    except sqlite3.Error as exc:
        for msg in posted:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
        print(f"[refresh_board] Could not save replacement scoreboard IDs: {exc}")
        return

    for previous_id in b.message_ids:
        try:
            await (await channel.fetch_message(previous_id)).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            print(f"[refresh_board] Could not delete old scoreboard message {previous_id}: {exc}")


# ---------- logging ----------

async def log_and_reply(interaction: discord.Interaction, n: int):
    b = get_board(interaction.guild_id)
    if not b:
        return await interaction.response.send_message("No challenge yet. An admin needs to run `/pushups setup`.", ephemeral=True)
    if b.status != "active":
        msg = (f"The challenge starts on **{fmt_date(b.start)}**. Set your goals in the meantime 🎯"
               if b.status == "upcoming" else "The challenge is over, so logging is closed 🏁")
        return await interaction.response.send_message(msg, ephemeral=True)

    uid = interaction.user.id
    before = user_stats(b, uid)
    add_log(b.guild_id, uid, n)
    after = user_stats(b, uid)
    daily, weekly, total_goal = after["goals"]

    def progress(key, goal):
        return f"**{after[key]:,}**" + (f"/{goal:,}" if goal else "")

    await interaction.response.send_message(
        f"Logged **{n}** push-ups 💪 Today {progress('today', daily)} · "
        f"week {progress('week', weekly)} · total {progress('total', total_goal)}",
        ephemeral=True,
    )

    # public shout-outs for goals crossed by this log
    me = interaction.user.mention
    shouts = []
    if daily and before["today"] < daily <= after["today"]:
        shouts.append(f"🔥 {me} hit their daily goal of **{daily}**!")
    if weekly and before["week"] < weekly <= after["week"]:
        shouts.append(f"⚡ {me} hit their weekly goal of **{weekly}**!")
    if total_goal and before["total"] < total_goal <= after["total"]:
        shouts.append(f"🏆 {me} reached their challenge goal of **{total_goal:,}** push-ups!")
    if shouts and interaction.channel:
        await interaction.channel.send("\n".join(shouts))

    await refresh_board(b.guild_id)


class CustomAmount(discord.ui.Modal, title="Log push-ups"):
    amount = discord.ui.TextInput(label="How many push-ups?", placeholder="e.g. 35", max_length=4)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            n = int(self.amount.value)
        except ValueError:
            return await interaction.response.send_message("That's not a number 🤔", ephemeral=True)
        if not 1 <= n <= 1000:
            return await interaction.response.send_message("Pick a number between 1 and 1000.", ephemeral=True)
        await log_and_reply(interaction, n)


# ---------- goals ----------

class GoalModal(discord.ui.Modal, title="Your goals"):
    def __init__(self, daily, weekly, total):
        super().__init__()

        def field(label, value, example):
            return discord.ui.TextInput(label=label, required=False, max_length=6,
                                        default=str(value) if value else None, placeholder=f"e.g. {example}")

        self.daily = field("Daily goal (empty = none)", daily, 50)
        self.weekly = field("Weekly goal (empty = none)", weekly, 300)
        self.total = field("Total goal for the challenge (empty = none)", total, 1500)
        for f in (self.daily, self.weekly, self.total):
            self.add_item(f)

    async def on_submit(self, interaction: discord.Interaction):
        values = []
        for f in (self.daily, self.weekly, self.total):
            text = f.value.strip()
            if not text:
                values.append(None)
                continue
            if not text.isdigit() or int(text) < 1:
                return await interaction.response.send_message("Goals have to be whole numbers of at least 1 🤔", ephemeral=True)
            values.append(int(text))
        await save_goals_and_reply(interaction, *values)


async def save_goals_and_reply(interaction: discord.Interaction, daily, weekly, total):
    set_goals(interaction.guild_id, interaction.user.id, daily, weekly, total)
    parts = [f"{name} **{v:,}**" if v else f"no {name} goal" for name, v in (("daily", daily), ("weekly", weekly), ("total", total))]
    await interaction.response.send_message(f"🎯 Goals saved: {', '.join(parts)}.", ephemeral=True)
    await refresh_board(interaction.guild_id)


# ---------- buttons ----------

class BoardView(discord.ui.View):
    """Persistent view: fixed custom_ids keep the buttons working after a restart."""

    def __init__(self, logging_open: bool = True):
        super().__init__(timeout=None)
        for child in self.children:
            if child.custom_id in ("pu:10", "pu:25", "pu:50", "pu:custom", "pu:undo"):
                child.disabled = not logging_open

    @discord.ui.button(label="+10", style=discord.ButtonStyle.primary, custom_id="pu:10")
    async def add10(self, interaction, _):
        await log_and_reply(interaction, 10)

    @discord.ui.button(label="+25", style=discord.ButtonStyle.primary, custom_id="pu:25")
    async def add25(self, interaction, _):
        await log_and_reply(interaction, 25)

    @discord.ui.button(label="+50", style=discord.ButtonStyle.primary, custom_id="pu:50")
    async def add50(self, interaction, _):
        await log_and_reply(interaction, 50)

    @discord.ui.button(label="Custom…", style=discord.ButtonStyle.success, custom_id="pu:custom")
    async def custom(self, interaction, _):
        if interaction.response.is_done():
            return
        try:
            await interaction.response.send_modal(CustomAmount())
        except (discord.InteractionResponded, discord.NotFound, discord.HTTPException) as exc:
            if not isinstance(exc, discord.InteractionResponded):
                print(f"[Custom] Could not open modal: {exc}")

    @discord.ui.button(label="🎯 Goals", style=discord.ButtonStyle.success, custom_id="pu:goals", row=1)
    async def goals(self, interaction, _):
        if interaction.response.is_done():
            return
        try:
            await interaction.response.send_modal(GoalModal(*get_goals(interaction.guild_id, interaction.user.id)))
        except (discord.InteractionResponded, discord.NotFound, discord.HTTPException) as exc:
            if not isinstance(exc, discord.InteractionResponded):
                print(f"[Goals] Could not open modal: {exc}")

    @discord.ui.button(label="My stats", style=discord.ButtonStyle.secondary, custom_id="pu:stats", row=1)
    async def stats(self, interaction, _):
        if interaction.response.is_done():
            return

        b = get_board(interaction.guild_id)
        try:
            if not b:
                await interaction.response.send_message("No challenge yet. Run `/pushups setup` first.", ephemeral=True)
                return
            await interaction.response.send_message(embed=stats_embed(b, interaction.user), ephemeral=True)
        except discord.InteractionResponded:
            pass
        except (discord.NotFound, discord.HTTPException) as exc:
            print(f"[My stats] Could not respond to interaction: {exc}")

    @discord.ui.button(label="Undo", style=discord.ButtonStyle.secondary, custom_id="pu:undo", row=1)
    async def undo(self, interaction, _):
        b = get_board(interaction.guild_id)
        removed = undo_last(b, interaction.user.id) if b and b.status == "active" else None
        msg = f"Removed your last entry (**{removed}**)." if removed else "Nothing to undo."
        await interaction.response.send_message(msg, ephemeral=True)
        await refresh_board(interaction.guild_id)


def stats_embed(b: Board | None, user: discord.abc.User) -> discord.Embed:
    if not b:
        e = discord.Embed(title=f"{user.display_name}'s stats", color=COLOR)
        e.description = "No challenge is active. Run `/pushups setup` first."
        return e

    s = user_stats(b, user.id)
    daily, weekly, total_goal = s["goals"]

    def vs(value, goal, mark):
        return f"{value:,} / {goal:,}" + (f" {mark}" if value >= goal else "") if goal else f"{value:,}"

    e = discord.Embed(title=f"{user.display_name}'s stats", color=COLOR)
    e.add_field(name="Total", value=vs(s["total"], total_goal, "✅"))
    e.add_field(name="Today", value=vs(s["today"], daily, "🔥"))
    e.add_field(name="This week", value=vs(s["week"], weekly, "🔥"))
    e.add_field(name="Best day", value=str(s["best"]))
    e.add_field(name="Streak", value=f"{s['streak']} day{'s' if s['streak'] != 1 else ''}" + (" 🔥" if s["streak"] else ""))
    elapsed = max(0, min(b.day_number(), b.length))
    e.add_field(name="Daily goal hit", value=f"{s['daily_hits']} / {elapsed} days" if daily else "no daily goal")
    if not any(s["goals"]):
        e.set_footer(text="Tip: set daily, weekly and total goals with the 🎯 Goals button")
    return e


# ---------- end of challenge ----------

def final_results_text(b: Board) -> str:
    rows = standings(b)
    lines = [f"🏁 **{b.title} is over!** {b.length} days, **{sum(s['total'] for _, s in rows):,}** push-ups as a group.", ""]
    for i, (uid, s) in enumerate(rows[:15]):
        rank = MEDALS[i] if i < 3 else f"{i + 1}."
        daily, _, total_goal = s["goals"]
        extra = []
        if total_goal:
            extra.append("goal ✅" if s["total"] >= total_goal else f"{pct(s['total'], total_goal)}% of goal")
        if daily:
            extra.append(f"daily goal hit {s['daily_hits']}/{b.length} days")
        lines.append(f"{rank} <@{uid}> — **{s['total']:,}**" + (f" ({', '.join(extra)})" if extra else ""))
    return "\n".join(lines)


_last_refresh: dict[int, date] = {}


@tasks.loop(minutes=1)
async def daily_tick():
    """Refresh shortly after challenge-timezone midnight and post final results."""
    for (guild_id,) in db.execute("SELECT guild_id FROM boards").fetchall():
        b = get_board(guild_id)
        if _last_refresh.get(guild_id) != today():
            await refresh_board(guild_id)
            _last_refresh[guild_id] = today()
        if b.status == "ended" and not b.announced:
            channel = bot.get_channel(b.channel_id)
            if channel:
                await channel.send(final_results_text(b), allowed_mentions=discord.AllowedMentions(users=False))
                db.execute("UPDATE boards SET announced=1 WHERE guild_id=?", (guild_id,))
                db.commit()


# ---------- watchdog ----------
# On a phone the bot can end up stuck: disconnected for good, or with its event loop frozen.
# The watchdog exits the process in that case so run.sh can start it fresh.

WATCHDOG_LIMIT = 300  # seconds
_disconnected_since: float | None = None
_last_loop_beat = time.monotonic()


async def _loop_heartbeat():
    global _last_loop_beat
    while True:
        _last_loop_beat = time.monotonic()
        await asyncio.sleep(30)


def _watchdog_thread():
    while True:
        time.sleep(30)
        now = time.monotonic()
        if now - _last_loop_beat > WATCHDOG_LIMIT:
            print("Watchdog: bot has been frozen for over 5 minutes, exiting so it can restart", flush=True)
            os._exit(1)
        if _disconnected_since is not None and now - _disconnected_since > WATCHDOG_LIMIT:
            print("Watchdog: disconnected from Discord for over 5 minutes, exiting so it can restart", flush=True)
            os._exit(1)


# ---------- bot & slash commands ----------

class PushupBot(commands.Bot):
    async def setup_hook(self):
        asyncio.create_task(_loop_heartbeat())
        threading.Thread(target=_watchdog_thread, daemon=True).start()
        self.add_view(BoardView())  # re-attach button handlers to existing scoreboards
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


bot = PushupBot(command_prefix="!", intents=discord.Intents.default())
group = app_commands.Group(name="pushups", description="Push-up challenge")


@daily_tick.before_loop
async def _wait_for_login():
    await bot.wait_until_ready()


@bot.event
async def on_disconnect():
    global _disconnected_since
    if _disconnected_since is None:
        _disconnected_since = time.monotonic()


@bot.event
async def on_connect():
    global _disconnected_since
    _disconnected_since = None


@bot.event
async def on_resumed():
    global _disconnected_since
    _disconnected_since = None


@bot.event
async def on_ready():
    if not daily_tick.is_running():
        daily_tick.start()
    print(f"Logged in as {bot.user} in {len(bot.guilds)} server(s)")


@group.command(name="setup", description="Start a challenge and post the scoreboard in this channel")
@app_commands.describe(
    title="Challenge name",
    days="How long the challenge runs (default 30)",
    start="Start date as YYYY-MM-DD (default: today)",
)
@app_commands.default_permissions(manage_guild=True)
async def setup(interaction: discord.Interaction, title: str | None = None,
                days: app_commands.Range[int, 1, 365] | None = None, start: str | None = None):
    old = get_board(interaction.guild_id)
    try:
        start_day = date.fromisoformat(start) if start else (old.start if old else today())
    except ValueError:
        return await interaction.response.send_message("Start date must look like 2027-01-01.", ephemeral=True)
    # running setup again just re-posts the board; anything not given keeps its old value
    title = title or (old.title if old else "Push-up Challenge")
    days = days or (old.length if old else 30)
    announced = old.announced if old and old.start == start_day and old.length == days else 0

    await interaction.response.send_message("Scoreboard posted 👇", ephemeral=True)
    db.execute(
        "INSERT OR REPLACE INTO boards "
        "(guild_id, channel_id, message_id, title, start_day, length, announced, message_ids) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (interaction.guild_id, interaction.channel_id, old.message_id if old else 0,
         title, start_day.isoformat(), days, announced,
         ",".join(str(message_id) for message_id in old.extra_message_ids) if old else ""),
    )
    db.commit()
    await refresh_board(interaction.guild_id)
    if old and old.channel_id != interaction.channel_id:
        try:
            previous_channel = bot.get_channel(old.channel_id) or await bot.fetch_channel(old.channel_id)
        except discord.HTTPException:
            previous_channel = None
        if previous_channel:
            for previous_id in old.message_ids:
                try:
                    await (await previous_channel.fetch_message(previous_id)).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    pass


@group.command(name="log", description="Log push-ups")
@app_commands.describe(amount="How many you did")
async def log(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 1000]):
    await log_and_reply(interaction, amount)


@group.command(name="goal", description="Set or edit your own goals (0 clears one; no options opens a form)")
@app_commands.describe(daily="Push-ups per day", weekly="Push-ups per week", total="Push-ups over the whole challenge")
async def goal(interaction: discord.Interaction,
               daily: app_commands.Range[int, 0] | None = None,
               weekly: app_commands.Range[int, 0] | None = None,
               total: app_commands.Range[int, 0] | None = None):
    current = get_goals(interaction.guild_id, interaction.user.id)
    given = (daily, weekly, total)
    if all(v is None for v in given):
        return await interaction.response.send_modal(GoalModal(*current))
    new = [cur if v is None else (v or None) for cur, v in zip(current, given)]
    await save_goals_and_reply(interaction, *new)


@group.command(name="stats", description="Show stats for you or someone else")
async def stats(interaction: discord.Interaction, member: discord.Member | None = None):
    b = get_board(interaction.guild_id)
    if not b:
        return await interaction.response.send_message("No challenge yet. Run `/pushups setup` first.", ephemeral=True)
    await interaction.response.send_message(embed=stats_embed(b, member or interaction.user))


@group.command(name="reset", description="Delete the challenge and wipe all push-up data for this server")
@app_commands.default_permissions(manage_guild=True)
async def reset(interaction: discord.Interaction, confirm: bool = False):
    if not confirm:
        return await interaction.response.send_message("Run `/pushups reset confirm:True` to really delete the challenge.", ephemeral=True)

    b = get_board(interaction.guild_id)
    if b:
        try:
            channel = bot.get_channel(b.channel_id)
        except AttributeError:
            channel = None
        if channel:
            for message_id in b.message_ids:
                try:
                    await (await channel.fetch_message(message_id)).delete()
                except (discord.HTTPException, discord.NotFound):
                    pass

    db.execute("DELETE FROM logs WHERE guild_id=?", (interaction.guild_id,))
    db.execute("DELETE FROM goals WHERE guild_id=?", (interaction.guild_id,))
    db.execute("DELETE FROM boards WHERE guild_id=?", (interaction.guild_id,))
    db.commit()
    await interaction.response.send_message("Challenge deleted, data wiped, and scoreboard removed. Fresh start 🧹", ephemeral=True)


bot.tree.add_command(group)

if __name__ == "__main__":
    bot.run(TOKEN)
