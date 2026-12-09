"""Command-line entry point: `bolo <command>`."""

from __future__ import annotations

import argparse
import logging
import sys

from bolo.config import GeoPoint, Settings, load_config, load_recipe


def _cmd_config(args: argparse.Namespace) -> int:
    cfg = load_config()
    recipe = load_recipe(args.recipe)
    settings = Settings()
    print(f"Default start: {cfg.start.label} ({cfg.start.lat}, {cfg.start.lon})")
    print(f"Search: {cfg.search.radius_km} km radius, max {cfg.search.max_stops} stops")
    print(f"Chains enabled: {', '.join(c.name for c in cfg.enabled_chains)}")
    print(f"Recipe '{recipe.name}': {len(recipe.items)} items")
    for item in recipe.items:
        variants = ", ".join(v.id for v in item.enabled_variants)
        print(f"  - {item.label}  [{variants}]")
    print(f"ORS API key: {'set' if settings.ors_api_key else 'missing (needed in Phase 4)'}")
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    from bolo.sources.http import FetchError, PoliteClient, SourceBlockedError
    from bolo.sources.probe import format_report, run_probe

    cfg = load_config()
    at = GeoPoint.parse(args.at) if args.at else cfg.start
    mon = cfg.sources.monitorul
    try:
        with PoliteClient(
            max_requests_per_second=mon.max_requests_per_second,
            timeout_s=mon.timeout_s,
            max_retries=mon.max_retries,
        ) as http:
            report = run_probe(
                cfg,
                http,
                at=at,
                uat_name=args.uat,
                product_term=args.term,
                buffer_m=args.buffer,
                log=lambda msg: print(f"  ... {msg}", file=sys.stderr),
            )
    except (SourceBlockedError, FetchError) as exc:
        print(f"probe failed: {exc}", file=sys.stderr)
        return 2
    print(format_report(cfg, report, at, args.buffer))
    return 0


def _monitorul_http():
    from bolo.sources.http import PoliteClient

    mon = load_config().sources.monitorul
    return PoliteClient(
        max_requests_per_second=mon.max_requests_per_second,
        timeout_s=mon.timeout_s,
        max_retries=mon.max_retries,
    )


def _cmd_match(args: argparse.Namespace) -> int:
    from bolo.matching.candidates import (
        CANDIDATES_PATH,
        build_candidates,
        load_candidates,
        rejudge,
        save_candidates,
    )
    from bolo.sources.http import FetchError, SourceBlockedError
    from bolo.sources.monitorul import MonitorulClient

    cfg = load_config()
    recipe = load_recipe(args.recipe)
    at = GeoPoint.parse(args.at) if args.at else cfg.start
    label = "custom point" if args.at else cfg.start.label
    if args.rejudge:
        if not CANDIDATES_PATH.exists():
            print("No saved candidates. Run: uv run bolo match", file=sys.stderr)
            return 1
        cs = rejudge(load_candidates(), recipe)
        return _print_match_summary(recipe, cs, save_candidates(cs))
    try:
        with _monitorul_http() as http:
            client = MonitorulClient(cfg.sources.monitorul, http)
            cs = build_candidates(
                cfg,
                recipe,
                client,
                at=at,
                start_label=label,
                log=lambda msg: print(f"  ... {msg}", file=sys.stderr),
            )
    except (SourceBlockedError, FetchError) as exc:
        print(f"match failed: {exc}", file=sys.stderr)
        return 2
    return _print_match_summary(recipe, cs, save_candidates(cs))


def _print_match_summary(recipe, cs, path) -> int:
    print(f"\n{'item':16}{'found':>7}{'proposed':>10}{'proposed, sold nearby':>23}")
    for item in recipe.items:
        cands = cs.for_item(item.id)
        proposed = [c for c in cands if c.proposed]
        nearby = [c for c in proposed if c.offers]
        print(f"{item.id:16}{len(cands):>7}{len(proposed):>10}{len(nearby):>23}")
    print(f"\nSaved to {path}. Next: uv run bolo review")
    return 0


def _cmd_coverage(args: argparse.Namespace) -> int:
    from bolo.matching.candidates import CANDIDATES_PATH, load_candidates
    from bolo.matching.decisions import coverage, format_coverage, load_decisions

    if not CANDIDATES_PATH.exists():
        print("No candidates yet. Run: uv run bolo match", file=sys.stderr)
        return 1
    recipe = load_recipe(args.recipe)
    cs = load_candidates()
    table = coverage(recipe, cs, load_decisions())
    print(format_coverage(recipe, cs, table))
    return 0 if all(c.state != "pending" for row in table.values() for c in row.values()) else 3


def _cmd_review(args: argparse.Namespace) -> int:
    from bolo.matching.candidates import CANDIDATES_PATH, load_candidates
    from bolo.matching.review import serve

    if not CANDIDATES_PATH.exists():
        print("No candidates yet. Run: uv run bolo match", file=sys.stderr)
        return 1
    try:
        serve(
            load_recipe(args.recipe),
            load_candidates(),
            port=args.port,
            open_browser=not args.no_browser,
        )
    except OSError as exc:
        print(
            f"Could not start the review page on port {args.port}: {exc}. "
            "Try another one with --port.",
            file=sys.stderr,
        )
        return 2
    return 0


