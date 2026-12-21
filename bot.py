import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands, tasks
import psycopg
from psycopg.rows import dict_row

BASE_DIR = Path(__file__).resolve().parent

EXCLUDED_ROLES = {"owner", "co-owner", "officer", "admin", "employer"}
MAX_KICK_COUNT = 24
DEFAULT_KICK_COUNT = 1

# Palette for warn-tracker / stats redesign (leaderboard keeps original colors)
COLOR_DANGER = 0xDC2626       # Crimson red for warn-tracker
COLOR_DANGER_DARK = 0x7F1D1D  # Dark blood red for no-candidate / critical accents
COLOR_STATS_PANEL = 0x991B1B  # Matching dark crimson accent for the panel
COLOR_STATS_CARD = 0x10B981   # Emerald for personal stats


def load_token() -> str | None:
    env_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if env_token:
        return env_token
    for filename in ("Token.txt", "token.txt"):
        token_path = BASE_DIR / filename
        if token_path.exists():
            content = token_path.read_text(encoding="utf-8").strip()
            if content:
                return content
    return None


def _env_channel_id(*names: str) -> int:
    for name in names:
        raw = os.getenv(name, "").strip()
        if raw.isdigit():
            val = int(raw)
            if val > 0:
                return val
    return 0


TOKEN = load_token()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

KICKCHECK_CHANNEL_ID = _env_channel_id("KICKCHECK_CHANNEL_ID")
LEADERBOARD_CHANNEL_ID = _env_channel_id("LEADERBOARD_CHANNEL_ID")
MY_STATS_CHANNEL_ID = _env_channel_id("MY_STATS_CHANNEL_ID")

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

_LAST_LEADERBOARD_MESSAGES: dict[int, list[int]] = {}
_KICK_COUNT_CACHE: dict[int, int] = {}


def get_db_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)


