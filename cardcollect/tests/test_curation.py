from collections import Counter

from cardcollect import curation
from cardcollect.models import Card


def test_review_filters_interest_and_seasons_and_previews_pack_and_set_sizes():
    cards = [Card(i, f"Card {i}", "Series", "common", "") for i in range(1, 7)]
    cards += [Card(7, "Seasonal", "Series", "common", "", limited_until="2027-01-01"),
              Card(8, "Last rare", "Other", "rare", ""),
              Card(9, "Already retired", "Other", "common", "", retired=True)]
    report = curation.review_report(cards, Counter({1: 4}), Counter({2: 1}), Counter({3: 1}), limit=2)
    assert "Card 4" in report and "Card 5" in report
    for name in ("Card 1", "Card 2", "Card 3", "Card 6", "Seasonal", "Last rare", "Already retired"):
        assert name not in report
    assert "Common: 7 → 5" in report
    assert "Series: 7 → 5" in report
    assert all(not card.retired for card in cards[:8])


def test_review_needs_a_collector_activity_signal():
    cards = [Card(i, f"Card {i}", "", "common", "") for i in (1, 2)]
    assert "No current collector activity" in curation.review_report(cards, Counter(), Counter(), Counter())
