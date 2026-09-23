"""Tests for round numbering, including finals."""
import pytest

from nrltip.rounds import round_from_title, round_name, round_short


@pytest.mark.parametrize("title, expected", [
    ("Round 1", 1),
    ("Round 27", 27),
    ("Finals Week 1", 28),
    ("Finals Week 2", 29),
    ("Finals Week 3", 30),
    ("Grand Final", 31),
    ("", None),
    (None, None),
    ("Pre-Season Challenge", None),
])
def test_round_from_title(title, expected):
    assert round_from_title(title) == expected


def test_labels():
    assert (round_name(5), round_short(5)) == ("Round 5", "R5")
    assert (round_name(30), round_short(30)) == ("Preliminary Finals", "PF")
    assert (round_name(31), round_short(31)) == ("Grand Final", "GF")
