import pytest

from bolo.text import fold


@pytest.mark.parametrize(
    ("raw", "folded"),
    [
        ("Zahăr  Tos", "zahar tos"),
        ("ȚELINĂ rădăcină", "telina radacina"),
        ("Ţelină (cedilla)", "telina (cedilla)"),  # old cedilla form of ț
        ("Pătrunjel  verde ", "patrunjel verde"),
        ("cimbrișor", "cimbrisor"),
        ("ÎNGHEȚATĂ", "inghetata"),
    ],
)
def test_fold(raw: str, folded: str) -> None:
    assert fold(raw) == folded
