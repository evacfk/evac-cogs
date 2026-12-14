"""Name matching for "Who's that?": forgiving about spelling, strict about guessing several names at once.

A guess wins when, after folding, it equals one of the card's answers or is a close misspelling of one:
- the full name in either order ("Satoru Gojou" or "Gojou Satoru"),
- any single part of the name of 3+ letters ("Gojo", "Satoru"),
- with romaji long vowels folded ("Gojou" = "Gojo", "Yuuji" = "Yuji"), accents, case and punctuation ignored,
- and a short lead-in dropped ("it's gojo", "is it gojo?").
A guess that lists several names doesn't match, so nobody can win by naming everyone at once.

No discord imports.
"""
import difflib
import re
import unicodedata
from typing import Iterable, Set

FUZZY_RATIO = 0.8      # close-enough misspelling, for answers of FUZZY_MIN_LEN letters or more
FUZZY_MIN_LEN = 5
MIN_PART_LEN = 3
_LEAD_INS = ("is it ", "its ", "it s ", "thats ", "that s ", "i think its ", "i think ", "maybe ")
_ROMAJI = (("ou", "o"), ("uu", "u"), ("oo", "o"), ("aa", "a"), ("ii", "i"), ("ee", "e"))


def fold(text: str) -> str:
    """Lowercase, no accents, letters and digits only, single spaces, romaji long vowels shortened."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    text = re.sub(r"[^\w\s]|_", " ", text)
    text = " ".join(text.split())
    for long, short in _ROMAJI:
        text = text.replace(long, short)
    return text


def answers(name: str) -> Set[str]:
    """Every accepted (folded) answer for a card name. Bracketed notes like "(Child)" are dropped."""
    base = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name or "")
    full = fold(base)
    if not full:
        return set()
    parts = full.split()
    out = {full, " ".join(reversed(parts))}
    out.update(p for p in parts if len(p) >= MIN_PART_LEN)
    return out


def clean_guess(text: str) -> str:
    guess = fold(text)
    for lead in _LEAD_INS:
        if guess.startswith(lead):
            guess = guess[len(lead):]
            break
    return guess.strip()


def is_match(guess: str, accepted: Iterable[str]) -> bool:
    guess = clean_guess(guess)
    if not guess:
        return False
    for ans in accepted:
        if guess == ans:
            return True
        if len(ans) >= FUZZY_MIN_LEN and difflib.SequenceMatcher(None, guess, ans).ratio() >= FUZZY_RATIO:
            return True
    return False
