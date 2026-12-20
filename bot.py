import os
import re
from pathlib import Path
from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands, tasks
import psycopg
from psycopg.rows import dict_row

BASE_DIR = Path(__file__).resolve().parent

EXCLUDED_ROLES = {"owner", "co-owner", "officer", "admin", "employer"}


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


TOKEN = load_token()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
KICKCHECK_CHANNEL_ID = int(os.getenv("KICKCHECK_CHANNEL_ID", "0") or "0")

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)


def get_db_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)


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
    days = max((datetime.now(timezone.utc) - joined_at).total_seconds() / 86400.0, 1.0 / 24.0)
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


def pick_kick_candidate(roster):
    eligible = [
        r for r in roster
        if not is_excluded_staff(r["role"]) and r["tenure_days"] >= 1.0
    ]
    if not eligible:
        return None
    eligible.sort(key=lambda r: (r["delta_24h"], r["pace"], r["score"]))
    return eligible[0]


def _normalize_handle(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def find_guild_member_for_player(guild: discord.Guild | None, player_name: str) -> discord.Member | None:
    if guild is None:
        return None
    target = _normalize_handle(player_name)
    if not target:
        return None

    # 1. Exact normalized match
    for member in guild.members:
        candidates = (member.name, member.global_name or "", member.display_name)
        if any(_normalize_handle(c) == target for c in candidates):
            return member

    # 2. Substring match (handles Bloxlink nicknames like "the_fierking( the_fierking)")
    if len(target) >= 3:
        for member in guild.members:
            if target in _normalize_handle(member.display_name) or target in _normalize_handle(member.name):
                return member

    return None


def build_kickcheck_embed(candidate, total_players: int) -> discord.Embed:
    embed = discord.Embed(
        title="Automated 24h Kick Check (Members Only)",
        color=discord.Color.orange(),
        timestamp=datetime.now(timezone.utc),
    )
    if not candidate:
        embed.description = f"Checked **{total_players}** members — no eligible kick candidates right now."
        return embed

    embed.description = (
        f"Lowest-activity eligible member (staff excluded, tenure >= 1d):\n"
        f"**{candidate['name']}** (`#{candidate['rank']}` • ID `{candidate['id']}` • `{candidate['role']}`)"
    )
    embed.add_field(name="Score", value=f"{candidate['score']:,}", inline=True)
    embed.add_field(name="Top Score Today", value=f"{candidate['delta_24h']:+}", inline=True)
    embed.add_field(name="Top Score / Day", value=f"{candidate['pace']}/d", inline=True)
    return embed


@tasks.loop(hours=24)
async def daily_kick_check():
    if KICKCHECK_CHANNEL_ID == 0:
        print("KICKCHECK_CHANNEL_ID is 0; skipping kick check post.")
        return

    channel = bot.get_channel(KICKCHECK_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(KICKCHECK_CHANNEL_ID)
        except Exception as exc:
            print(f"Kickcheck channel fetch failed: {exc}")
            return

    try:
        roster = fetch_roster_with_24h_delta(include_staff=False)
        candidate = pick_kick_candidate(roster)
        embed = build_kickcheck_embed(candidate, len(roster))
        await channel.send(embed=embed)
    except Exception as exc:
        print(f"Daily kickcheck failed: {exc}")


@daily_kick_check.before_loop
async def before_daily_kick_check():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash command(s)")
    except Exception as exc:
        print(f"Slash sync failed: {exc}")

    if not daily_kick_check.is_running():
        daily_kick_check.start()


@bot.tree.command(name="leaderboard", description="Show all squad players in the race (including honor & officers)")
@app_commands.choices(sort_by=[
    app_commands.Choice(name="Top Score", value="score"),
    app_commands.Choice(name="Top Score Today", value="delta"),
    app_commands.Choice(name="Top Score / Day", value="pace"),
])
async def leaderboard(interaction: discord.Interaction, sort_by: str = "score"):
    await interaction.response.defer()
    try:
        roster = fetch_roster_with_24h_delta(include_staff=True)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`")
        return

    if not roster:
        await interaction.followup.send("No players found in `players`.")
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

    for i in range(0, len(embeds), 10):
        batch = embeds[i:i + 10]
        await interaction.followup.send(embeds=batch)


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


@bot.tree.command(name="stats", description="Show stats for a squad player")
async def stats(interaction: discord.Interaction, player_name: str):
    await interaction.response.defer()
    try:
        roster = fetch_roster_with_24h_delta(include_staff=True)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`")
        return

    match = next((r for r in roster if r["name"].lower() == player_name.lower()), None)
    if not match:
        await interaction.followup.send(f"Player `{player_name}` not found.")
        return

    joined_dt = match["joined_at"]
    joined_str = joined_dt.strftime("%Y-%m-%d %H:%M") if isinstance(joined_dt, datetime) else "N/A"
    embed = discord.Embed(title=f"Stats: {match['name']}", color=discord.Color.green())
    embed.add_field(name="Rank", value=f"#{match['rank']}", inline=True)
    embed.add_field(name="ID", value=str(match["id"]), inline=True)
    embed.add_field(name="Role", value=match["role"], inline=True)
    embed.add_field(name="Score", value=f"{match['score']:,}", inline=True)
    embed.add_field(name="Top Score Today", value=f"{match['delta_24h']:+}", inline=True)
    embed.add_field(name="Top Score / Day", value=f"{match['pace']}/d", inline=True)
    embed.add_field(name="Contribution", value=f"{match['share_pct']}%", inline=True)
    embed.add_field(name="Joined At", value=joined_str, inline=True)
    await interaction.followup.send(embed=embed)


# Finds the least-contributing eligible member (same rules as the kick check) and
# posts a warning in general/target chat tagging them that they will be kicked if
# they don't play due to poor contribution to clan growth.
@bot.tree.command(name="kick", description="Warn the least-contributing eligible member in chat")
@app_commands.default_permissions(kick_members=True)
@app_commands.describe(
    channel="Channel to post the warning in (defaults to KICKCHECK_CHANNEL_ID or current channel)",
)
async def kick_warning(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
):
    await interaction.response.defer(ephemeral=True)

    target_channel = channel
    if target_channel is None and KICKCHECK_CHANNEL_ID:
        fetched = bot.get_channel(KICKCHECK_CHANNEL_ID)
        if isinstance(fetched, discord.TextChannel):
            target_channel = fetched
    if target_channel is None and isinstance(interaction.channel, discord.TextChannel):
        target_channel = interaction.channel

    if target_channel is None:
        await interaction.followup.send("No valid text channel found to send the warning.", ephemeral=True)
        return

    try:
        roster = fetch_roster_with_24h_delta(include_staff=False)
    except Exception as exc:
        await interaction.followup.send(f"DB error: `{exc}`", ephemeral=True)
        return

    candidate = pick_kick_candidate(roster)
    if not candidate:
        await interaction.followup.send("No eligible kick candidates found right now.", ephemeral=True)
        return

    member = find_guild_member_for_player(interaction.guild, candidate["name"])
    mention_text = member.mention if member else f"**{candidate['name']}**"

    embed = discord.Embed(
        title="⚠️ Clan Contribution Warning",
        description=(
            f"{mention_text}, if you don't play, you will be **kicked** due to your "
            f"poor contribution for our clan growth."
        ),
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Score", value=f"{candidate['score']:,}", inline=True)
    embed.add_field(name="Top Score Today", value=f"{candidate['delta_24h']:+}", inline=True)
    embed.add_field(name="Top Score / Day", value=f"{candidate['pace']:.1f}/d", inline=True)
    embed.set_footer(text=f"Triggered by {interaction.user.display_name}")

    try:
        await target_channel.send(content=mention_text, embed=embed)
        note = "" if member else " (no matching Discord member found to @tag; used DB name)"
        await interaction.followup.send(
            f"Warned **{candidate['name']}** in {target_channel.mention}.{note}",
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