"""Rabbit Drop. Persist the rolled values with each board, never reroll on read."""

from collections import Counter
from datetime import date
from itertools import combinations
from random import SystemRandom

from .drop_movies import EXTRA_MOVIES, MOVIES
from .drop_people import BIRTHDAYS

DAYS = 14
GOAL = 5
ANIMAL_WEIGH_IN = "Animal Weigh-In"
AGE_GUESS = "Age Guess"
FLIGHT_CLUB = "Flight Club"
PICK_WORDS = {3: "three", 4: "four"}
WEIGHT_BANDS = (1, 5, 10, 25, 50, 100, 200, 400, 800, 1500, 3000, 6000)

# Catalog runtimes, representative adult animal weights and approximate direct distances from Los Angeles.
DECKS = (
    (
        "Movie Marathon",
        "min",
        "Use the listed editions’ runtimes in minutes.",
        MOVIES,
    ),
    (
        ANIMAL_WEIGH_IN,
        "kg",
        "The menu gives a rough weight range for each animal.",
        {
            "Alpaca": 65,
            "African elephant": 4400,
            "American bison": 700,
            "Bald eagle": 5,
            "Bengal tiger": 185,
            "Canada goose": 4,
            "Capybara": 55,
            "Cheetah": 50,
            "Chimpanzee": 45,
            "Common wombat": 26,
            "Dromedary camel": 500,
            "Emperor penguin": 32,
            "Giant panda": 105,
            "Giraffe": 900,
            "Gray wolf": 40,
            "Great horned owl": 2,
            "Grizzly bear": 250,
            "Harbor seal": 90,
            "Hippopotamus": 1500,
            "Koala": 9,
            "Komodo dragon": 70,
            "Meerkat": 1,
            "Moose": 480,
            "North American beaver": 20,
            "Ostrich": 110,
            "Polar bear": 430,
            "Raccoon": 8,
            "Red fox": 6,
            "Red kangaroo": 60,
            "Ring-tailed lemur": 2,
            "Sea otter": 30,
            "Snow leopard": 38,
            "Southern white rhino": 2200,
            "Western gorilla": 140,
            "Wildebeest": 230,
        },
    ),
    (
        FLIGHT_CLUB,
        "mi",
        "The game uses approximate direct distances.",
        {
            "Tokyo": 5500,
            "Seoul": 6000,
            "Sydney": 7500,
            "Auckland": 6500,
            "New York": 2500,
            "Chicago": 1700,
            "Miami": 2300,
            "London": 5400,
            "Paris": 5700,
            "Madrid": 5800,
            "Rome": 6300,
            "Honolulu": 2600,
            "Vancouver": 1100,
            "Toronto": 2200,
            "San Francisco": 300,
            "Seattle": 1000,
            "Mexico City": 1600,
            "Lima": 4200,
            "Rio de Janeiro": 6300,
            "Buenos Aires": 6100,
            "Cairo": 7600,
            "Dubai": 8300,
            "Singapore": 8800,
            "Bangkok": 8300,
            "Manila": 7300,
            "Hong Kong": 7300,
            "Beijing": 6200,
            "Berlin": 5800,
            "Dublin": 5200,
            "Reykjavik": 4300,
            "Boston": 2600,
            "Denver": 900,
            "Las Vegas": 200,
            "Anchorage": 2300,
        },
    ),
    (
        AGE_GUESS,
        "years",
        "Use each person’s age as of the round date.",
        BIRTHDAYS,
    ),
)


def make_round(day, today, rng=None):
    rng = rng or SystemRandom()
    # The first three rounds started before Age Guess joined the rotation.
    cycle, deck_index = divmod(day - 4, len(DECKS)) if day > 3 else (0, day - 1)
    title, unit, clue, deck = DECKS[deck_index]
    pick_count = 4 if title == FLIGHT_CLUB else 3
    if title == AGE_GUESS:
        pick_count += cycle % 2
        day_date = date.fromisoformat(today)
        deck = {name: age_on(date.fromisoformat(birthday), day_date) for name, birthday in deck.items()}
    items = sorted([[name, deck[name]] for name in rng.sample(list(deck), 25)])
    sums = Counter(sum(value for _, value in picks) for picks in combinations(items, pick_count))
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
        "pick_count": pick_count,
        "entries": {},
        "shared": [],
        "posts": {},
        "thread_id": None,
    }


def age_on(birthday, today):
    birthday_ahead = (today.month, today.day) < (birthday.month, birthday.day)
    return today.year - birthday.year - birthday_ahead


def animal_weight_hint(weight):
    for lower, upper in zip(WEIGHT_BANDS, WEIGHT_BANDS[1:]):
        if lower <= weight < upper:
            return f"{lower:,}–{upper - 1:,} kg"
    return f"{WEIGHT_BANDS[-1]:,}+ kg"


