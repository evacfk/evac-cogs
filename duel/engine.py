"""Pure duel rules: moves, ratings, rake, side-bet payouts, seasons. No discord and no Red in here."""
import math
import random
import re
import time
from datetime import datetime, timedelta
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")

# ------------------------------------------------------------------ moves
# Card Toss beats Hat Trick, Hat Trick beats Looking Glass, Looking Glass beats Card Toss.
MOVES = ("toss", "glass", "hat")
MOVE_ICON = {"toss": "\N{PLAYING CARD BLACK JOKER}", "glass": "\N{MIRROR}", "hat": "\N{TOP HAT}"}
MOVE_NAME = {"toss": "Card Toss", "glass": "Looking Glass", "hat": "Hat Trick"}
BEATS = {"toss": "hat", "hat": "glass", "glass": "toss"}
RULE_CHART = "\n".join(
    f"{MOVE_ICON[m]} **{MOVE_NAME[m]}**  \N{RIGHTWARDS ARROW}  beats  {MOVE_ICON[BEATS[m]]} {MOVE_NAME[BEATS[m]]}"
    for m in MOVES)
HAND = 3            # uses of each move per fight; once all nine are spent, fate decides the rest
HITS_TO_WIN = 2


def new_hand() -> Dict[str, int]:
    return {m: HAND for m in MOVES}


def moves_left(hand: Dict[str, int]) -> int:
    return sum(hand.values())


def random_move(hand: Dict[str, int]) -> Optional[str]:
    options = [m for m in MOVES if hand.get(m, 0) > 0]
    return random.choice(options) if options else None


def resolve(a: str, b: str) -> int:
    """+1 when a lands the hit, -1 when b does, 0 when the moves cancel."""
    if a == b:
        return 0
    return 1 if BEATS[a] == b else -1


def hand_line(hand: Dict[str, int]) -> str:
    return " ".join(f"{MOVE_ICON[m]}{hand[m]}" for m in MOVES)


