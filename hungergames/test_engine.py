"""Pure-logic tests for hungergames.engine (no discord, no redbot)."""
import random
from datetime import date, datetime

import pytest

from hungergames import content, engine
from hungergames.constants import HOME_TZ, ITEMS, PARACHUTES_PER_DAY

POOL = content.load_events()
CIPHERS = content.load_ciphers()


def make_edition(n, seed, *, items=True):
    rng = random.Random(seed)
    ed = engine.new_edition(1, engine.test_schedule(0), test=True, channel_id=1, rng=rng)
    for i in range(n):
        t = engine.new_tribute(f"T{i}", "drafted")
        t["stats"] = {k: rng.randint(0, 100) for k in ("agility", "strength", "endurance", "intellect", "charisma")}
        t["strategy"] = rng.choice(["hunt", "hide", "forage"])
        if items and rng.random() < 0.3:
            t["inventory"]["consumables"] += rng.sample(["water", "bread", "stew", "serum", "burn_cream", "med_kit"], 2)
        if items and rng.random() < 0.2:
            t["inventory"]["gear"].append(rng.choice(["weapon", "armor", "survival_kit"]))
        ed["roster"][str(i)] = t
    return ed, rng


# ---------------------------------------------------------------- pacing


def test_pacing_over_1000_seeded_runs():
    """Never fewer than 2 alive before Saturday, exactly one victor after the finale, 2-3 into the finale
    almost always, for every roster size from 4 to 12."""
    into_finale = []
    for seed in range(1000):
        ed, rng = make_edition(4 + seed % 9, seed)
        for _ in range(4):
            engine.run_broadcast(ed, POOL, rng)
            assert len(engine.alive_ids(ed)) >= 2, seed
        into_finale.append(len(engine.alive_ids(ed)))
        queue = engine.run_broadcast(ed, POOL, rng)
        assert len(engine.alive_ids(ed)) == 1, seed
        assert ed["victor"] == engine.alive_ids(ed)[0]
        assert queue[-1] == {"t": "victor", "uid": ed["victor"]}
    share = sum(1 for n in into_finale if n in (2, 3)) / len(into_finale)
    assert share >= 0.9


def test_no_early_finish_even_with_a_tiny_roster():
    for seed in range(200):
        ed, rng = make_edition(4, seed)
        for _ in range(4):
            engine.run_broadcast(ed, POOL, rng)
            assert ed["victor"] is None
            assert len(engine.alive_ids(ed)) >= 2


def test_rendered_lines_never_leak_placeholders_or_markers():
    for seed in range(150):
        ed, rng = make_edition(12, seed)
        for _ in range(5):
            for item in engine.run_broadcast(ed, POOL, rng):
                if item["t"] == "line":
                    assert "{" not in item["text"] and "(Elimination" not in item["text"], item["text"]


def test_no_template_repeats_within_an_edition():
    ed, rng = make_edition(12, 7)
    seen = []
    for _ in range(5):
        before = set(ed["used"])
        engine.run_broadcast(ed, POOL, rng)
        seen += sorted(set(ed["used"]) - before)
    assert len(seen) == len(set(seen))


def test_kill_credit_and_deaths_are_consistent():
    for seed in range(100):
        ed, rng = make_edition(10, seed)
        for _ in range(5):
            engine.run_broadcast(ed, POOL, rng)
        dead = [t for t in ed["roster"].values() if not t["alive"]]
        assert len(dead) == 9
        credited = sum(len(t["death"]["by"]) for t in dead)
        assert sum(t["kills"] for t in ed["roster"].values()) == credited


def test_allies_dont_kill_each_other_while_more_than_four_live():
    for seed in range(200):
        ed, rng = make_edition(12, seed, items=False)
        ids = list(ed["roster"])
        ed["alliances"] = [ids[0:3], ids[3:6]]
        engine.run_broadcast(ed, POOL, rng)   # the bloodbath leaves 12 * (65-75%) alive: always > 4
        for t in ed["roster"].values():
            if t["death"] and t["death"]["by"]:
                victim = [u for u, x in ed["roster"].items() if x is t][0]
                group = next((g for g in ([ids[0:3], ids[3:6]]) if victim in g), [])
                assert not set(t["death"]["by"]) & (set(group) - {victim}), seed


