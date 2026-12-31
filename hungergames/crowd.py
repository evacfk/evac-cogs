"""The nightly crowd vote on what the arena throws at the tributes next. Pure rules, no discord/redbot imports.

A vote is ed["vote"] = {"for": broadcast number, "options": [twist, ...], "votes": {uid: twist}}.
"""
from __future__ import annotations

from . import engine
from .constants import FALLEN_VOTE, TWISTS, VOTE_OPTIONS


def open_vote(ed: dict, rng) -> bool:
    """Open the vote for the next show if there should be one. True if this call opened it."""
    if engine.rules(ed) < 2 or ed.get("victor") or not ed["broadcasts_done"] or engine.broadcasting(ed):
        return False
    number = ed["broadcasts_done"] + 1
    if number > engine.nights(ed) + 1 or (ed.get("vote") or {}).get("for") == number:
        return False
    used = ed["twists_used"]
    hazards = [k for k in TWISTS if k != "feast"]
    fresh = [k for k in hazards if k not in used]
    # the Feast is always on offer until it has happened, but never for the Finale
    options = ["feast"] if "feast" not in used and number <= engine.nights(ed) else []
    want = VOTE_OPTIONS - len(options)
    picks = rng.sample(fresh, min(want, len(fresh)))
    picks += rng.sample([k for k in hazards if k not in picks], want - len(picks))
    ed["vote"] = {"for": number, "options": picks + options, "votes": {}}
    return True


def is_open(ed: dict | None) -> bool:
    if not ed or ed.get("victor") or not ed.get("vote") or engine.broadcasting(ed):
        return False
    return ed["vote"]["for"] == ed["broadcasts_done"] + 1


def weight(ed: dict, uid: str) -> int:
    t = ed["roster"].get(uid)
    return FALLEN_VOTE if t is not None and not t["alive"] else 1


def cast(ed: dict, uid: str, twist: str) -> bool:
    """Save or change a vote. False if it can't count."""
    if not is_open(ed) or twist not in ed["vote"]["options"]:
        return False
    ed["vote"]["votes"][uid] = twist
    if uid not in ed["voters"]:
        ed["voters"].append(uid)
    return True


def tally(ed: dict) -> dict:
    out = {k: 0 for k in ed["vote"]["options"]}
    for uid, twist in ed["vote"]["votes"].items():
        out[twist] += weight(ed, uid)
    return out


def resolve(ed: dict, rng):
    """Close the vote for the show that is starting: (twist, points) or (None, 0) when there was none.
    A tie, or a vote nobody joined, is settled at random."""
    ed["twist"] = None
    vote = ed.get("vote")
    if not vote or vote["for"] != ed["broadcasts_done"] + 1:
        return None, 0
    points = tally(ed)
    top = max(points.values())
    ed["twist"] = rng.choice([k for k, n in points.items() if n == top])
    ed["twists_used"].append(ed["twist"])
    ed["vote"] = None
    return ed["twist"], top