def _setup_collect_logging(quiet: bool) -> None:
    """Log to logs/collect.log (rotating) and, unless quiet, to the terminal."""
    from logging.handlers import RotatingFileHandler

    from bolo.config import PROJECT_ROOT

    logs = PROJECT_ROOT / "logs"
    logs.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    for handler in list(root.handlers):  # replace the default console handler
        root.removeHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request URLs in logs
    file_handler = RotatingFileHandler(
        logs / "collect.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    if not quiet and sys.stderr is not None:  # pythonw has no console
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("  ... %(message)s"))
        root.addHandler(console)


def _cmd_collect(args: argparse.Namespace) -> int:
    from bolo.collector import collect, collect_with_retries
    from bolo.db import connect, db_path
    from bolo.matching.decisions import Status, load_decisions
    from bolo.sources.http import FetchError, SourceBlockedError
    from bolo.sources.monitorul import MonitorulClient

    _setup_collect_logging(args.quiet)
    log = logging.getLogger("bolo.collect")
    cfg = load_config()
    approved = [d for d in load_decisions().values() if d.status is Status.APPROVED]
    if not approved:
        log.error("no approved products in data/matches.csv; run bolo match and bolo review")
        return 1
    at = GeoPoint.parse(args.at) if args.at else cfg.start
    label = args.label or ("custom point" if args.at else cfg.start.label)
    conn = connect(db_path(cfg))

    def run():
        with _monitorul_http() as http:
            client = MonitorulClient(cfg.sources.monitorul, http)
            return collect(conn, cfg, client, approved, at=at, label=label, radius_km=args.radius)

    log.info("collecting %d approved products around %s", len(approved), label)
    try:
        stats = collect_with_retries(run, attempts=args.attempts, wait_s=args.retry_wait)
    except (SourceBlockedError, FetchError) as exc:
        log.error("collection failed after %d attempts: %s", args.attempts, exc)
        return 2
    finally:
        conn.close()
    log.info(
        "%s: %d stores, %d prices (%d new, %d stale), %d fuel prices, %d requests%s",
        stats.status,
        stats.stores,
        stats.prices_seen,
        stats.prices_new,
        stats.stale,
        stats.fuel_prices,
        stats.requests,
        f"; problems: {'; '.join(stats.errors + stats.capped)}"
        if stats.errors or stats.capped
        else "",
    )
    return 0 if stats.status != "failed" else 2


def _cmd_status(args: argparse.Namespace) -> int:
    from bolo.collector import status_report
    from bolo.db import connect, db_path

    conn = connect(db_path(load_config()))
    try:
        text, done = status_report(conn, days=args.days)
    finally:
        conn.close()
    print(text)
    return 0


def _cmd_schedule(args: argparse.Namespace) -> int:
    from bolo import schedule

    try:
        if args.action == "install":
            print(schedule.install(load_config().collector.times))
        elif args.action == "remove":
            print(schedule.remove())
        else:
            print(schedule.show())
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"schedule {args.action} failed: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bolo", description="Shopping-trip optimizer")
    sub = parser.add_subparsers(dest="command", required=True)

    p_config = sub.add_parser("config", help="validate and summarize the configuration")
    p_config.add_argument("--recipe", default="bolognese")
    p_config.set_defaults(func=_cmd_config)

    p_probe = sub.add_parser(
        "probe", help="query Monitorul Prețurilor around a point and save raw responses"
    )
    p_probe.add_argument(
        "--from", dest="at", metavar="LAT,LON", help="start point (default: config start)"
    )
    p_probe.add_argument("--uat", default="Timisoara", help="city/commune name to look up")
    p_probe.add_argument("--term", default="zahar", help="catalog search term for probe products")
    p_probe.add_argument("--buffer", type=int, default=3000, help="search radius in metres")
    p_probe.set_defaults(func=_cmd_probe)

    p_match = sub.add_parser("match", help="find candidate products for every recipe item")
    p_match.add_argument("--recipe", default="bolognese")
    p_match.add_argument(
        "--from", dest="at", metavar="LAT,LON", help="check offers near this point"
    )
    p_match.add_argument(
        "--rejudge",
        action="store_true",
        help="re-apply the recipe rules to saved candidates, offline (after tightening rules)",
    )
    p_match.set_defaults(func=_cmd_match)

    p_rev = sub.add_parser("review", help="open the product review page in your browser")
    p_rev.add_argument("--recipe", default="bolognese")
    p_rev.add_argument("--port", type=int, default=8765)
    p_rev.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    p_rev.set_defaults(func=_cmd_review)

    p_cov = sub.add_parser("coverage", help="which item/chain pairs still need review")
    p_cov.add_argument("--recipe", default="bolognese")
    p_cov.set_defaults(func=_cmd_coverage)

    p_col = sub.add_parser("collect", help="snapshot prices of all approved products")
    p_col.add_argument("--from", dest="at", metavar="LAT,LON", help="collect around this point")
    p_col.add_argument("--label", help="name for this area in the run log (never coordinates)")
    p_col.add_argument("--radius", type=float, help="radius in km (default: search.radius_km)")
    p_col.add_argument("--attempts", type=int, default=3, help="tries when a run fails")
    p_col.add_argument("--retry-wait", type=float, default=600, help="seconds between tries")
    p_col.add_argument("--quiet", action="store_true", help="log to logs/collect.log only")
    p_col.set_defaults(func=_cmd_collect)

    p_st = sub.add_parser("status", help="recent collection runs and database totals")
    p_st.add_argument("--days", type=int, default=14)
    p_st.set_defaults(func=_cmd_status)

    p_sch = sub.add_parser("schedule", help="run bolo collect automatically twice a day")
    p_sch.add_argument("action", choices=["install", "remove", "show"])
    p_sch.set_defaults(func=_cmd_schedule)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