# ---------------------------------------------------------------- soft cap


@pytest.mark.parametrize("raw,expected", [(10, 15), (40, 40), (60, 60), (70, 65), (80, 70), (100, 75), (112, 78), (400, 90)])
def test_soft_cap_points(raw, expected):
    assert engine.soft_cap(raw) == pytest.approx(expected)


def test_soft_cap_never_decreases():
    values = [engine.soft_cap(r / 2) for r in range(0, 600)]
    assert all(b >= a for a, b in zip(values, values[1:]))


def test_best_realistic_stack_stays_under_80():
    ed, rng = make_edition(2, 1, items=False)
    t = ed["roster"]["0"]
    t["stats"]["endurance"] = 100
    t["strategy"] = "hunt"
    t["inventory"]["gear"] = ["survival_kit", "armor"]
    t["inventory"]["consumables"] = ["bread"]
    arena = engine.Arena(ed, POOL, rng)
    chance = arena.survival_chance("0", "endurance")
    assert 75 <= chance <= 80
    assert t["inventory"]["consumables"] == []   # bread is used up by the check


# ---------------------------------------------------------------- consumables


def test_matching_consumable_saves_and_is_used_up():
    ed, rng = make_edition(3, 2, items=False)
    ed["roster"]["0"]["inventory"]["consumables"] = ["burn_cream", "med_kit"]
    arena = engine.Arena(ed, POOL, rng)
    assert arena.try_save("0", "fire") is True
    assert ed["roster"]["0"]["inventory"]["consumables"] == ["med_kit"]   # the specific item first, the Med Kit kept


def test_med_kit_saves_about_70_percent():
    saved = 0
    for seed in range(2000):
        ed, rng = make_edition(2, seed, items=False)
        ed["roster"]["0"]["inventory"]["consumables"] = ["med_kit"]
        saved += engine.Arena(ed, POOL, random.Random(seed)).try_save("0", "combat")
    assert 0.65 < saved / 2000 < 0.75


SAVED_MARKERS = ("sponsors come through at the last second", "a silver parachute changes everything")


def test_a_saved_fight_is_narrated_once():
    """A Med Kit save in a fight used to post its own item line AND the generic "sponsors come through"
    line, so the same rescue showed twice (and the item line could be about a different hazard)."""
    saves = 0
    for seed in range(300):
        ed, rng = make_edition(6, seed, items=False)
        for t in ed["roster"].values():
            t["inventory"]["consumables"] = ["med_kit"]
        arena = engine.Arena(ed, POOL, random.Random(seed))
        arena.combat(engine.alive_ids(ed), "day", 2)
        saved = [ln for ln in arena.lines if any(m in ln.get("text", "") for m in SAVED_MARKERS)]
        if saved:
            saves += 1
            assert len(arena.lines) == 1, [ln.get("text") for ln in arena.lines]
    assert saves > 20


def test_a_saved_betrayal_is_narrated_once():
    saves = 0
    for seed in range(600):
        ed, rng = make_edition(6, seed, items=False)
        ed["alliances"] = [["0", "1", "2"]]
        for t in ed["roster"].values():
            t["inventory"]["consumables"] = ["med_kit"]
        arena = engine.Arena(ed, POOL, random.Random(seed))
        arena.betrayal(engine.alive_ids(ed), "day", 1)
        saved = [ln for ln in arena.lines if any(m in ln.get("text", "") for m in SAVED_MARKERS)]
        if saved:
            saves += 1
            assert len(arena.lines) == 1, [ln.get("text") for ln in arena.lines]
    assert saves > 5


def test_unused_consumables_become_a_finale_bonus():
    ed, rng = make_edition(3, 3, items=False)
    for i in range(1, 3):
        ed["roster"][str(i)]["alive"] = i == 1
    ed["roster"]["0"]["inventory"]["consumables"] = ["water", "serum"]
    ed["broadcasts_done"] = 4
    queue = engine.run_broadcast(ed, POOL, rng)
    assert ed["roster"]["0"]["inventory"]["consumables"] == []
    assert any("+20 in the Finale" in q.get("text", "") for q in queue)


# ---------------------------------------------------------------- shop


def _shop_ed():
    ed, _ = make_edition(4, 4, items=False)
    return ed


