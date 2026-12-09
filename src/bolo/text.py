"""Text normalization shared by matching and display."""

from __future__ import annotations

import unicodedata

# Romanian has two forms of ș/ț (comma below and the older cedilla); both fold to s/t.
_EXTRA = str.maketrans({"ı": "i", "ł": "l", "ø": "o", "ß": "ss"})


def fold(text: str) -> str:
    """Lowercase, strip diacritics and collapse whitespace: 'Zahăr  Tos' -> 'zahar tos'."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().translate(_EXTRA))
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())
