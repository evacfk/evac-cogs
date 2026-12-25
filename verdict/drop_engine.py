"""Rabbit Drop. Persist the rolled values with each board, never reroll on read."""

from collections import Counter
from datetime import date
from itertools import combinations
from random import SystemRandom

DAYS = 14
GOAL = 5
# Approximate runtimes, fictional shop prices and approximate distances from LA in 100 mi.
DECKS = (
    (
        "Movie Marathon",
        "min",
        "Movie lengths include 0–10 extra minutes of trailers each.",
        10,
        {
            "Shrek": 90,
            "Up": 96,
            "The Lion King (1994)": 88,
            "Titanic": 194,
            "Interstellar": 169,
            "Jaws": 124,
            "Toy Story": 81,
            "Frozen": 102,
            "Coco": 105,
            "Ratatouille": 111,
            "Inception": 148,
            "Barbie": 114,
            "Oppenheimer": 180,
            "Mean Girls (2004)": 97,
            "The Matrix": 136,
            "Finding Nemo": 100,
            "Jurassic Park": 127,
            "Twilight": 122,
            "Avatar (2009)": 162,
            "Spirited Away": 125,
            "Alien": 117,
            "The Avengers (2012)": 143,
            "Dune (2021)": 155,
            "WALL-E": 98,
            "The Incredibles": 115,
            "Tangled": 100,
            "The Batman (2022)": 176,
            "Moana": 107,
            "The Dark Knight": 152,
            "Casablanca": 102,
            "Puss in Boots": 90,
            "Knives Out": 130,
            "The Princess Bride": 98,
            "Gladiator": 155,
        },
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


def prompt(r):
    return (
        f"🐇 **Rabbit Drop · {r['day']}/{DAYS} · {r['title']}**\n"
        f"Pick three to get as close to **{r['target']} {r['unit']}** as you can without going over. "
        f"{r['clue']}\nType **`/rabbitdrop`** or tap Play. One lock-in per person until midnight Pacific. "
        "Same hidden values for everyone. Play by instinct and save spoilers for the finishers’ thread.\n"
        f"Team goal · {GOAL} players within 10% under or exactly on target. Top picks revealed tomorrow."
    )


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
    outcome = f"#{rank(r, uid)} · {gap} short" if gap > 0 else (f"{-gap} over" if gap else "Perfect! 🎯")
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


# Standard theatrical editions in minutes. Each round freezes its own trailer bonuses.
EXTRA_MOVIES = {
    "Paddington": 95,
    "Paddington 2": 103,
    "The Wild Robot": 102,
    "Inside Out": 95,
    "Inside Out 2": 96,
    "Wreck-It Ralph": 101,
    "Zootopia": 108,
    "Encanto": 102,
    "Toy Story 2": 92,
    "Toy Story 3": 103,
    "Toy Story 4": 100,
    "Shrek 2": 93,
    "Kung Fu Panda": 92,
    "How to Train Your Dragon (2010)": 98,
    "The Iron Giant": 86,
    "Monsters, Inc.": 92,
    "Cars": 117,
    "Brave": 93,
    "Luca": 95,
    "Soul": 100,
    "The Lego Movie": 100,
    "Coraline": 100,
    "The Nightmare Before Christmas": 76,
    "My Neighbor Totoro": 86,
    "Princess Mononoke": 133,
    "Your Name": 106,
    "Howl's Moving Castle": 119,
    "Ponyo": 101,
    "Akira": 124,
    "Kiki's Delivery Service": 103,
    "The Little Mermaid (1989)": 83,
    "Beauty and the Beast (1991)": 84,
    "Mulan (1998)": 88,
    "Aladdin (1992)": 90,
    "Lilo & Stitch (2002)": 85,
    "Alice in Wonderland (1951)": 75,
    "Back to the Future": 116,
    "The Goonies": 114,
    "Home Alone": 103,
    "Elf": 97,
    "The Truman Show": 103,
    "The Mask": 101,
    "Clueless": 97,
    "Legally Blonde": 96,
    "The Devil Wears Prada": 109,
    "The Notebook": 123,
    "La La Land": 128,
    "Wicked (2024)": 160,
    "The Sound of Music": 172,
    "The Wizard of Oz": 102,
    "The Greatest Showman": 105,
    "The Hunger Games": 142,
    "Harry Potter and the Sorcerer's Stone": 152,
    "The Fellowship of the Ring": 178,
    "The Two Towers": 179,
    "The Return of the King": 201,
    "Star Wars (1977)": 121,
    "The Empire Strikes Back": 124,
    "Return of the Jedi": 131,
    "Avengers: Endgame": 181,
    "Avengers: Infinity War": 149,
    "Iron Man": 126,
    "Black Panther": 134,
    "Guardians of the Galaxy": 121,
    "Spider-Man (2002)": 121,
    "Spider-Man: Into the Spider-Verse": 117,
    "Spider-Man: No Way Home": 148,
    "Batman Begins": 140,
    "The Dark Knight Rises": 165,
    "Joker (2019)": 122,
    "Dune: Part Two": 166,
    "Arrival": 116,
    "The Martian": 144,
    "Gravity": 91,
    "Blade Runner 2049": 164,
    "Mad Max: Fury Road": 120,
    "Top Gun: Maverick": 130,
    "The Godfather": 175,
    "Pulp Fiction": 154,
    "Forrest Gump": 142,
    "Fight Club": 139,
    "The Shawshank Redemption": 142,
    "Parasite": 132,
    "Whiplash": 106,
    "Get Out": 104,
    "Us (2019)": 116,
    "Nope": 130,
    "Scream (1996)": 111,
    "A Quiet Place": 90,
    "The Shining (US)": 146,
    "The Conjuring": 112,
    "It (2017)": 135,
    "Saw (2004)": 103,
}


def expand_movies(r, rng=None):
    if r["title"] != "Movie Marathon" or r.get("movie_catalog"):
        return
    rng = rng or SystemRandom()
    existing = {name for name, _ in r["items"]}
    catalog = {**DECKS[0][4], **EXTRA_MOVIES}
    # Append only. Existing selections and open confirmation buttons use positional IDs.
    for name, minutes in catalog.items():
        if name not in existing:
            r["items"].append([name, minutes + rng.randint(0, DECKS[0][3])])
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
