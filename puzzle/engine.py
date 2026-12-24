"""Pure rules. All positions are zero-based until rendered."""
from collections import Counter
from datetime import datetime
import math
import random
import re
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def day(now):
    return datetime.fromtimestamp(now, PACIFIC).date().isoformat()


def total(a):
    return sum(a["piece_rows"])


def revealed(a):
    if "revealed" not in a:
        a["revealed"] = sorted(set(range(total(a))) - set(a["unposted_positions"]))
    return set(a["revealed"])


def draw(a):
    seen = revealed(a)
    deck = a["unposted_positions"]
    if not deck:
        deck.extend(range(total(a)))
        random.shuffle(deck)
        if deck[-1] == a.get("last_piece"):
            deck[0], deck[-1] = deck[-1], deck[0]
    pos = deck.pop()
    a["last_piece"] = pos
    a["revealed"] = sorted(seen | {pos})
    return pos


def pace(a):
    cycles = a["posted_total"] / total(a)
    if cycles < 1:
        return "Opening", 1
    if cycles < 2:
        return "Midgame", .85
    if cycles < 3:
        return "Endgame", .65
    return "Overtime", .5


def special(a):
    if a.get("coop"):
        return "Team"
    kind = random.choices(["Standard", "Double", "Mystery", "Community", "Golden"],
                          weights=[75, 10, 7, 5, 3])[0]
    # Bonus claims require an already revealed pool. Never replace a scheduled draw.
    return "Standard" if kind in ("Mystery", "Golden") and len(revealed(a)) < 2 else kind


def normalize(s):
    return " ".join(re.findall(r"\w+", s.casefold()))


def answers(text):
    items = [s.strip() for s in text.split("|")]
    keys = {normalize(s) for s in items}
    if not 1 <= len(items) <= 3 or "" in keys or len(keys) != len(items) or max(map(len, items)) > 80:
        raise ValueError("Enter 1 to 3 different answers separated by |, each up to 80 characters.")
    return items


def guess(a, uid, value, now):
    if not a.get("answers"):
        raise ValueError("No answer key for this legacy image.")
    if uid in a.get("insiders", []):
        raise ValueError("Image contributors and answer setters cannot guess their own puzzle.")
    if not normalize(value):
        raise ValueError("Enter a guess.")
    attempts = a.setdefault("guesses", {})
    if attempts.get(uid) == day(now):
        raise ValueError("You already guessed today. Try again after Pacific midnight.")
    attempts[uid] = day(now)
    if normalize(value) in map(normalize, a["answers"]):
        a.setdefault("detective", uid)
    return "Guess recorded. The first correct guess will be announced at the reveal."


def check_offer(a, uid, give, want):
    inv = a["inventories"].get(uid, [])
    if a.get("coop") or give not in range(total(a)) or want not in range(total(a)):
        raise ValueError("Choose two valid positions in a competitive puzzle.")
    if inv.count(give) < 2 or want in inv:
        raise ValueError("Offer a spare and request a piece you lack.")


def offer(a, uid, give, want, now):
    check_offer(a, uid, give, want)
    a.setdefault("offers", {})[uid] = [give, want, now]


def exchange(a, uid, owner, stamp, now):
    item = a.get("offers", {}).get(owner)
    if uid == owner or not item or stamp != item[2] or now >= stamp + 86400:
        raise ValueError("Offer unavailable. Reopen Trades.")
    pair = ":".join(sorted((owner, uid)))
    if pair in a.get("pairs", []):
        raise ValueError("This pair already traded this round.")
    give, want, _ = item
    check_offer(a, owner, give, want)
    check_offer(a, uid, want, give)
    for user, spare, new in ((uid, want, give), (owner, give, want)):
        inv = a["inventories"][user]
        inv.remove(spare)
        inv.append(new)
        a["offers"].pop(user, None)
        trades = a.setdefault("trades", {})
        trades[user] = trades.get(user, 0) + 1
    a.setdefault("pairs", []).append(pair)


def leader(a):
    return max((len(set(inv)) for inv in a["inventories"].values()), default=0)