def test_one_item_per_sponsor_per_tribute_but_any_number_of_tributes():
    ed = _shop_ed()
    assert engine.purchase_error(ed, "99", "0", "water", "d1") is None
    engine.apply_purchase(ed, "99", "0", "water", 1500, "d1", 0)
    assert "already sent" in engine.purchase_error(ed, "99", "0", "bread", "d2")
    for t in ("1", "2", "3"):
        assert engine.purchase_error(ed, "99", t, "bread", "d1") is None
        engine.apply_purchase(ed, "99", t, "bread", 2500, "d1", 0)


def test_three_parachutes_per_tribute_per_day():
    ed = _shop_ed()
    for i in range(PARACHUTES_PER_DAY):
        engine.apply_purchase(ed, str(100 + i), "0", "water", 1500, "d1", 0)
    assert "parachutes today" in engine.purchase_error(ed, "200", "0", "bread", "d1")
    assert engine.purchase_error(ed, "200", "0", "bread", "d2") is None


def test_no_duplicate_gear_no_self_sponsor_no_dead_tribute():
    ed = _shop_ed()
    engine.apply_purchase(ed, "50", "1", "weapon", 100000, "d1", 0)
    assert "already has" in engine.purchase_error(ed, "51", "1", "weapon", "d1")
    assert "yourself" in engine.purchase_error(ed, "2", "2", "water", "d1")
    ed["roster"]["3"]["alive"] = False
    assert "no longer" in engine.purchase_error(ed, "50", "3", "water", "d1")


def test_prices_follow_the_day():
    tue = datetime(2026, 12, 1, 13, 0, tzinfo=HOME_TZ).timestamp()
    sat = datetime(2026, 12, 5, 13, 0, tzinfo=HOME_TZ).timestamp()
    assert engine.unit_price(1500, tue) == 1500
    assert engine.unit_price(1500, sat) == 2300   # 2250 rounds to the nearest 100
    assert engine.unit_price(100000, sat, test=True) == 100000


def test_shop_only_between_scores_and_finale_and_not_during_a_broadcast():
    ed = _shop_ed()
    names = [s for s, _ in ed["schedule"]]
    ed["step"] = names.index("scores")
    assert not engine.shop_open(ed)
    ed["step"] = names.index("scores") + 1
    assert engine.shop_open(ed)
    ed["broadcast"] = {"queue": [{"t": "line", "text": "x"}], "pos": 0}
    assert not engine.shop_open(ed)
    ed["broadcast"] = None
    ed["step"] = len(names)
    assert not engine.shop_open(ed)


def test_prize_floor_and_mint_cap():
    assert engine.prize(450000, 0.15, 10000) == (67500, 0)
    assert engine.prize(20000, 0.15, 10000) == (10000, 7000)
    assert engine.prize(0, 0.15, 10000) == (10000, 10000)


# ---------------------------------------------------------------- training


def test_training_score_scale():
    assert engine.training_score(0) == 1
    assert engine.training_score(400) == 12
    assert engine.training_score(200) == 6
    assert engine.training_score(-50) == 1


def test_scoring_speed_is_relative_and_missing_scores_zero():
    roster = {
        "a": engine.new_tribute("A", "volunteer"),
        "b": engine.new_tribute("B", "volunteer"),
        "c": engine.new_tribute("C", "volunteer"),
    }
    roster["a"]["challenges"]["agility"] = {"acc": 70, "time": 10, "finished": True}
    roster["b"]["challenges"]["agility"] = {"acc": 70, "time": 20, "finished": True}
    roster["c"]["challenges"]["agility"] = {"acc": 40, "time": 45, "finished": False}
    engine.score_challenges(roster)
    assert roster["a"]["stats"]["agility"] == 100
    assert roster["b"]["stats"]["agility"] == 85
    assert roster["c"]["stats"]["agility"] == 40
    assert roster["a"]["stats"]["strength"] == 0
    assert roster["a"]["score"] == engine.training_score(100)


def test_accuracy_formulas():
    assert engine.agility_accuracy(0) == 70 and engine.agility_accuracy(7) == 0
    assert engine.strength_accuracy(8) == 70 and engine.strength_accuracy(4) == 35
    assert engine.endurance_accuracy(12) == 70 and engine.endurance_accuracy(2) == 0
    assert engine.intellect_accuracy(3, 0) == 70 and engine.intellect_accuracy(0, 2) == pytest.approx(70 / 3)


