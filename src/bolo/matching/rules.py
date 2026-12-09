"""Judge a catalog product against a recipe variant's matching rules.

Word lists match whole words after folding (no diacritics, lower case), so
"sec" does not match "secret". A trailing * matches a word prefix:
"conserv*" matches "conserva" and "conservat". Multi-word phrases work too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache

from bolo.config import Pricing, Variant
from bolo.matching.sizes import PackSize, is_loose, parse_size, size_from_units
from bolo.text import fold


@lru_cache(maxsize=4096)
def _word_pattern(term: str) -> re.Pattern[str]:
    if not any(ch.isalnum() for ch in term):  # symbols such as "&" match anywhere
        return re.compile(re.escape(term))
    prefix = term.endswith("*")
    body = re.escape(fold(term.rstrip("*")))
    body = body.replace(r"\ ", r"\s+")
    tail = "" if prefix else r"(?![a-z0-9])"
    return re.compile(rf"(?<![a-z0-9]){body}{tail}")


def has_word(text: str, term: str) -> bool:
    return _word_pattern(term).search(fold(text)) is not None


def first_word(text: str, terms: Iterable[str]) -> str | None:
    return next((t for t in terms if has_word(text, t)), None)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)  # why it failed, or caveats
    size: PackSize | None = None
    loose: bool = False
    # Failed on words or category: the wrong product, not just the wrong size or form.
    hard_fail: bool = False


def evaluate(
    name: str,
    variant: Variant,
    *,
    category_path: Iterable[str] = (),
    store_units: Iterable[str | None] = (),
) -> Verdict:
    """Does this product fit the variant? Failing reasons are listed in order found."""
    fails: list[str] = []
    notes: list[str] = []
    store_units = list(store_units)
    size = parse_size(name)
    if size is None and (size := size_from_units(store_units)) is not None:
        notes.append(f"size {size} from the store's unit field")
    loose = is_loose(name, store_units)

    if variant.include_any and first_word(name, variant.include_any) is None:
        fails.append(f"missing one of: {', '.join(variant.include_any)}")
    if (hit := first_word(name, variant.exclude)) is not None:
        fails.append(f"excluded word: {hit}")

    path = [fold(c) for c in category_path]
    if variant.categories:
        if not path:
            notes.append("no category in the catalog")
        elif not any(fold(c) in path for c in variant.categories):
            fails.append(f"category {' < '.join(category_path)} not in {list(variant.categories)}")
    hard_fail = bool(fails)

    if variant.pricing is Pricing.LOOSE:
        if size is not None and not loose:
            fails.append(f"packaged ({size}), variant is loose")
        elif not loose:
            notes.append("not clearly sold by weight")
    elif variant.pricing is Pricing.PACK and loose:
        fails.append("sold by weight, variant is packaged")

    if variant.size is not None and not loose:
        if size is None:
            notes.append("no size in the name")
        else:
            amount = size.to(variant.size.unit)
            if amount is None and {size.unit, variant.size.unit} <= {"g", "kg", "ml", "l"}:
                # Food sold by volume (tomatoes in ml): 1 ml ~ 1 g is close enough.
                as_other = PackSize(size.total, "g" if size.unit == "ml" else "ml", size.count)
                amount = as_other.to(variant.size.unit)
                notes.append(f"{size} read as {as_other}")
            if amount is None:
                fails.append(f"size {size} is not measured in {variant.size.unit}")
            elif not (variant.size.min <= amount <= variant.size.max):
                fails.append(
                    f"size {size} outside {variant.size.min:g}-{variant.size.max:g} "
                    f"{variant.size.unit}"
                )

    return Verdict(
        ok=not fails,
        reasons=tuple(fails or notes),
        size=size,
        loose=loose,
        hard_fail=hard_fail,
    )
