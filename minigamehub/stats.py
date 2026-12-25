"""Shared per-user game-stats helpers backing the unified leaderboard.

One `user_stats`-equivalent table (Config's per-member `games` dict) across
every game type instead of four separate leaderboards living in four
separate cogs (design doc, Config schema section).
"""
import time
from typing import Optional

from redbot.core import Config


async def record_result(config: Config, member, game_key: str, good: bool) -> int:
    """Update a member's good/bad/streak counters for `game_key`. Returns the
    member's new streak count (0 if this result broke/wasn't a streak)."""
    async with config.member(member).games() as games:
        entry = games.setdefault(game_key, {"good": 0, "bad": 0, "streak": 0, "highest_streak": 0})
        if good:
            getattr(getattr(member, "_state", None), "dispatch", lambda *a: None)("wonderland_quest", member, "minigame", 1)   # daily quests (wonderland)
            entry["good"] += 1
            entry["streak"] += 1
            entry["highest_streak"] = max(entry["highest_streak"], entry["streak"])
        else:
            entry["bad"] += 1
            entry["streak"] = 0
        streak = entry["streak"]
        wins = sum(row["good"] for row in games.values()) if good else 0
    guild = getattr(member, "guild", None)
    if good and guild is not None and hasattr(config, "guild"):
        dispatch = getattr(getattr(member, "_state", None), "dispatch", None)
        if dispatch is not None:
            dispatch("wonderland_badge_progress", guild.id, member.id, {"Minigame wins": wins})
        await bump_game(config, guild, game_key, won_by=member.id)
    return streak


async def get_member_summary(config: Config, member) -> dict:
    games = await config.member(member).games()
    return {"games": games}


async def bump_game(config: Config, guild, game_key: str, *, spawned: bool = False, won_by: Optional[int] = None,
                    timed_out: bool = False, series: Optional[str] = None, solve_seconds: Optional[float] = None,
                    series_round: bool = False, series_solved: bool = False) -> None:
    """Server-wide counters for one game, for the feature review in `.mgh diagnostics`."""
    async with config.guild(guild).game_stats() as all_stats:
        if not all_stats.get("since"):
            all_stats["since"] = time.time()
        g = all_stats.setdefault(game_key, {"spawns": 0, "wins": 0, "timeouts": 0, "winners": []})
        if spawned:
            g["spawns"] += 1
        if won_by is not None:
            g["wins"] += 1
            if won_by not in g["winners"]:
                g["winners"].append(won_by)
        if timed_out:
            g["timeouts"] += 1
        if solve_seconds is not None:
            g["solve_seconds"] = g.get("solve_seconds", 0) + solve_seconds
        if series:
            row = g.setdefault("series", {}).setdefault(series, [0, 0])  # [rounds, solved]
            if series_round:
                row[0] += 1
            if series_solved:
                row[1] += 1


def review_lines(all_stats: dict, keys) -> list:
    """`.mgh diagnostics` lines for the feature review: per game spawns, wins and unique winners; for whosthat
    also the solve rate, average solve time and the easiest/hardest series (3+ rounds)."""
    lines = []
    for key in keys:
        g = all_stats.get(key)
        if not g or not (g.get("spawns") or g.get("wins")):
            continue
        spawns, wins = g.get("spawns", 0), g.get("wins", 0)
        line = f"{key:<9} spawns={spawns:<4} wins={wins:<4} winners={len(g.get('winners', []))}"
        if g.get("timeouts"):
            line += f" timeouts={g['timeouts']}"
        lines.append(line)
        if key == "whosthat" and spawns:
            rounds = wins + g.get("timeouts", 0)
            rate = f"{100 * wins / rounds:.0f}%" if rounds else "--"
            avg = f"{g.get('solve_seconds', 0) / wins:.0f}s" if wins else "--"
            lines.append(f"          solved {rate}, average {avg} to solve")
            series = [(name, r) for name, r in g.get("series", {}).items() if r[0] >= 3]
            series.sort(key=lambda item: item[1][1] / item[1][0])
            if series:
                hard = ", ".join(f"{n[:18]} {100 * r[1] / r[0]:.0f}%" for n, r in series[:3])
                easy = ", ".join(f"{n[:18]} {100 * r[1] / r[0]:.0f}%" for n, r in series[-3:][::-1])
                lines.append(f"          hardest: {hard}")
                lines.append(f"          easiest: {easy}")
    return lines
