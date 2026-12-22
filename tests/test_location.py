import pytest

from harvester.location import Loc, classify_one, split_locations


@pytest.mark.parametrize("loc,expected", [
    ("Toronto, ON, Canada", Loc.CANADA),
    ("Toronto, ON", Loc.CANADA),
    ("Toronto", Loc.CANADA),
    ("Toronto, CA", Loc.CANADA),                 # CA as country code next to a Canadian city
    ("Montréal, QC", Loc.CANADA),
    ("Kanata, Ontario", Loc.CANADA),
    ("Waterloo, ON, Canada", Loc.CANADA),        # kept; the sheet tags Waterloo itself
    ("Kitchener, ON", Loc.CANADA),
    ("Ottawa", Loc.CANADA),
    ("CAN-ON-Toronto", Loc.CANADA),
    ("London, ON", Loc.CANADA),
    ("Remote in Canada", Loc.REMOTE_CANADA),
    ("Remote - Canada", Loc.REMOTE_CANADA),
    ("Remote - North America", Loc.REMOTE_NA),
    ("Santa Clara, CA", Loc.US),
    ("San Francisco, California, United States", Loc.US),
    ("New York, NY", Loc.US),
    ("US-CA-Santa Clara", Loc.US),
    ("Waterloo, IA", Loc.US),
    ("Remote in USA", Loc.REMOTE_US),
    ("Remote", Loc.REMOTE_ANY),
    ("Remote in UK", Loc.OTHER),
    ("London, England, United Kingdom", Loc.OTHER),
    ("Switzerland, Zurich", Loc.OTHER),
    ("London", Loc.UNKNOWN),
    ("3 Locations", Loc.UNKNOWN),
    ("", Loc.UNKNOWN),
])
def test_classify(loc, expected):
    assert classify_one(loc) == expected


def test_split_locations():
    assert split_locations("Austin, Texas, United States; Toronto, Ontario, Canada") == [
        "Austin, Texas, United States", "Toronto, Ontario, Canada"]
    assert split_locations(["A", "A", "B"]) == ["A", "B"]
    assert split_locations(None) == []


@pytest.mark.parametrize("loc,expected", [
    ("Amsterdam, NL", Loc.OTHER),
    ("Rotterdam, NL", Loc.OTHER),
    ("Lima, PE", Loc.OTHER),
    ("St. John's, NL", Loc.CANADA),
    ("Charlottetown, PE", Loc.CANADA),
    ("New Brunswick, NJ", Loc.US),
    ("Toronto, Ontario", Loc.CANADA),
    ("Remote - US or Canada", Loc.REMOTE_CANADA),
    ("Halifax, NS", Loc.CANADA),
])
def test_classify_ambiguous_codes(loc, expected):
    assert classify_one(loc) == expected