def ensure_leaderboard_state_table():
    sql = """
    CREATE TABLE IF NOT EXISTS bot_leaderboard_state (
        channel_id BIGINT PRIMARY KEY,
        message_ids_json TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()


def ensure_kick_config_table():
    sql = """
    CREATE TABLE IF NOT EXISTS bot_kick_config (
        scope_id BIGINT PRIMARY KEY,
        kick_count INTEGER NOT NULL DEFAULT 1 CHECK (kick_count >= 1 AND kick_count <= 24),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()


def load_kick_count(guild_id: int | None = None) -> int:
    scope_id = int(guild_id) if guild_id else 0
    if scope_id in _KICK_COUNT_CACHE:
        return _KICK_COUNT_CACHE[scope_id]

    scopes = [scope_id] if scope_id == 0 else [scope_id, 0]
    try:
        ensure_kick_config_table()
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                for sid in scopes:
                    cur.execute(
                        "SELECT kick_count FROM bot_kick_config WHERE scope_id = %s;",
                        (sid,),
                    )
                    row = cur.fetchone()
                    if row and row.get("kick_count") is not None:
                        val = max(1, min(MAX_KICK_COUNT, int(row["kick_count"])))
                        _KICK_COUNT_CACHE[scope_id] = val
                        return val
    except Exception as exc:
        print(f"Kick config read failed: {exc}")

    return DEFAULT_KICK_COUNT


def save_kick_count(count: int, guild_id: int | None = None) -> int:
    val = max(1, min(MAX_KICK_COUNT, int(count)))
    scope_id = int(guild_id) if guild_id else 0
    _KICK_COUNT_CACHE[scope_id] = val
    try:
        ensure_kick_config_table()
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO bot_kick_config (scope_id, kick_count, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (scope_id) DO UPDATE
                    SET kick_count = EXCLUDED.kick_count,
                        updated_at = NOW();
                    """,
                    (scope_id, val),
                )
            conn.commit()
    except Exception as exc:
        print(f"Kick config save failed: {exc}")
    return val


def load_saved_leaderboard_messages(channel_id: int) -> list[int]:
    ids = list(_LAST_LEADERBOARD_MESSAGES.get(channel_id, []))
    try:
        ensure_leaderboard_state_table()
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT message_ids_json FROM bot_leaderboard_state WHERE channel_id = %s;",
                    (channel_id,),
                )
                row = cur.fetchone()
        if row and row.get("message_ids_json"):
            parsed = json.loads(row["message_ids_json"])
            if isinstance(parsed, list):
                db_ids = [int(x) for x in parsed if str(x).isdigit()]
                merged = list(dict.fromkeys(ids + db_ids))
                _LAST_LEADERBOARD_MESSAGES[channel_id] = merged
                return merged
    except Exception as exc:
        print(f"Leaderboard state read failed: {exc}")
    return ids


def save_leaderboard_messages(channel_id: int, message_ids: list[int]):
    clean_ids = [int(x) for x in message_ids]
    _LAST_LEADERBOARD_MESSAGES[channel_id] = clean_ids
    try:
        ensure_leaderboard_state_table()
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO bot_leaderboard_state (channel_id, message_ids_json, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (channel_id) DO UPDATE
                    SET message_ids_json = EXCLUDED.message_ids_json,
                        updated_at = NOW();
                    """,
                    (channel_id, json.dumps(clean_ids)),
                )
            conn.commit()
    except Exception as exc:
        print(f"Leaderboard state save failed: {exc}")


def parse_joined_at(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_pace_per_day(score: int, joined_at: datetime | None) -> float:
    if not joined_at:
        return 0.0
    days = max((datetime.now(timezone.utc) - joined_at).total_seconds() / 86400.0, 1.0)
    return round(score / days, 1)


def is_excluded_staff(role: str | None) -> bool:
    return (role or "").strip().lower() in EXCLUDED_ROLES


def fetch_roster_with_24h_delta(include_staff: bool = True):
    sql = """
    WITH logs_24h AS (
        SELECT
            player_id,
            COALESCE(SUM(delta), 0) AS delta_24h
        FROM score_logs
        WHERE recorded_at >= NOW() - INTERVAL '24 hours'
        GROUP BY player_id
    )
    SELECT
        p.id,
        p.name,
        COALESCE(p.role, 'member') AS role,
        COALESCE(p.score, 0) AS score,
        p.joined_at,
        COALESCE(l.delta_24h, 0) AS delta_24h
    FROM players p
    LEFT JOIN logs_24h l ON l.player_id = p.id
    ORDER BY p.score DESC, p.id ASC;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()

    total_score = sum(r["score"] for r in rows) or 1
    now = datetime.now(timezone.utc)
    enriched = []
    for r in rows:
        role = (r.get("role") or "member").strip()
        if not include_staff and is_excluded_staff(role):
            continue
        joined = parse_joined_at(r.get("joined_at"))
        tenure_days = ((now - joined).total_seconds() / 86400.0) if joined else 0.0
        pace = compute_pace_per_day(r["score"], joined)
        share_pct = round((r["score"] / total_score) * 100.0, 1)
        enriched.append({
            **r,
            "role": role,
            "joined_at": joined,
            "pace": pace,
            "tenure_days": tenure_days,
            "share_pct": share_pct,
        })

    for idx, item in enumerate(enriched, start=1):
        item["rank"] = idx
    return enriched


def pick_kick_candidates(roster, count: int = DEFAULT_KICK_COUNT) -> list[dict]:
    eligible = [
        r for r in roster
        if not is_excluded_staff(r["role"]) and r["tenure_days"] >= 1.0
    ]
    if not eligible:
        return []
    eligible.sort(key=lambda r: (r["pace"], r["score"]))
    limit = max(1, min(MAX_KICK_COUNT, int(count)))
    return eligible[:limit]


def pick_kick_candidate(roster):
    candidates = pick_kick_candidates(roster, count=1)
    return candidates[0] if candidates else None


def _normalize_handle(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def find_guild_member_for_player(guild: discord.Guild | None, player_name: str) -> discord.Member | None:
    if guild is None:
        return None
    target = _normalize_handle(player_name)
    if not target:
        return None

    for member in guild.members:
        candidates = (member.name, member.global_name or "", member.display_name)
        if any(_normalize_handle(c) == target for c in candidates):
            return member

    if len(target) >= 3:
        for member in guild.members:
            if target in _normalize_handle(member.display_name) or target in _normalize_handle(member.name):
                return member

    return None


def find_player_for_member(roster: list[dict], member: discord.abc.User) -> dict | None:
    candidates = [
        getattr(member, "display_name", ""),
        getattr(member, "global_name", "") or "",
        getattr(member, "name", ""),
    ]
    expanded = []
    for c in candidates:
        if not c:
            continue
        expanded.append(c)
        expanded.extend(re.findall(r"\(([^)]+)\)", c))

    norm_targets = {_normalize_handle(x) for x in expanded if len(_normalize_handle(x)) >= 2}
    if not norm_targets:
        return None

    for r in roster:
        p_norm = _normalize_handle(r["name"])
        if p_norm in norm_targets:
            return r

    for r in roster:
        p_norm = _normalize_handle(r["name"])
        if len(p_norm) >= 3 and any(p_norm in t or t in p_norm for t in norm_targets):
            return r

    return None


async def resolve_feature_channel(
    channel_id: int,
    fallback_names: tuple[str, ...],
    guild: discord.Guild | None = None,
) -> discord.TextChannel | None:
    if channel_id > 0:
        ch = bot.get_channel(channel_id)
        if ch is None:
            try:
                ch = await bot.fetch_channel(channel_id)
            except Exception:
                ch = None
        if isinstance(ch, discord.TextChannel):
            return ch

    guilds = [guild] if guild is not None else list(bot.guilds)
    wanted = {n.lower() for n in fallback_names}
    for g in guilds:
        if g is None:
            continue
        for ch in g.text_channels:
            if ch.name.lower() in wanted:
                return ch
    return None


def rank_badge(rank: int) -> str:
    if rank == 1:
        return "🥇"
    if rank == 2:
        return "🥈"
    if rank == 3:
        return "🥉"
    return f"**#{rank}**"


def delta_dot(delta: int) -> str:
    if delta > 0:
        return "🟢"
    if delta < 0:
        return "🔴"
    return "🟡"


def role_tag(role: str) -> str:
    low = (role or "member").strip().lower()
    if low in {"owner", "co-owner"}:
        return " `OWNER`"
    if low in {"officer", "admin", "employer", "honor"}:
        return f" `{low.upper()}`"
    return ""


def build_leaderboard_embeds(roster: list[dict], title: str, color: discord.Color) -> list[discord.Embed]:
    embeds: list[discord.Embed] = []
    chunk_size = 10
    total_pages = max(1, (len(roster) + chunk_size - 1) // chunk_size)

    for page_idx in range(total_pages):
        start = page_idx * chunk_size
        slice_rows = roster[start:start + chunk_size]

        cards = []
        for i, r in enumerate(slice_rows):
            rank = start + i + 1
            badge = rank_badge(rank)
            dot = delta_dot(r["delta_24h"])
            tag = role_tag(r["role"])
            cards.append(
                f"{badge} **{r['name']}**{tag}\n"
                f"╰ `{r['score']:,}` pts  •  {dot} `{r['delta_24h']:+}` today  •  `{r['pace']:.1f}/d`"
            )

        embed = discord.Embed(
            title=f"{title}  ·  Page {page_idx + 1}/{total_pages}",
            description="\n\n".join(cards),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="🟢 gain  🟡 flat  🔴 loss  •  All ranks included")
        embeds.append(embed)
    return embeds


async def delete_previous_leaderboard_messages(channel: discord.TextChannel):
    old_ids = load_saved_leaderboard_messages(channel.id)
    for msg_id in old_ids:
        try:
            msg = channel.get_partial_message(msg_id)
            await msg.delete()
        except discord.NotFound:
            pass
        except discord.Forbidden:
            print(f"Missing permission to delete previous leaderboard message {msg_id} in #{channel.name}.")
        except Exception as exc:
            print(f"Failed to delete previous leaderboard message {msg_id}: {exc}")
    save_leaderboard_messages(channel.id, [])


async def publish_leaderboard_to_channel(channel: discord.TextChannel, embeds: list[discord.Embed]):
    await delete_previous_leaderboard_messages(channel)
    sent_ids: list[int] = []
    for i in range(0, len(embeds), 10):
        msg = await channel.send(embeds=embeds[i:i + 10])
        sent_ids.append(msg.id)
    save_leaderboard_messages(channel.id, sent_ids)


def build_stats_embed(match: dict) -> discord.Embed:
    joined_dt = match["joined_at"]
    joined_str = joined_dt.strftime("%Y-%m-%d %H:%M UTC") if isinstance(joined_dt, datetime) else "N/A"
    embed = discord.Embed(
        title=f"📊 {match['name']}",
        description=f"Rank **#{match['rank']}**  •  Role `{match['role']}`  •  Share **{match['share_pct']}%**",
        color=COLOR_STATS_CARD,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name="PRIVATE PLAYER DOSSIER")
    embed.add_field(
        name="Metrics",
        value=(
            "```text\n"
            f"ID          : #{match['id']}\n"
            f"Score       : {match['score']:,}\n"
            f"24h Delta   : {match['delta_24h']:+}\n"
            f"Pace / Day  : {match['pace']:.1f}/d\n"
            f"Joined At   : {joined_str}\n"
            "```"
        ),
        inline=False,
    )
    embed.set_footer(text="Visible only to you")
    return embed


def build_stats_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🛑 SELF-STATS TERMINAL",
        description=(
            "```text\n"
            "ACCESS : PUBLIC BUTTON -> PRIVATE EPHEMERAL REPLY\n"
            "STATUS : ONLINE\n"
            "```\n"
            "No stats role required. Press **View My Stats** below or run `/my-stats` "
            "to pull your live dossier without cluttering the channel."
        ),
        color=COLOR_STATS_PANEL,
    )
    embed.set_author(name="CRAZY VBL  ·  PLAYER TRACKER")
    embed.set_footer(text="Matches your Discord / Bloxlink display name")
    return embed


def build_kick_warning_embed(
    candidates: list[dict],
    mentions_by_id: dict[int, str],
    kick_count: int,
    triggered_by: str | None = None,
) -> discord.Embed:
    if len(candidates) == 1:
        c = candidates[0]
        mention_text = mentions_by_id.get(c["id"], f"**{c['name']}**")
        embed = discord.Embed(
            title="🩸 EXECUTION / KICK WARNING",
            description=(
                f"🔴 **TARGET:** {mention_text} (`#{c['rank']}` • `{c['role']}`)\n"
                f"Play and contribute to clan growth or face **removal from the roster**.\n\n"
                "```ansi\n"
                "\u001b[1;31m[ DANGER ] LOWEST ELIGIBLE CONTRIBUTION DETECTED\u001b[0m\n"
                f"Player      : {c['name']} (ID #{c['id']})\n"
                f"Score       : {c['score']:,}\n"
                f"24h Delta   : {c['delta_24h']:+}\n"
                f"Pace / Day  : {c['pace']:.1f}/d\n"
                f"Tenure      : {c['tenure_days']:.1f}d\n"
                "```"
            ),
            color=COLOR_DANGER,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="WARREN TRUCKER  ·  WARN-TRACKER")
        embed.add_field(name="Score", value=f"`{c['score']:,}`", inline=True)
        embed.add_field(name="24h Delta", value=f"`{c['delta_24h']:+}`", inline=True)
        embed.add_field(name="Pace / Day", value=f"`{c['pace']:.1f}/d`", inline=True)
    else:
        lines = []
        for idx, c in enumerate(candidates, start=1):
            mention_text = mentions_by_id.get(c["id"], f"**{c['name']}**")
            lines.append(
                f"**{idx}.** {mention_text} (`#{c['id']}` • `{c['role']}`)\n"
                f"╰ `{c['pace']:.1f}/d`  •  `{c['score']:,}` pts  •  `{c['delta_24h']:+}` 24h  •  `{c['tenure_days']:.1f}d`"
            )
        embed = discord.Embed(
            title=f"🩸 EXECUTION / KICK WARNING  ·  TOP {len(candidates)} AT RISK",
            description=(
                f"Kick count is set to **{kick_count}** (`{len(candidates)}` eligible shown).\n"
                "Contribute to clan growth or face **removal from the roster**.\n\n"
                + "\n\n".join(lines)
            ),
            color=COLOR_DANGER,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="WARREN TRUCKER  ·  WARN-TRACKER")

    if triggered_by:
        embed.set_footer(text=f"Manual trigger by {triggered_by}  •  Kick count: {kick_count}  •  Tenure >= 1d")
    else:
        embed.set_footer(text=f"Automated 24h sweep  •  Kick count: {kick_count}  •  Tenure >= 1d")
    return embed


def build_no_candidate_embed(total_checked: int, kick_count: int) -> discord.Embed:
    return discord.Embed(
        title="🛑 WARN-TRACKER CLEAR",
        description=(
            f"```text\n"
            f"CHECKED    : {total_checked} eligible members\n"
            f"KICK COUNT : {kick_count}\n"
            f"RESULT     : NO KICK CANDIDATES (tenure >= 1d, staff excluded)\n"
            f"```"
        ),
        color=COLOR_DANGER_DARK,
        timestamp=datetime.now(timezone.utc),
    )


class MyStatsView(discord.ui.View):
    """Persistent button view for private self-stats lookup."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="View My Stats",
        emoji="📊",
        style=discord.ButtonStyle.danger,
        custom_id="squadtracker:view_my_stats",
    )
    async def view_my_stats_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            roster = fetch_roster_with_24h_delta(include_staff=True)
        except Exception as exc:
            await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
            return

        match = find_player_for_member(roster, interaction.user)
        if not match:
            await interaction.followup.send(
                "Could not match your Discord/Bloxlink name to a squad player. "
                "Try `/my-stats player_name:<your_name>`.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(embed=build_stats_embed(match), ephemeral=True)


async def post_daily_kick_check():
    channel = await resolve_feature_channel(
        KICKCHECK_CHANNEL_ID, ("warn-tracker", "kick-check", "kickcheck")
    )
    if channel is None:
        print("kick-check / warn-tracker channel not found; skipping daily kick warning.")
        return

    guild_id = channel.guild.id if channel.guild else None
    kick_count = load_kick_count(guild_id)
    roster = fetch_roster_with_24h_delta(include_staff=False)
    candidates = pick_kick_candidates(roster, count=kick_count)
    if not candidates:
        await channel.send(embed=build_no_candidate_embed(len(roster), kick_count))
        return

    mentions_by_id: dict[int, str] = {}
    mention_list: list[str] = []
    for c in candidates:
        member = find_guild_member_for_player(channel.guild, c["name"])
        txt = member.mention if member else f"**{c['name']}**"
        mentions_by_id[c["id"]] = txt
        mention_list.append(txt)

    embed = build_kick_warning_embed(candidates, mentions_by_id, kick_count)
    await channel.send(content=" ".join(mention_list), embed=embed)


async def post_daily_leaderboard():
    channel = await resolve_feature_channel(
        LEADERBOARD_CHANNEL_ID, ("leaderboard", "lb")
    )
    if channel is None:
        print("leaderboard channel not found; skipping daily leaderboard post.")
        return

    roster = fetch_roster_with_24h_delta(include_staff=True)
    if not roster:
        return
    embeds = build_leaderboard_embeds(roster, title="Top Score", color=discord.Color.blurple())
    await publish_leaderboard_to_channel(channel, embeds)


@tasks.loop(hours=24)
async def daily_kick_check():
    try:
        await post_daily_kick_check()
    except Exception as exc:
        print(f"Daily kick check failed: {exc}")


@tasks.loop(hours=24)
async def daily_leaderboard():
    try:
        await post_daily_leaderboard()
    except Exception as exc:
        print(f"Daily leaderboard failed: {exc}")


@daily_kick_check.before_loop
async def before_daily_kick_check():
    await bot.wait_until_ready()


@daily_leaderboard.before_loop
async def before_daily_leaderboard():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    bot.add_view(MyStatsView())
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash command(s)")
    except Exception as exc:
        print(f"Slash sync failed: {exc}")

    if not daily_kick_check.is_running():
        daily_kick_check.start()
    if not daily_leaderboard.is_running():
        daily_leaderboard.start()


@bot.tree.command(name="setkickcount", description="Set how many lowest-pace members are warned in kick checks")
@app_commands.describe(count=f"Number of members to warn (1 to {MAX_KICK_COUNT})")
@app_commands.default_permissions(kick_members=True)
async def set_kick_count(interaction: discord.Interaction, count: app_commands.Range[int, 1, MAX_KICK_COUNT]):
    await interaction.response.defer(ephemeral=True)
    guild_id = interaction.guild.id if interaction.guild else None
    saved = save_kick_count(int(count), guild_id=guild_id)
    await interaction.followup.send(
        f"Kick warning count set to **{saved}** for future `/kick` and daily warn-tracker sweeps.",
        ephemeral=True,
    )


@bot.tree.command(name="leaderboard", description="Post the squad leaderboard into the leaderboard channel")
@app_commands.choices(sort_by=[
    app_commands.Choice(name="Top Score", value="score"),
    app_commands.Choice(name="Top Score Today", value="delta"),
    app_commands.Choice(name="Top Score / Day", value="pace"),
])
async def leaderboard(interaction: discord.Interaction, sort_by: str = "score"):
    await interaction.response.defer(ephemeral=True)
    try:
        roster = fetch_roster_with_24h_delta(include_staff=True)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
        return

    if not roster:
        await interaction.followup.send("No players found in `players`.", ephemeral=True)
        return

    if sort_by == "delta":
        roster.sort(key=lambda r: (r["delta_24h"], r["score"]), reverse=True)
        label = "Top Score Today"
        color = discord.Color.teal()
    elif sort_by == "pace":
        roster.sort(key=lambda r: (r["pace"], r["score"]), reverse=True)
        label = "Top Score / Day"
        color = discord.Color.gold()
    else:
        roster.sort(key=lambda r: (r["score"], r["id"]), reverse=True)
        label = "Top Score"
        color = discord.Color.blurple()

    for idx, r in enumerate(roster, start=1):
        r["rank"] = idx

    embeds = build_leaderboard_embeds(roster, title=label, color=color)
    target = await resolve_feature_channel(
        LEADERBOARD_CHANNEL_ID, ("leaderboard", "lb"), interaction.guild
    )
    if target is None:
        await interaction.followup.send("Leaderboard channel not found.", ephemeral=True)
        return

    await publish_leaderboard_to_channel(target, embeds)
    await interaction.followup.send(f"Updated leaderboard in {target.mention}.", ephemeral=True)


@bot.tree.command(name="stats-setup", description="Post the self-stats button panel in the my-stats channel")
@app_commands.default_permissions(manage_guild=True)
async def stats_setup(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    target = await resolve_feature_channel(
        MY_STATS_CHANNEL_ID, ("my-stats", "mystats", "stats"), interaction.guild
    )
    if target is None:
        await interaction.followup.send("`my-stats` channel not found.", ephemeral=True)
        return

    await target.send(embed=build_stats_panel_embed(), view=MyStatsView())
    await interaction.followup.send(f"Posted self-stats setup in {target.mention}.", ephemeral=True)


@bot.tree.command(name="my-stats", description="View your own squad stats privately")
async def my_stats(interaction: discord.Interaction, player_name: str | None = None):
    await interaction.response.defer(ephemeral=True)
    try:
        roster = fetch_roster_with_24h_delta(include_staff=True)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
        return

    if player_name:
        match = next((r for r in roster if r["name"].lower() == player_name.strip().lower()), None)
    else:
        match = find_player_for_member(roster, interaction.user)

    if not match:
        await interaction.followup.send(
            "Could not find your player entry. Try `/my-stats player_name:<your_name>`.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(embed=build_stats_embed(match), ephemeral=True)


@bot.tree.command(name="stats", description="Show stats for a squad player privately")
async def stats(interaction: discord.Interaction, player_name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        roster = fetch_roster_with_24h_delta(include_staff=True)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
        return

    match = next((r for r in roster if r["name"].lower() == player_name.lower()), None)
    if not match:
        await interaction.followup.send(f"Player `{player_name}` not found.", ephemeral=True)
        return

    await interaction.followup.send(embed=build_stats_embed(match), ephemeral=True)


@bot.tree.command(name="kick", description="Warn the least-contributing eligible member(s) in the kick-check channel")
@app_commands.default_permissions(kick_members=True)
async def kick_warning(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    target_channel = await resolve_feature_channel(
        KICKCHECK_CHANNEL_ID, ("warn-tracker", "kick-check", "kickcheck"), interaction.guild
    )
    if target_channel is None:
        await interaction.followup.send("Kick-check channel not found.", ephemeral=True)
        return

    guild_id = interaction.guild.id if interaction.guild else None
    kick_count = load_kick_count(guild_id)

    try:
        roster = fetch_roster_with_24h_delta(include_staff=False)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
        return

    candidates = pick_kick_candidates(roster, count=kick_count)
    if not candidates:
        await interaction.followup.send("No eligible kick candidates found right now.", ephemeral=True)
        return

    mentions_by_id: dict[int, str] = {}
    mention_list: list[str] = []
    unmatched: list[str] = []
    for c in candidates:
        member = find_guild_member_for_player(interaction.guild, c["name"])
        if member:
            txt = member.mention
        else:
            txt = f"**{c['name']}**"
            unmatched.append(c["name"])
        mentions_by_id[c["id"]] = txt
        mention_list.append(txt)

    embed = build_kick_warning_embed(
        candidates,
        mentions_by_id,
        kick_count,
        triggered_by=interaction.user.display_name,
    )

    try:
        await target_channel.send(content=" ".join(mention_list), embed=embed)
        warned_names = ", ".join(f"**{c['name']}**" for c in candidates)
        note = f" (no Discord match to @tag for: {', '.join(unmatched)})" if unmatched else ""
        await interaction.followup.send(
            f"Warned {warned_names} in {target_channel.mention}.{note}",
            ephemeral=True,
        )
    except discord.Forbidden:
        await interaction.followup.send(
            f"Missing permission to send messages in {target_channel.mention}.",
            ephemeral=True,
        )
    except Exception as exc:
        await interaction.followup.send(f"Failed to send warning: `{exc}`", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Set DISCORD_BOT_TOKEN or put the bot token in Token.txt.")
    bot.run(TOKEN)