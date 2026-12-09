import pytest


@pytest.fixture(autouse=True)
def _no_local_osm_extract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never read the machine's OpenStreetMap extract (data/osrm/, hundreds of MB)."""
    monkeypatch.setattr("bolo.stores.import_extract_if_newer", lambda conn, cfg: None)