def test_charisma_relative_to_most_cheered():
    assert engine.charisma_scores({"a": [1, 2, 3, 4], "b": [1, 2]}, ["a", "b", "c"]) == {"a": 100, "b": 50, "c": 0}
    assert engine.charisma_scores({}, ["a", "b"]) == {"a": 50, "b": 50}


def test_cipher_answers_normalize():
    p = {"answers": ["map"]}
    assert engine.check_answer(p, "A MAP") and engine.check_answer(p, "map.") and engine.check_answer(p, "the map")
    assert engine.check_answer({"answers": ["TRACKER JACKER"]}, "trackerjacker")
    assert not engine.check_answer(p, "") and not engine.check_answer(p, "mop")


def test_puzzles_are_distinct_within_an_edition():
    rng = random.Random(5)
    used = []
    for _ in range(12):
        ps = engine.pick_puzzles(CIPHERS, rng, used)
        assert len({p["id"] for p in ps}) == 3
        used += [p["id"] for p in ps]
    assert len(used) == len(set(used))


def test_scrambles_and_codes_decode_to_the_answer():
    rng = random.Random(1)
    for word in CIPHERS["words"]:
        s = engine.make_puzzle("scramble", word, rng)
        assert sorted(s["prompt"].replace(" ", "").replace("/", "")) == sorted(word.replace(" ", ""))
        c = engine.make_puzzle("caesar", word, rng)
        shift = int(c["kind"].split("back by ")[1])
        assert engine.caesar(c["prompt"], -shift) == word


# ---------------------------------------------------------------- schedule and draft


def test_schedule_is_dst_safe():
    for sunday in (date(2026, 3, 8), date(2026, 11, 1), date(2026, 11, 22)):   # both DST switch days and a normal week
        sched = engine.week_schedule(sunday)
        for step, ts in sched:
            local = datetime.fromtimestamp(ts, HOME_TZ)
            assert (local.hour, local.minute) in ((10, 0), (21, 0), (23, 59), (8, 0), (12, 0), (19, 0)), (step, local)
        assert datetime.fromtimestamp(sched[0][1], HOME_TZ).date() == sunday


def test_next_reaping_skips_a_week_after_the_second_reaping():
    sun = date(2026, 11, 22)
    sched = engine.week_schedule(sun)
    before = engine.step_ts(sched, "second_reaping") - 60
    after = engine.step_ts(sched, "second_reaping") + 60
    assert engine.next_reaping(before)[0] == sun
    assert engine.next_reaping(after)[0] == date(2026, 11, 29)
    saturday = datetime(2026, 11, 21, 12, 0, tzinfo=HOME_TZ).timestamp()
    assert engine.next_reaping(saturday)[0] == sun


def test_draft_pool_rules():
    people = [
        {"uid": 1, "messages": 50}, {"uid": 2, "messages": 5}, {"uid": 3, "messages": 50, "lurker": True},
        {"uid": 4, "messages": 50, "opt_out": True}, {"uid": 5, "messages": 50, "bot": True},
        {"uid": 6, "messages": 80}, {"uid": 7, "messages": 90},
    ]
    pool = engine.draft_pool(people, {"7": {}}, min_messages=20, last_tributes=[6], withdrawn=[])
    assert pool == {"1": 50}


def test_draw_weighting_has_diminishing_returns():
    rng = random.Random(3)
    wins = {"big": 0, "small": 0}
    for _ in range(4000):
        wins[engine.weighted_draw({"big": 10000, "small": 25}, 1, rng)[0]] += 1
    # sqrt(200)=14.1 vs sqrt(25)=5: about 74% / 26%, nowhere near 400:1
    assert 0.68 < wins["big"] / 4000 < 0.80


def test_draw_never_repeats():
    rng = random.Random(4)
    out = engine.weighted_draw({str(i): 30 + i for i in range(10)}, 4, rng)
    assert len(out) == len(set(out)) == 4


def test_withdrawal_seat_goes_to_first_pending_requester():
    ed, _ = make_edition(4, 1, items=False)
    ed["swap_requests"]["0"] = {"volunteers": ["50", "51"], "message_id": 1}
    assert engine.seat_for_withdrawal(ed, "0") == "50"
    assert engine.seat_for_withdrawal(ed, "1") is None


