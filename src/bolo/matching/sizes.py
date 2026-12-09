"""Package sizes parsed from product names.

The price service has no reliable size or unit field, so the size is read from
names like "Pulpa Rosii 400g", "Vin Rosu Sec 0,75l", "Bl750ml", "3x250g",
"4*125g" or "Morcovi Vrac".
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from bolo.text import fold

# value -> (base unit, factor to base)
_UNITS = {
    "kg": ("g", 1000.0),
    "kgr": ("g", 1000.0),
    "g": ("g", 1.0),
    "gr": ("g", 1.0),
    "grame": ("g", 1.0),
    "l": ("ml", 1000.0),
    "ltr": ("ml", 1000.0),
    "litri": ("ml", 1000.0),
    "cl": ("ml", 10.0),
    "ml": ("ml", 1.0),
    "buc": ("buc", 1.0),
}
_UNIT_ALT = "|".join(sorted(_UNITS, key=len, reverse=True))
_SIZE = re.compile(
    rf"(?:(?P<count>\d{{1,2}})\s*[x*]\s*)?"
    rf"(?<!\d)(?<!\d[.,])(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>{_UNIT_ALT})(?![a-z])"
)
_LOOSE = re.compile(r"\bvrac\b|\+/-|(?:/|\bper\s+|\bla\s+)kg\b|(?<![\d.,\s])\s+kg$|^kg\b")
_LOOSE_UNITS = {"kg", "k", "kgr", "kilogram"}


@dataclass(frozen=True)
class PackSize:
    """A package size in base units: grams, millilitres or pieces."""

    total: float  # count x each
    unit: str  # "g", "ml" or "buc"
    count: int = 1

    def to(self, unit: str) -> float | None:
        """This size in g, kg, ml, l or buc; None when the dimension differs."""
        if unit in ("g", "kg") and self.unit == "g":
            return self.total / (1000.0 if unit == "kg" else 1.0)
        if unit in ("ml", "l") and self.unit == "ml":
            return self.total / (1000.0 if unit == "l" else 1.0)
        if unit == "buc" and self.unit == "buc":
            return self.total
        return None

    def __str__(self) -> str:
        each = self.total / self.count
        if self.unit == "g":
            text = f"{each / 1000:g} kg" if each >= 1000 else f"{each:g} g"
        elif self.unit == "ml":
            text = f"{each / 1000:g} l" if each >= 1000 else f"{each:g} ml"
        else:
            text = f"{each:g} buc"
        return f"{self.count} x {text}" if self.count > 1 else text


def parse_size(name: str) -> PackSize | None:
    """The package size in a product name, or None. The last size in the name wins."""
    matches = list(_SIZE.finditer(fold(name)))
    if not matches:
        return None
    m = matches[-1]
    base, factor = _UNITS[m["unit"]]
    value = float(m["value"].replace(",", ".")) * factor
    count = int(m["count"]) if m["count"] else 1
    if value <= 0 or count <= 0:
        return None
    return PackSize(total=value * count, unit=base, count=count)


_PER_KG = PackSize(total=1000.0, unit="g")


def size_from_units(store_units: Iterable[str | None]) -> PackSize | None:
    """A package size some chains (Lidl) report in the unit field: "750ml", "100g".

    Exactly 1 kg is not a size: on produce it marks a price per kg (see is_loose).
    """
    for unit in store_units:
        size = parse_size(unit) if unit else None
        if size is not None and size != _PER_KG:
            return size
    return None


def is_loose(name: str, store_units: Iterable[str | None] = ()) -> bool:
    """True when the product is sold by weight (priced per kg), not as a package."""
    folded = fold(name)
    if _LOOSE.search(folded):
        return True
    if "legatura" in folded:  # "Pret/Legatura": priced per bunch
        return False
    if parse_size(name) is None:
        units = [u for u in store_units if u]
        folded_units = {fold(u).rstrip(".") for u in units}
        if folded_units and folded_units <= _LOOSE_UNITS:
            return True
        # Lidl: a bare name with unit "1kg" is a price per kg.
        return any(parse_size(u) == _PER_KG for u in units) and size_from_units(units) is None
    return False
