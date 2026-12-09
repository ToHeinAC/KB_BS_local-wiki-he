"""Figures with units in text, normalised so that code can compare them (pure).

`find` lists every quantity in a text with its wording; `parse` reads a string that is
exactly one quantity. A value is normalised to one base unit per dimension (gram, Bq,
Sv, m³, metre, hour), and a ratio ("15 g/300 kg", "15 Gramm pro 100 Kilogramm") to the
quotient of its two sides, so "15 g/300 kg" and "5 g pro 100 kg" are equal. Numbers
without a unit are no quantity: a § or a table number never reads as a figure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_MASS = {
    "µg": 1e-6, "ug": 1e-6, "mg": 1e-3, "g": 1.0, "kg": 1e3, "t": 1e6,
    "Mikrogramm": 1e-6, "Milligramm": 1e-3, "Gramm": 1.0, "Kilogramm": 1e3,
    "Tonne": 1e6, "Tonnen": 1e6, "gram": 1.0, "grams": 1.0, "kilogram": 1e3,
    "kilograms": 1e3, "milligram": 1e-3, "milligrams": 1e-3,
}  # fmt: skip
_ACTIVITY = {
    "Bq": 1.0, "kBq": 1e3, "MBq": 1e6, "GBq": 1e9, "TBq": 1e12, "Becquerel": 1.0,
    "Kilobecquerel": 1e3, "Megabecquerel": 1e6, "Gigabecquerel": 1e9,
}  # fmt: skip
_DOSE = {
    "µSv": 1e-6, "uSv": 1e-6, "mSv": 1e-3, "Sv": 1.0,
    "Mikrosievert": 1e-6, "Millisievert": 1e-3, "Sievert": 1.0,
}  # fmt: skip
_TIME = {
    "s": 1 / 3600, "min": 1 / 60, "h": 1.0, "Stunde": 1.0, "Stunden": 1.0,
    "Tag": 24.0, "Tage": 24.0, "Tagen": 24.0, "Jahr": 8766.0, "Jahre": 8766.0,
    "Jahren": 8766.0, "year": 8766.0, "years": 8766.0,
}  # fmt: skip
_VOLUME = {"ml": 1e-6, "l": 1e-3, "L": 1e-3, "Liter": 1e-3, "m³": 1.0, "m3": 1.0}
_LENGTH = {"mm": 1e-3, "cm": 1e-2, "m": 1.0, "km": 1e3, "Meter": 1.0}
_RATIO = {"%": 1e-2, "Prozent": 1e-2}

UNITS: dict[str, tuple[str, float]] = {
    unit: (dim, factor)
    for dim, table in (
        ("mass", _MASS),
        ("activity", _ACTIVITY),
        ("dose", _DOSE),
        ("time", _TIME),
        ("volume", _VOLUME),
        ("length", _LENGTH),
        ("ratio", _RATIO),
    )
    for unit, factor in table.items()
}

# A number: German thousands dots ("2.000"), a decimal comma or point, an exponent
# written "1 E+4" as in legal tables. No sign: "10-20 g" is a range, not -20 g.
_NUM = r"(?:\d{1,3}(?:\.\d{3})+(?![\d,]|\.\d)|\d+(?:[.,]\d+)?)(?:\s?[Ee]\s?[-+]?\d+)?"
_UNIT = "|".join(re.escape(u) for u in sorted(UNITS, key=len, reverse=True))
_END = r"(?![A-Za-zÄÖÜäöüßµ\d])"
_QTY_RE = re.compile(
    rf"(?<![\w.,])(?P<n1>{_NUM})\s?(?P<u1>{_UNIT}){_END}"
    rf"(?:\s*(?:/|\bpro\b|\bje\b|\bper\b)\s*(?:(?P<n2>{_NUM})\s?)?(?P<u2>{_UNIT}){_END})?"
)
_DASHES = {cp: "-" for cp in (0x2010, 0x2011, 0x2013, 0x2212)}  # hyphens, en dash, minus


@dataclass(frozen=True)
class Quantity:
    value: float  # in the dimension's base unit (a ratio: the quotient of both sides)
    dim: str  # "mass", "dose/time", "mass/mass", …
    text: str  # the wording as found


def _number(raw: str) -> float:
    mant, _, exp = re.sub(r"\s", "", raw).replace("e", "E").partition("E")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", mant):
        mant = mant.replace(".", "")
    value = float(mant.replace(",", "."))
    return value * 10 ** int(exp) if exp else value


def _quantity(m: re.Match[str], text: str) -> Quantity:
    dim, factor = UNITS[m["u1"]]
    value = _number(m["n1"]) * factor
    if m["u2"]:
        dim2, factor2 = UNITS[m["u2"]]
        value /= (_number(m["n2"]) if m["n2"] else 1.0) * factor2
        dim = f"{dim}/{dim2}"
    return Quantity(value, dim, text[m.start() : m.end()])


def find(text: str) -> list[Quantity]:
    """Every quantity in `text`, in order, with its wording."""
    return [_quantity(m, text) for m in _QTY_RE.finditer(text.translate(_DASHES))]


def parse(text: str) -> Quantity | None:
    """The one quantity in `text` ("1 Millisievert im Kalenderjahr" reads as 1 mSv); None
    when it holds none or several."""
    found = find(text)
    return found[0] if len(found) == 1 else None


def dims(text: str) -> set[str]:
    """The dimensions of the quantities in `text`."""
    return {q.dim for q in find(text)}
