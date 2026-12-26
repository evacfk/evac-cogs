"""Rabbit Drop. Persist the rolled values with each board, never reroll on read."""

from collections import Counter
from datetime import date
from itertools import combinations
from random import SystemRandom

from .drop_movies import EXTRA_MOVIES, MOVIES

DAYS = 14
GOAL = 5
# Catalog runtimes, fictional shop prices and approximate distances from LA in 100 mi.
DECKS = (
    (
        "Movie Marathon",
        "min",
        "Use the listed editions’ runtimes in minutes.",
        0,
        MOVIES,
    ),
    (
        "Market Run",
        "coins",
        "Guess today's fictional shop prices. Nothing costs real currency.",
        6,
        {
            "Tea tin": 9,
            "Backpack": 35,
            "Silk scarf": 28,
            "Leather boots": 65,
            "Silver locket": 47,
            "Pocket watch": 55,
            "Deck of cards": 5,
            "Tea set": 39,
            "Croissant": 4,
            "Tea towel": 7,
            "Lamp": 29,
            "Picnic basket": 33,
            "Straw hat": 16,
            "Desk fan": 22,
            "Plush rabbit": 19,
            "Beanbag": 49,
            "Alarm clock": 15,
            "Umbrella": 17,
            "Snow globe": 13,
            "Chess set": 32,
            "Cookbook": 20,
            "Scented candle": 11,
            "Lunchbox": 14,
            "Suitcase": 60,
            "Rug": 44,
            "Mirror": 31,
            "Fancy cake": 38,
            "Velvet cushion": 24,
            "Armchair": 72,
            "Bicycle": 95,
            "Coffee grinder": 34,
            "Espresso machine": 90,
            "Toaster": 26,
            "Coat": 58,
        },
    ),
    (
        "Flight Club",
        "× 100 mi",
        "Three separate flights from Los Angeles. Each gets 0–300 miles of detours.",
        3,
        {
            "Tokyo": 55,
            "Seoul": 60,
            "Sydney": 75,
            "Auckland": 65,
            "New York": 25,
            "Chicago": 17,
            "Miami": 23,
            "London": 54,
            "Paris": 57,
            "Madrid": 58,
            "Rome": 63,
            "Honolulu": 26,
            "Vancouver": 11,
            "Toronto": 22,
            "San Francisco": 3,
            "Seattle": 10,
            "Mexico City": 16,
            "Lima": 42,
            "Rio de Janeiro": 63,
            "Buenos Aires": 61,
            "Cairo": 76,
            "Dubai": 83,
            "Singapore": 88,
            "Bangkok": 83,
            "Manila": 73,
            "Hong Kong": 73,
            "Beijing": 62,
            "Berlin": 58,
            "Dublin": 52,
            "Reykjavik": 43,
            "Boston": 26,
            "Denver": 9,
            "Las Vegas": 2,
            "Anchorage": 23,
        },
    ),
)


