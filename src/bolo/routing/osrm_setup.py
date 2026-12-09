"""`bolo osrm setup|start|stop|status`: a local OSRM router in Docker.

OSRM computes driving times from OpenStreetMap data on your own machine: no
account, no request limits, and your coordinates never leave the laptop. Setup
downloads the Geofabrik extract for Romania (~350 MB), prepares it for the car
profile (10-20 minutes, ~3-4 GB on disk), then runs the router as a container
that restarts with Docker. It listens on 127.0.0.1 only.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx

from bolo.config import PROJECT_ROOT

log = logging.getLogger(__name__)

IMAGE = "ghcr.io/project-osrm/osrm-backend:v6.0.0"
CONTAINER = "bolo-osrm"
DATA_DIR = PROJECT_ROOT / "data" / "osrm"
GEOFABRIK = "https://download.geofabrik.de"


class OsrmSetupError(RuntimeError):
    pass


def _docker(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    if shutil.which("docker") is None:
        raise OsrmSetupError("docker is not installed or not on PATH")
    try:
        return subprocess.run(["docker", *args], check=check, text=True, capture_output=capture)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise OsrmSetupError(f"docker {args[0]} failed: {detail or exc}") from exc


def docker_running() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, text=True)
    return result.returncode == 0


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def download_extract(region: str, say: Callable[[str], None]) -> Path:
    """Download (or reuse) the region's .osm.pbf and check its MD5."""
    name = region.rsplit("/", 1)[-1]
    pbf = DATA_DIR / f"{name}-latest.osm.pbf"
    url = f"{GEOFABRIK}/{region}-latest.osm.pbf"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    expected = httpx.get(url + ".md5", timeout=30, follow_redirects=True).text.split()[0]
    if pbf.exists() and _md5(pbf) == expected:
        say(f"map extract up to date: {pbf.name}")
        return pbf
    say(f"downloading {url}")
    tmp = pbf.with_suffix(".part")
    with httpx.stream("GET", url, timeout=120, follow_redirects=True) as r:
        r.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    if _md5(tmp) != expected:
        tmp.unlink()
        raise OsrmSetupError("downloaded extract failed its MD5 check; try again")
    tmp.replace(pbf)
    return pbf


def _mount() -> str:
    return f"{DATA_DIR.resolve().as_posix()}:/data"


def prepare(pbf: Path, say: Callable[[str], None], *, force: bool = False) -> Path:
    """Run osrm-extract, -partition and -customize (the MLD pipeline) on the extract."""
    base = pbf.name.removesuffix(".osm.pbf")
    osrm = DATA_DIR / f"{base}.osrm"
    done_marker = DATA_DIR / f"{base}.osrm.mldgr"
    if done_marker.exists() and not force and done_marker.stat().st_mtime > pbf.stat().st_mtime:
        say("routing data already prepared")
        return osrm
    _docker("pull", IMAGE)
    steps = [
        ("osrm-extract", "-p", "/opt/car.lua", f"/data/{pbf.name}"),
        ("osrm-partition", f"/data/{base}.osrm"),
        ("osrm-customize", f"/data/{base}.osrm"),
    ]
    for step in steps:
        say(f"{step[0]} (this can take several minutes)")
        _docker("run", "--rm", "-v", _mount(), IMAGE, *step)
    return osrm


def start(osrm: Path, port: int = 5000) -> None:
    """(Re)start the router container on 127.0.0.1:port."""
    _docker("rm", "-f", CONTAINER, check=False, capture=True)
    _docker(
        "run", "-d", "--name", CONTAINER, "--restart", "unless-stopped",
        "-p", f"127.0.0.1:{port}:5000", "-v", _mount(), IMAGE,
        "osrm-routed", "--algorithm", "mld", "--max-table-size", "1000", f"/data/{osrm.name}",
        capture=True,
    )  # fmt: skip


def stop() -> None:
    _docker("rm", "-f", CONTAINER, check=False, capture=True)


def container_state() -> str | None:
    """'running', 'exited', ... or None when the container doesn't exist."""
    if not docker_running():
        return None
    r = _docker("inspect", "-f", "{{.State.Status}}", CONTAINER, check=False, capture=True)
    return r.stdout.strip() if r.returncode == 0 else None


def prepared_file() -> Path | None:
    found = sorted(DATA_DIR.glob("*.osrm.mldgr"))
    return found[0].with_suffix("") if found else None


def setup(region: str, port: int, say: Callable[[str], None], *, force: bool = False) -> None:
    if not docker_running():
        raise OsrmSetupError("Docker is not running. Start Docker Desktop and try again.")
    pbf = download_extract(region, say)
    osrm = prepare(pbf, say, force=force)
    say(f"starting container {CONTAINER} on 127.0.0.1:{port}")
    start(osrm, port)