# ------------------------------------------------------------------ rake
def split_rake(total: int, rake_pct: int, pot_share_pct: int) -> Tuple[int, int, int]:
    """(rake, to_season_pot, burned). `total` is what the rake is a share of."""
    rake = max(0, int(total) * max(0, int(rake_pct)) // 100)
    to_pot = rake * max(0, min(100, int(pot_share_pct))) // 100
    return rake, to_pot, rake - to_pot


# ------------------------------------------------------------------ side bets
def settle_bets(bets: Sequence[Tuple[int, int, int]], winner_side: int, rake_pct: int, pot_share_pct: int) -> dict:
    """Pari-mutuel settlement. `bets` is (user id, side 0/1, amount); the rake comes out of the losing pool only.

    kind: "none" (no bets), "refund" (nobody backed one of the sides, everyone gets their stake back) or "paid".
    payouts: {user id: coins to deposit}. burned includes rounding dust.
    """
    if not bets:
        return {"kind": "none", "payouts": {}, "rake": 0, "to_pot": 0, "burned": 0}
    pools = [0, 0]
    for _uid, side, amount in bets:
        pools[side] += amount
    win_pool, lose_pool = pools[winner_side], pools[1 - winner_side]
    payouts: Dict[int, int] = {}
    if not win_pool or not lose_pool:
        for uid, _side, amount in bets:
            payouts[uid] = payouts.get(uid, 0) + amount
        return {"kind": "refund", "payouts": payouts, "rake": 0, "to_pot": 0, "burned": 0}
    rake, to_pot, burned = split_rake(lose_pool, rake_pct, pot_share_pct)
    prize = lose_pool - rake
    paid = 0
    for uid, side, amount in bets:
        if side != winner_side:
            continue
        cut = amount * prize // win_pool
        payouts[uid] = payouts.get(uid, 0) + amount + cut
        paid += cut
    return {"kind": "paid", "payouts": payouts, "rake": rake, "to_pot": to_pot, "burned": burned + (prize - paid)}


# ------------------------------------------------------------------ ratings
START_RATING = 1000
RATING_FLOOR = 100
PROVISIONAL_GAMES = 10
K_NEW, K_SET = 40, 24
MIN_RANKED = 5                 # games before a rank title shows, and games a season needs for a prize
PAIR_WINDOW = 24 * 3600
TIERS = (
    (1300, "\N{RAINBOW}", "Rainbow"),
    (1100, "\N{WHITE MEDIUM STAR}", "Star"),
    (900, "\N{LOLLIPOP}", "Candy Cane"),
    (0, "\N{CANDY}", "Gumdrop"),
)


def expected(ra: float, rb: float) -> float:
    return 1 / (1 + 10 ** ((rb - ra) / 400))


def k_for(games: int) -> int:
    return K_NEW if games < PROVISIONAL_GAMES else K_SET


def pair_factor(prior_duels: int) -> float:
    """Farming guard: the second duel against the same person in a day counts half, the third and later nothing."""
    return 1.0 if prior_duels <= 0 else 0.5 if prior_duels == 1 else 0.0


def rating_delta(ra: int, rb: int, a_won: bool, games_a: int, factor: float) -> int:
    return round(k_for(games_a) * factor * ((1.0 if a_won else 0.0) - expected(ra, rb)))


def title(rating: int, games: int) -> str:
    if games < MIN_RANKED:
        return "Unranked"
    for floor, icon, name in TIERS:
        if rating >= floor:
            return f"{icon} {name}"
    return "Unranked"


def streak_label(streak: int) -> str:
    if streak >= 5:
        return "\N{FIRE}\N{FIRE} Unstoppable"
    if streak >= 3:
        return "\N{FIRE} On fire"
    return ""


def recent_opponents(recent: Dict[str, List[float]], now: Optional[float] = None) -> Dict[str, List[float]]:
    """Drop duel timestamps older than the pair window."""
    now = time.time() if now is None else now
    out = {}
    for opp, stamps in (recent or {}).items():
        keep = [t for t in stamps if now - t < PAIR_WINDOW]
        if keep:
            out[opp] = keep
    return out


# ------------------------------------------------------------------ matchmaking
PAIR_POOL = 8       # longest-waiting people considered at once (105 ways to pair 8)


class Seeker(NamedTuple):
    uid: int
    limit: int      # the most they'd wager, already capped by what they have
    rating: int
    joined: float


def parse_wager(text: str) -> Optional[int]:
    """"5000", "5,000", "5k" or "1.5m" -> coins, else None."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", str(text).replace(",", "").replace(" ", "").lower())
    if match is None or ("." in match[1] and not match[2]):
        return None
    value = int(round(float(match[1]) * {"": 1, "k": 1000, "m": 1_000_000}[match[2]]))
    return value if value > 0 else None


def _pair_cost(a: Seeker, b: Seeker) -> Tuple[int, int]:
    """How bad a pairing is: how far apart the limits are (as a ratio, in coarse steps), then the rating gap."""
    return round(abs(math.log2(a.limit / b.limit)) * 10), abs(a.rating - b.rating)


def _best_pairs(pool: List[Seeker]) -> Tuple[Tuple[int, int], List[Tuple[Seeker, Seeker]]]:
    if not pool:
        return (0, 0), []
    first, best = pool[0], None
    for i in range(1, len(pool)):
        cost, pairs = _best_pairs(pool[1:i] + pool[i + 1:])
        here = _pair_cost(first, pool[i])
        total = (cost[0] + here[0], cost[1] + here[1])
        if best is None or total < best[0]:
            best = (total, [(first, pool[i])] + pairs)
    return best


def pair_up(waiting: Sequence[Seeker]) -> List[Tuple[Seeker, Seeker]]:
    """Pair everyone so limits are as close as possible overall, then ratings. With an odd number, whoever fits
    worst sits out; on a tie it's the newest."""
    pool = sorted(waiting, key=lambda s: s.joined)[:PAIR_POOL]
    if len(pool) < 2:
        return []
    if len(pool) % 2 == 0:
        return _best_pairs(pool)[1]
    best = None
    for out in reversed(range(len(pool))):
        candidate = _best_pairs(pool[:out] + pool[out + 1:])
        if best is None or candidate[0] < best[0]:
            best = candidate
    return best[1]


# ------------------------------------------------------------------ seasons
PRIZE_SPLIT = (50, 30, 20)


def season_key(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ).strftime("%Y-%m")


def day_key(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ).strftime("%Y-%m-%d")


def soft_reset(rating: int) -> int:
    """Halve the distance to the starting rating at each new season."""
    return START_RATING + int((rating - START_RATING) / 2)


def split_prizes(pot: int, winners: int) -> Tuple[List[int], int]:
    """(prize per place, what stays in the pot). Places nobody filled keep their share in the pot."""
    prizes = [pot * share // 100 for share in PRIZE_SPLIT[:max(0, winners)]]
    return prizes, pot - sum(prizes)


def season_end_ts(ts: Optional[float] = None) -> int:
    """Unix time of the next season start (midnight Pacific on the 1st)."""
    now = datetime.fromtimestamp(time.time() if ts is None else ts, TZ)
    first = (now.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(first.timestamp())