def make_round(day, today, rng=None):
    rng = rng or SystemRandom()
    title, unit, clue, bonus, deck = DECKS[(day - 1) % len(DECKS)]
    items = sorted([[n, deck[n] + rng.randint(0, bonus)] for n in rng.sample(list(deck), 25)])
    sums = Counter(sum(v for _, v in trio) for trio in combinations(items, 3))
    targets = [t for t in sorted(sums) if sums[t] >= 2]
    target = rng.choice(targets[len(targets) // 3 : 2 * len(targets) // 3])
    return {
        "day": day,
        "date": today,
        "title": title,
        "unit": unit,
        "clue": clue,
        "items": items,
        "target": target,
        "entries": {},
        "shared": [],
        "posts": {},
        "thread_id": None,
    }


def remaining(r, picks):
    return r["target"] - sum(r["items"][i][1] for i in picks)


def validate(r, picks):
    if len(picks) != 3 or len(set(picks)) != 3 or not all(i in range(len(r["items"])) for i in picks):
        raise ValueError("Choose three different items.")


def record(r, uid, picks):
    validate(r, picks)
    if uid in r["entries"]:
        return False
    r["entries"][uid] = list(picks)
    return True


def scores(r):
    return {u: remaining(r, p) for u, p in r["entries"].items()}


def rank(r, uid):
    s = scores(r)
    return None if s[uid] < 0 else 1 + sum(0 <= v < s[uid] for v in s.values())


def hits(r):
    return sum(0 <= 10 * v <= r["target"] for v in scores(r).values())


def heading(r):
    return f"🐇 **Rabbit Drop · {r['day']}/{DAYS} · {r['title']}**"


def prompt(r):
    return (
        f"{heading(r)}\n"
        f"Pick three to get as close to **{r['target']} {r['unit']}** as you can without going over. "
        f"{r['clue']}\nType **`/rabbitdrop`** or tap Play. One lock-in per person until midnight Pacific. "
        "Your score and animation post in the round’s thread. Play by instinct and save spoilers for the finishers’ thread.\n"
        f"Team goal · {GOAL} players within 10% under or exactly on target. Top picks revealed tomorrow."
    )


def closed_prompt(r):
    return f"{heading(r)}\n**Day {r['day']} closed** · Target {r['target']} {r['unit']}\n\n{reveal(r)}"


def board(r):
    s = scores(r)
    valid = sorted((v, u) for u, v in s.items() if v >= 0)
    lines = [f"🐇 **{r['title']}** · {len(s)} player{'s' if len(s) != 1 else ''} · Team {hits(r)}/{GOAL}"]
    for i, (v, u) in enumerate(valid[:10]):
        if not i or v != valid[i - 1][0]:
            place = i + 1
        lines.append(f"#{place} <@{u}> · {v} short" if v else f"#1 <@{u}> · Perfect!")
    return "\n".join(lines)


def result(r, uid, private=True):
    picks = r["entries"][uid]
    gap = remaining(r, picks)
    outcome = f"{gap} short" if gap > 0 else (f"{-gap} over" if gap else "Perfect! 🎯")
    if private and gap > 0:
        outcome = f"#{rank(r, uid)} · {outcome}"
    text = f"🐇 Rabbit Drop #{r['day']} · {r['target'] - gap}/{r['target']} {r['unit']} · {outcome}"
    if private:
        text += "\n" + " · ".join(f"{r['items'][i][0]} ({r['items'][i][1]})" for i in picks)
    return text


def reveal(r):
    s = scores(r)
    if not s:
        return "No entries."
    counts = Counter(i for picks in r["entries"].values() for i in picks)
    top, n = counts.most_common(1)[0]
    valid = sorted((v, u) for u, v in s.items() if v >= 0)
    text = (
        f"**Day {r['day']} results** · {len(s)} played · Team {hits(r)}/{GOAL}\n"
        f"Crowd favorite · {r['items'][top][0]} ({n})"
    )
    if valid:
        best, uid = valid[0]
        names = [f"<@{u}>" for v, u in valid if v == best]
        text += f"\n🏆 {len(names)} at the top · " + ", ".join(names[:8]) + "\n" + result(r, uid)
    played = {tuple(sorted(p)) for p in r["entries"].values()}
    for p in combinations(range(min(25, len(r["items"]))), 3):
        if p not in played and remaining(r, p) == 0:
            text += "\nUnclaimed perfect trio · " + " + ".join(r["items"][i][0] for i in p)
            break
    return text


def stats(rounds, uid):
    played = [r for r in rounds if uid in r["entries"]]
    streak = best = 0
    last = None
    for r in played:
        today = date.fromisoformat(r["date"])
        streak = streak + 1 if last and (today - last).days == 1 else 1
        best = max(best, streak)
        last = today
    badges = [
        (played, "Curious Rabbit"),
        (best >= 7, "Mad Hatter"),
        (any(scores(r)[uid] == 0 for r in played), "Cheshire Cat"),
        (sum(hits(r) >= GOAL for r in played) >= 10, "Tea Party"),
        (len({r["title"] for r in played if rank(r, uid) == 1}) >= 3, "Wild Card"),
    ]
    return f"{len(played)} played · Best streak {best} days\n" + " · ".join(
        name for earned, name in badges if earned
    )


def summary(rounds):
    visits = Counter(u for r in rounds for u in r["entries"])
    return (
        f"🐇 **{len(rounds)} days of Rabbit Drop complete** · {len(visits)} players · "
        f"{sum(n > 1 for n in visits.values())} came back · {sum(visits.values())} entries · "
        f"{sum(len(r['shared']) for r in rounds)} shares · {sum(hits(r) >= GOAL for r in rounds)} team goals"
    )


def room_name(r):
    category = {"Movie Marathon": "Movies", "Market Run": "Shopping", "Flight Club": "Flights"}
    return f"Rabbit Drop #{r['day']} · {category.get(r['title'], r['title'])}"


def expand_movies(r, rng=None):
    if r["title"] != "Movie Marathon" or r.get("movie_catalog"):
        return
    existing = {name for name, _ in r["items"]}
    catalog = {**DECKS[0][4], **EXTRA_MOVIES}
    # Append only. Existing selections and open confirmation buttons use positional IDs.
    for name, minutes in catalog.items():
        if name not in existing:
            r["items"].append([name, minutes])
    r["movie_catalog"] = True


def movie_picks(r, titles):
    def key(title):
        return "".join(c for c in title.casefold() if c.isalnum())

    lookup = {}
    for i, (name, _) in enumerate(r["items"]):
        lookup[key(name)] = i
        lookup[key(name.split(" (")[0])] = i
    picks = []
    for number, title in enumerate(titles, 1):
        if key(title) not in lookup:
            raise ValueError(f"Movie {number} isn't in today's catalog. Check the title or try another movie.")
        picks.append(lookup[key(title)])
    validate(r, picks)
    return picks