def test_ordinals():
    assert [engine.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st", "111th"]


def test_event_pool_shape():
    for t in POOL["templates"]:
        for key in ("id", "text", "phases", "size", "killers", "victims", "type", "tags"):
            assert key in t, t
        assert "(Elimination" not in t["text"]
        if t["type"] == "combat":
            assert t["killers"] and t["victims"]
        if t["type"] == "hazard" and t["victims"]:
            assert not t["killers"] and t.get("hazard")
    assert len(POOL["templates"]) >= 300
    assert len(CIPHERS["words"]) * 2 + len(CIPHERS["riddles"]) >= 60
    assert all(k in ITEMS for k in ("water", "med_kit", "weapon"))


# ---------------------------------------------------------------- structured broadcast lines


def test_lines_know_who_they_are_about_and_what_kind_of_event_they_are():
    seen_kinds = set()
    for seed in range(60):
        ed, rng = make_edition(12, seed)
        for _ in range(4):
            queue = engine.run_broadcast(ed, POOL, rng)
            for item in queue:
                if item["t"] != "line":
                    continue
                assert item["kind"] in ("calm", "death", "save", "boost", "gift", "find", "victor")
                assert all(u in ed["roster"] for u in item["uids"])
                seen_kinds.add(item["kind"])
    assert {"calm", "death", "save", "gift"} <= seen_kinds


def test_every_death_line_is_marked_and_names_the_dead():
    for seed in range(40):
        ed, rng = make_edition(12, seed)
        before = set(engine.alive_ids(ed))
        queue = engine.run_broadcast(ed, POOL, rng)
        died = before - set(engine.alive_ids(ed))
        marked = {u for i in queue if i["t"] == "line" and i["kind"] == "death" for u in i["uids"]}
        assert died <= marked, seed


def test_headers_carry_a_scene_and_gifts_sit_under_the_first_header():
    for seed in range(60):
        ed, rng = make_edition(12, seed)
        for n in range(1, 5):
            queue = engine.run_broadcast(ed, POOL, rng)
            heads = [i for i in queue if i["t"] == "header"]
            assert heads and all(h["scene"] for h in heads), (seed, n)
            gift_pos = [k for k, i in enumerate(queue) if i["t"] == "line" and i["kind"] == "gift"]
            first_head = next(k for k, i in enumerate(queue) if i["t"] == "header")
            assert all(k > first_head for k in gift_pos), (seed, n)


# ---------------------------------------------------------------- pacing, sponsor credit, progress, recap


def test_line_gap_makes_a_broadcast_last_about_the_target_whatever_its_length():
    for n_lines in (4, 8, 15, 25):
        queue = [{"t": "header"}] + [{"t": "line"}] * n_lines + [{"t": "fallen"}]
        gap = engine.line_gap(queue, 1800)
        total = (n_lines - 1) * gap + 2 * 30            # the line gaps plus the header and cannon hand-offs
        assert gap >= 45
        assert 1800 * 0.85 <= total <= 1800 * 1.1 or gap in (45, 360), (n_lines, gap, total)
    quiet = [{"t": "header"}] + [{"t": "line"}] * 3 + [{"t": "victor"}]
    assert engine.line_gap(quiet, 1800) == 360          # a short Finale stops at the cap, it is never stretched
    assert engine.line_gap([{"t": "line"}], 1800) == 360


def _arena_with_sponsored(item="burn_cream", sponsor="99"):
    ed, rng = make_edition(4, 1, items=False)
    ed["roster"]["0"]["inventory"]["consumables"] += [item, item]
    ed["ledger"].append({"sponsor": sponsor, "tribute": "0", "item": item, "price": 1500, "day": "d", "ts": 0})
    return ed, engine.Arena(ed, POOL, rng)


def test_a_sponsored_item_credits_its_sponsor_once_and_free_copies_do_not():
    ed, arena = _arena_with_sponsored()
    assert arena.try_save("0", "fire")                   # the sponsored copy goes first; the save line names them
    assert arena.lines[-1]["kind"] == "save" and arena.lines[-1]["credit"] == "99"
    assert ed["ledger"][0]["used"] is True
    assert arena.try_save("0", "fire")                   # the second copy is free: no credit this time
    assert arena.lines[-1]["kind"] == "save" and "credit" not in arena.lines[-1]


def test_credit_never_leaks_onto_an_unrelated_line():
    ed, arena = _arena_with_sponsored()
    arena.consume("0", "burn_cream")
    arena.say("**T1** wanders about.", ["1"])             # not a boost or a save
    arena.say("**T1** is saved.", ["1"], "save")
    assert all("credit" not in line for line in arena.lines)


def test_credit_shows_in_the_card_and_progress_bar_counts_broadcasts():
    from hungergames import embeds
    line = {"t": "line", "text": "**T0** is saved.", "kind": "save", "uids": ["0"], "credit": "99"}
    assert "from <@99>" in embeds.scene_line(line)
    assert "from <@" not in embeds.scene_line({"t": "line", "text": "x", "kind": "save", "uids": ["0"]})
    assert embeds.progress_text(2) == "Broadcast 2 of 4  ▰▰▱▱▱"
    assert embeds.progress_text(5).startswith("The Finale") and embeds.progress_text(0) == ""
    ed, rng = make_edition(12, 3)
    queue = engine.run_broadcast(ed, POOL, rng)
    assert all(h["bn"] == 1 for h in queue if h["t"] == "header")


def test_recap_counts_cannons_kills_and_names_an_underdog():
    ed, rng = make_edition(12, 5)
    for _ in range(5):
        engine.run_broadcast(ed, POOL, rng)
    r = engine.recap(ed)
    assert r["tributes"] == 12 and r["cannons"] == 11
    assert r["kills"] == sum(t["kills"] for t in ed["roster"].values())
    night, n = r["deadliest"]
    assert 1 <= night <= 5 and n >= 1
    assert r["underdog"] is None or ed["roster"][r["underdog"]]["score"] < sorted(
        t["score"] for t in ed["roster"].values())[6]


# ---------------------------------------------------------------- finale awards

def _awards_edition(scores=((("A"), 3), ("B", 9), ("C", 6), ("D", 4))):
    ed = engine.new_edition(1, engine.test_schedule(0), test=True, channel_id=1, rng=random.Random(1))
    for i, (name, score) in enumerate(scores):
        t = engine.new_tribute(name, "drafted")
        t["score"] = score
        ed["roster"][str(i)] = t
    return ed


def _fall(ed, uid, broadcast, seq=0, parachutes=0):
    t = ed["roster"][uid]
    t["alive"], t["parachutes"] = False, parachutes
    t["death"] = {"broadcast": broadcast, "by": [], "phase": "night"}
    if seq:
        t["death"]["seq"] = seq


def _row(sponsor, tribute, price=100):
    return {"sponsor": sponsor, "tribute": tribute, "item": "water", "price": price,
            "day": "2026-11-24", "ts": 0.0, "used": False}


def test_top_of_the_class_is_the_best_training_score():
    assert engine.awards(_awards_edition())["top_class"] == ("1", 9)
    assert "top_class" not in engine.awards(_awards_edition(scores=(("A", 0), ("B", 0))))


def test_money_pit_is_the_fallen_tribute_with_the_most_parachutes():
    ed = _awards_edition()
    ed["roster"]["1"]["parachutes"] = 9                         # still alive: not a money pit
    _fall(ed, "2", 2, parachutes=4)
    _fall(ed, "3", 3, parachutes=2)
    assert engine.awards(ed)["money_pit"] == ("2", 4)
    quiet = _awards_edition()
    _fall(quiet, "2", 2)
    assert "money_pit" not in engine.awards(quiet)


def test_spread_the_love_counts_different_tributes_backed_not_coins():
    ed = _awards_edition()
    ed["ledger"] = [_row("900", "0"), _row("900", "1"), _row("900", "2"), _row("901", "0", 5000)]
    a = engine.awards(ed)
    assert a["spread"] == ("900", 3) and a["top_patron"] == ("901", 5000)
    lone = _awards_edition()
    lone["ledger"] = [_row("900", "0"), _row("901", "1")]
    assert "spread" not in engine.awards(lone)                  # backing one tribute is not spreading anything


def test_loudest_fan_is_the_spectator_who_cheered_the_most_tributes():
    ed = _awards_edition()
    ed["cheers"] = {"0": ["900", "901"], "1": ["900"]}
    assert engine.awards(ed)["loudest_fan"] == ("900", 2)
    ed["cheers"] = {"0": ["900"]}
    assert "loudest_fan" not in engine.awards(ed)


def test_runner_up_is_the_last_to_fall_and_seq_breaks_a_same_night_tie():
    ed = _awards_edition()
    _fall(ed, "0", 2, seq=1)
    _fall(ed, "2", 5, seq=3)
    _fall(ed, "3", 5, seq=2)
    assert engine.awards(ed)["runner_up"] == ("2", 5)           # same broadcast: the later cannon
    assert "runner_up" not in engine.awards(_awards_edition())


def test_pacifist_only_when_the_victor_never_killed():
    ed = _awards_edition()
    ed["victor"] = "1"
    assert engine.awards(ed)["pacifist"] == ("1", 0)
    ed["roster"]["1"]["kills"] = 1
    assert "pacifist" not in engine.awards(ed)
    ed["victor"] = None
    assert "pacifist" not in engine.awards(ed)


def test_every_death_gets_a_unique_seq_and_awards_never_crash():
    for seed in range(60):
        ed, rng = make_edition(10, seed)
        for _ in range(5):
            engine.run_broadcast(ed, POOL, rng)
        dead = [t for t in ed["roster"].values() if not t["alive"]]
        assert sorted(t["death"]["seq"] for t in dead) == list(range(1, len(dead) + 1))
        a = engine.awards(ed)
        assert not ed["roster"][a["runner_up"][0]]["alive"]


def participation_edition():
    ed = engine.new_edition(4, engine.test_schedule(0), test=False, channel_id=1, rng=random.Random(3))
    ed["roster"] = {str(i): engine.new_tribute(str(i), "volunteer" if i < 3 else "drafted")
                    for i in range(1, 6)}
    ed["roster"]["fake"] = engine.new_tribute("fake", "drafted", fake=True)
    ed["roster"]["1"]["challenges"] = {k: {"finished": True, "acc": 30} for k in engine.CHALLENGES}
    ed["roster"]["1"]["interview"] = {"a": "hello"}
    ed["roster"]["2"]["challenges"] = {"strength": {"started": 1}}
    ed["roster"]["3"]["challenges"] = {"agility": {"finished": False, "acc": 12}}
    ed["roster"]["4"]["tag"] = False
    ed["cheers"] = {"1": ["3", "6"], "2": ["6"]}
    ed["swap_used"] = ["2", "7"]
    ed["pressers"] = ["5", "8"]  # legacy prompt opens or withdrawals
    for who, target, price in [("6", "1", 500), ("6", "2", 250), ("1", "2", 250)]:
        engine.apply_purchase(ed, who, target, "water", price, "2026-12-16", 1)
    return ed


def test_participation_distinct_actions_ignore_passive_drafts_and_legacy_clicks():
    ed = participation_edition()
    report = engine.edition_report(ed)
    assert report["unique_members"] == 6  # 1, 2, 3, 4, 6, 7
    assert report["cheer_voters"] == 2
    assert report["sponsors"] == 2 and report["top_spend"] == 750
    assert report["multi_sponsors"] == 1
    assert report["returning"] is None and report["returning_sponsors"] is None


def test_participation_training_separates_attempts_timeouts_and_full_completion():
    ed = participation_edition()
    r = engine.edition_report(ed)
    assert r["challenges_done"]["agility"] == r["challenges_done"]["strength"] == 1
    assert r["training"]["volunteer"] == {"seats": 2, "started": 2, "complete": 1}
    assert r["training"]["drafted"] == {"seats": 3, "started": 1, "complete": 0}
    ed["roster"]["1"]["interview"] = None
    assert engine.edition_report(ed)["training"]["volunteer"]["complete"] == 0


def test_participation_empty_baseline_is_different_from_missing_history():
    ed = participation_edition()
    ed["ledger"] = []
    r = engine.edition_report(ed, {"edition": 3, "members": [], "sponsors": []})
    assert r["returning"] == r["returning_sponsors"] == 0 and r["top_spend"] is None
    for n in (2, 4):
        assert engine.edition_report(ed, {"edition": n, "members": ["1"], "sponsors": []})["returning"] is None