def remaining(r, picks):
    return r["target"] - sum(r["items"][i][1] for i in picks)


def validate(r, picks):
    count = r.get("pick_count", 3)
    if len(picks) != count or len(set(picks)) != count or not all(i in range(len(r["items"])) for i in picks):
        raise ValueError(f"Choose {PICK_WORDS[count]} different items.")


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
    target = r["target"]
    count = PICK_WORDS[r.get("pick_count", 3)]
    if r["unit"] == "mi":
        goal = (
            f"Pick {count} destinations. Add their distances from Los Angeles and get as close to "
            f"**{target:,} miles** as you can"
        )
    elif r["title"] == ANIMAL_WEIGH_IN:
        goal = f"Pick three animals to get as close to **{target:,} kg total** as you can"
    elif r["title"] == AGE_GUESS:
        goal = f"Pick {count} people. Get their combined age as close to **{target} years** as you can"
    elif r["title"] == "Movie Marathon":
        goal = f"Pick {count} movies. Get as close to **{target} min** total as you can"
    else:
        goal = f"Pick {count} to get as close to **{target} {r['unit']}** as you can"
    return (
        f"{heading(r)}\n"
        f"{goal} without going over.\n"
        "Tap **Play** or type **`/rabbitdrop`** by midnight Pacific."
    )


def closed_prompt(r):
    return f"{heading(r)}\n**Day {r['day']} closed** · Target {r['target']:,} {r['unit']}\n\n{reveal(r)}"


def board(r):
    s = scores(r)
    valid = sorted((v, u) for u, v in s.items() if v >= 0)
    lines = [f"🐇 **{r['title']}** · {len(s)} player{'s' if len(s) != 1 else ''} · Team {hits(r)}/{GOAL}"]
    for i, (v, u) in enumerate(valid[:10]):
        if not i or v != valid[i - 1][0]:
            place = i + 1
        lines.append(f"#{place} <@{u}> · {v:,} short" if v else f"#1 <@{u}> · Perfect!")
    return "\n".join(lines)


def result(r, uid, private=True):
    picks = r["entries"][uid]
    gap = remaining(r, picks)
    outcome = f"{gap:,} short" if gap > 0 else (f"{-gap:,} over" if gap else "Perfect! 🎯")
    if private and gap > 0:
        outcome = f"#{rank(r, uid)} · {outcome}"
    text = f"🐇 Rabbit Drop #{r['day']} · {r['target'] - gap:,}/{r['target']:,} {r['unit']} · {outcome}"
    if private:
        text += "\n" + " · ".join(f"{r['items'][i][0]} ({r['items'][i][1]:,})" for i in picks)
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
    count = r.get("pick_count", 3)
    for p in combinations(range(min(25, len(r["items"]))), count):
        if p not in played and remaining(r, p) == 0:
            group = "trio" if count == 3 else "combination"
            text += f"\nUnclaimed perfect {group} · " + " + ".join(r["items"][i][0] for i in p)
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
    extra = ""
    if rounds and all(r.get("date") for r in rounds):
        first, back, new, days = retention(rounds)
        rate = f"{back} of {first} first-week players returned" if first else "No first-week players"
        extra = f"\nWeek 2 · {rate} · {new} new · {days}/14 days posted in the launch fortnight"
    visits = Counter(u for r in rounds for u in r["entries"])
    return (
        f"🐇 **{len(rounds)} days of Rabbit Drop complete** · {len(visits)} players · "
        f"{sum(n > 1 for n in visits.values())} came back · {sum(visits.values())} entries · "
        f"{sum(len(r['shared']) for r in rounds)} shares · {sum(hits(r) >= GOAL for r in rounds)} team goals{extra}"
    )


def room_name(r):
    category = {
        "Movie Marathon": "Movies",
        "Market Run": "Shopping",
        FLIGHT_CLUB: "Flights",
        ANIMAL_WEIGH_IN: "Animals",
        AGE_GUESS: "Ages",
    }
    return f"Rabbit Drop #{r['day']} · {category.get(r['title'], r['title'])}"


def expand_movies(r, rng=None):
    if r["title"] != "Movie Marathon" or r.get("movie_catalog"):
        return
    existing = {name for name, _ in r["items"]}
    catalog = {**DECKS[0][3], **EXTRA_MOVIES}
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


def retention(rounds):
    """Use calendar weeks from launch so a missed post does not move the cutoff."""
    from datetime import date
    start = date.fromisoformat(rounds[0]["date"])
    first, second, posted = set(), set(), set()
    for r in rounds:
        offset = (date.fromisoformat(r["date"]) - start).days
        if 0 <= offset < 14:
            posted.add(offset)
            (first if offset < 7 else second).update(r["entries"])
    return len(first), len(first & second), len(second - first), len(posted)
