"""Tests for quantity: figures with units, found in text and normalised for comparison."""

import pytest

import quantity


@pytest.mark.parametrize(
    ("text", "value", "dim"),
    [
        ("20 g", 20.0, "mass"),
        ("20g", 20.0, "mass"),
        ("1,5 kg", 1500.0, "mass"),
        ("15 Gramm", 15.0, "mass"),
        ("2 Tonnen", 2e6, "mass"),
        ("1 mSv", 1e-3, "dose"),
        ("20 Millisievert", 0.02, "dose"),
        ("3 MBq", 3e6, "activity"),
        ("1 E+4 Bq", 1e4, "activity"),
        ("1 E\u20111 Bq", 0.1, "activity"),  # a non-breaking hyphen, as in legal tables
        ("2.000 kg", 2e6, "mass"),
        ("15 g/300 kg", 15 / 300_000, "mass/mass"),
        ("15 Gramm pro 100 Kilogramm", 15 / 100_000, "mass/mass"),
        ("10 Bq/g", 10.0, "activity/mass"),
        ("1 mSv je Jahr", 1e-3 / 8766, "dose/time"),
        ("5 µSv/h", 5e-6, "dose/time"),
    ],
)
def test_parse_normalises_value_and_dimension(text, value, dim):
    q = quantity.parse(text)
    assert q is not None
    assert q.value == pytest.approx(value)
    assert q.dim == dim


def test_parse_reads_the_one_figure_of_a_phrase():
    # A model copies a limit with its context ("1 Millisievert im Kalenderjahr"): the
    # phrase still holds exactly one figure.
    q = quantity.parse("1 Millisievert im Kalenderjahr")
    assert q is not None
    assert (q.value, q.dim, q.text) == (1e-3, "dose", "1 Millisievert")


@pytest.mark.parametrize("text", ["§ 5", "Abs. 1", "15", "ten grams", "20 g and 30 g", ""])
def test_parse_rejects_anything_but_one_quantity(text):
    assert quantity.parse(text) is None


def test_find_lists_every_quantity_with_its_wording():
    found = quantity.find("Mehr als 15 Gramm oder 15 Gramm pro 100 Kilogramm nach § 2 Abs. 3.")
    assert [(q.text, q.dim) for q in found] == [
        ("15 Gramm", "mass"),
        ("15 Gramm pro 100 Kilogramm", "mass/mass"),
    ]


def test_find_ignores_numbers_without_a_unit():
    assert quantity.find("§ 12 a, Anlage 4 Tabelle 1, Nr. 3") == []


def test_find_does_not_take_a_unit_out_of_a_word():
    assert quantity.find("5 gute Gründe, 3 Mitglieder") == []