def catch_up(a, uid, now):
    inv = a["inventories"].get(uid, [])
    gap = leader(a) - len(set(inv))
    if a.get("coop") or gap < 2 or a.get("boost", {}).get(uid) == day(now):
        raise ValueError("Catch up once per Pacific day when at least two pieces behind.")
    count = max(1, total(a)//4) if uid not in a["inventories"] and leader(a)*2 >= total(a) else 1
    choices = sorted(revealed(a) - set(inv))
    count = min(count, gap-1, len(choices))
    if not count:
        raise ValueError("No eligible pieces yet.")
    a.setdefault("boost", {})[uid] = day(now)
    a["inventories"].setdefault(uid, []).extend(random.sample(choices, count))
    return count


def expired(entry, now):
    return entry["shared"] and now >= entry["opened_ts"] + entry["window_minutes"] * 60


def claim(a, uid, mid, now, choice=None):
    entry = a["open_messages"].get(mid)
    if not entry or expired(entry, now) or int(uid) in entry["claimants"]:
        raise ValueError("Claim closed or already collected.")
    inv = a["inventories"].get(uid, [])
    pieces = entry.get("pieces", [entry["piece_index"]])
    kind = entry.get("kind", "Standard")
    missing = revealed(a) - set(inv)
    if kind == "Golden":
        if total(a) - len(set(inv)) <= 1 or choice not in missing:
            raise ValueError("Select a revealed missing position. Gold cannot complete your set.")
        pieces = [choice]
    elif kind == "Mystery":
        if not missing:
            raise ValueError("You already have all revealed pieces.")
        pieces = [random.choice(sorted(missing))]
    if a.get("coop"):
        if pieces[0] in a.get("team", []):
            raise ValueError("Already on the team board.")
        today = day(now)
        daily = a.setdefault("daily", {}).setdefault(today, {})
        if daily.get(uid, 0) >= math.ceil(total(a)/3):
            raise ValueError("Daily team limit reached. Come back after Pacific midnight.")
        daily[uid] = daily.get(uid, 0) + 1
        a.setdefault("team", []).extend(pieces)
    elif not entry["shared"] and set(pieces) <= set(inv):
        raise ValueError("Already owned. A free spare is available after someone claims it.")
    gained = set(pieces) - set(inv)
    fresh = len(gained)
    # Who claimed this drop, with what was new to them and what they already owned.
    entry.setdefault("roster", {})[uid] = [sorted(gained), sorted(set(pieces) - gained)]
    a["inventories"].setdefault(uid, []).extend(pieces)
    if entry["shared"]:
        entry["claimants"].append(int(uid))
    else:
        del a["open_messages"][mid]
        # Exclusive duplicates never consume another player's opportunity.
        if not a.get("coop") and kind in ("Standard", "Double"):
            a.setdefault("spares", {})[mid] = [pieces, [uid], entry]
            while len(a["spares"]) > total(a)*2:
                del a["spares"][next(iter(a["spares"]))]
    return fresh, entry


def spare(a, uid, mid):
    item = a.get("spares", {}).get(mid)
    inv = a["inventories"].get(uid, [])
    if not item or uid in item[1]:
        raise ValueError("No spare available for you here.")
    options = [p for p in item[0] if inv.count(p) == 1]
    if not options:
        raise ValueError("You need exactly one copy of this position to take a spare.")
    inv.append(options[0])
    item[1].append(uid)
    if len(item) < 3:
        return None  # claimed before drops kept a roster
    item[2].setdefault("roster", {})[uid] = [[], [options[0]]]
    return item[2]


def finish_check(a, users, threshold, deadline, now):
    if a.get("coop"):
        if len(a.get("team", [])) == total(a):
            a["team_win"] = True
            a["finalize_after_ts"] = now
        return
    for uid in users:
        if len(set(a["inventories"][uid])) == total(a) and int(uid) not in a["completions"]:
            a["completions"].append(int(uid))
    if len(a["completions"]) >= threshold and a.get("finalize_after_ts") is None:
        a["finalize_after_ts"] = deadline or now


def badges(s):
    checks = [("First Steps", "pieces_collected", 1), ("Getting Somewhere", "half", 1),
              ("So Close", "near", 1), ("Dedicated Collector", "pieces_collected", 100),
              ("Puzzle Master", "puzzles_won", 5), ("Master Trader", "trades", 10),
              ("Detective", "detective", 5), ("Underdog", "underdog", 1),
              ("Team Player", "team", 1)]
    return [label for label, field, n in checks if s.get(field, 0) >= n]


def record(a, stats, seasons, now, closing=False):
    """Account deltas once per round, including legacy claims already counted by v1."""
    month = day(now)[:7]
    board = seasons.setdefault(month, {})
    for key in sorted(seasons)[:-13]:
        del seasons[key]
    users = set(a["inventories"]) | set(a.get("guesses", {}))
    for uid in users:
        s = stats.setdefault(uid, {"pieces_collected": 0, "puzzles_won": 0})
        n = len(set(a["inventories"].get(uid, [])))
        t = total(a)
        won = int(uid) in a["completions"] and closing
        values = dict(pieces_collected=n, trades=a.get("trades", {}).get(uid, 0),
                      half=int(2*n >= t and not a.get("coop")), puzzles_won=int(won),
                      detective=int(closing and a.get("detective") == uid),
                      near=int(closing and n == t-1 and not a.get("coop")),
                      underdog=int(won and uid in a.get("late", [])),
                      team=int(closing and a.get("team_win", False) and n > 0))
        row = board.setdefault(uid, {})
        if a.get("daily_done", {}).get(uid) == day(now) and s.get("last_task") != day(now):
            s["last_task"] = day(now)
            s["tasks"] = s.get("tasks", 0)+1
            row["tasks"] = row.get("tasks", 0)+1
        previous = a.setdefault("credited", {}).setdefault(uid, {})
        for field, amount in values.items():
            diff = max(0, amount - previous.get(field, 0))
            if diff:
                s[field] = s.get(field, 0) + diff
                row[field] = row.get(field, 0) + diff
                previous[field] = amount
        row["points"] = sum(row.get(k, 0)*v for k, v in
                            dict(pieces_collected=1, half=2, puzzles_won=10, detective=5, team=5, tasks=2).items())
        if closing:
            s["streak"] = s.get("streak", 0) + 1 if s.get("last_round") == a.get("previous") else 1
            s["last_round"] = a["started_ts"]
            s["best_streak"] = max(s.get("best_streak", 0), s["streak"])
            if not a.get("coop"):
                s["best_percent"] = max(s.get("best_percent", 0), n*100//t)
            if won:
                elapsed = int(a.get("finished", {}).get(uid, now) - a["started_ts"])
                s["fastest"] = min(elapsed, s.get("fastest", elapsed))
        s["badges"] = badges(s)


def summary(a, now):
    counts = {u: len(set(v)) for u, v in a["inventories"].items()}
    return dict(image=a["image_id"], end=now, seconds=int(now-a["started_ts"]),
                players=sorted(set(counts) | set(a.get("guesses", {}))),
                pieces=sum(counts.values()), trades=len(a.get("pairs", [])),
                winners=a["completions"], detective=a.get("detective"),
                unfinished=sum(0 < n < total(a) for n in counts.values()) if not a.get("coop") else 0,
                coop=bool(a.get("coop")))


def report(history):
    rows = history[-10:]
    if not rows:
        return "No completed rounds tracked yet."
    players = Counter(u for r in rows for u in r["players"])
    wins = Counter(u for r in rows for u in r["winners"])
    return (f"Last {len(rows)} rounds | {len(players)} players, "
            f"{sum(n > 1 for n in players.values())} in multiple rounds. "
            f"Most wins by one player: {max(wins.values(), default=0)}/{sum(wins.values())}.\n"
            + "\n".join(f"#{r['image']} | {len(r['players'])} played, {r['unfinished']} partial sets, "
                        f"{r['trades']} trades, {r['seconds']//3600}h" for r in rows))


def retention(history, now):
    periods = []
    for start in (0, 28):
        counts = Counter(uid for r in history if start*86400 <= now-r["end"] < (start+28)*86400
                         for uid in r["players"])
        periods.append((len(counts), sum(n >= 2 for n in counts.values())))
    return periods


def theme_choices(pool, active_id):
    return sorted({m["theme"] for k,m in pool.items() if not m.get("retired") and m.get("theme")
                   and k != str(active_id)})[:10]


def voted_image(a, pool):
    counts = Counter(a.get("votes", {}).values())
    for theme, _ in counts.most_common():
        candidates = [int(k) for k,m in pool.items() if m.get("theme") == theme and
                      not m.get("retired") and k != str(a["image_id"])]
        if candidates:
            return random.choice(candidates)
    return None


def daily_task(a, now, uid=None):
    if a.get("coop"):
        return "Contribute to the team"
    tasks = ["Claim a new position", "Collect a spare"]
    if a.get("answers") and uid not in a.get("insiders", []):
        tasks.append("Guess the image")
    return tasks[datetime.fromtimestamp(now, PACIFIC).date().toordinal() % len(tasks)]


def challenge(a, uid, action, now):
    if daily_task(a, now, uid) != action or a.get("daily_done", {}).get(uid) == day(now):
        return False
    a.setdefault("daily_done", {})[uid] = day(now)
    return True
