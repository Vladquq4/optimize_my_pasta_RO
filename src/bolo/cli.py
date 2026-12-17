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
    print(f"Routing: {cfg.routing.provider}", end="")
    if cfg.routing.provider == "osrm":
        print(f" at {cfg.routing.osrm_url}")
    elif cfg.routing.provider == "ors":
        print(f" (API key {'set' if settings.ors_api_key else 'MISSING: set BOLO_ORS_API_KEY'})")
    else:
        print(" (straight-line estimate)")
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


def _parse_when(text: str | None):
    from datetime import datetime

    if not text:
        return datetime.now().replace(second=0, microsecond=0)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            parsed = datetime.combine(datetime.now().date(), parsed.time())
        return parsed
    raise SystemExit(f"bad time {text!r}: use 'YYYY-MM-DD HH:MM' or 'HH:MM'")


def _cmd_stores(args: argparse.Namespace) -> int:
    from bolo.db import connect, db_path
    from bolo.hours import HolidayCalendar
    from bolo.routing import Point, RoutingError, make_router
    from bolo.stores import enrich_stores, stores_near

    cfg = load_config()
    at = GeoPoint.parse(args.at) if args.at else cfg.start
    when = _parse_when(args.when)
    conn = connect(db_path(cfg))
    try:
        if args.download:
            from bolo.routing.osrm_setup import download_extract

            download_extract(cfg.opening_hours.osm_region, lambda m: print(f"  ... {m}"))
        if args.refresh or args.download:
            st = enrich_stores(conn, cfg)
            print(
                f"Updated {st.stores} stores: {st.osm_matched} matched to OpenStreetMap; "
                f"formats {dict(st.formats)}; hours from {dict(st.hours_sources)}.\n"
            )
        stores = stores_near(conn, cfg, at, args.radius or cfg.search.radius_km)
        if args.chain:
            stores = [s for s in stores if s.chain_id == args.chain]
        if not stores:
            print("No stores in the database around this point. Run: uv run bolo collect")
            return 1
        stores = stores[: args.limit] if args.limit else stores
        drive: list[float | None] = [None] * len(stores)
        if not args.no_drive:
            try:
                router = make_router(cfg, conn)
                m = router.matrix([Point(at.lat, at.lon)], [Point(s.lat, s.lon) for s in stores])
                drive = [None if d is None else d / 60 for d in m.durations_s[0]]
            except RoutingError as exc:
                print(f"(no drive times: {exc})\n", file=sys.stderr)
        cal = HolidayCalendar(cfg.opening_hours.special_days)
        print(f"{len(stores)} stores, open status at {when:%a %Y-%m-%d %H:%M}")
        print(
            f"{'id':>8}  {'chain':10} {'format':11} {'name':32} {'km':>4} {'drive':>5}  "
            f"{'open':4}  hours that day (source)"
        )
        for s, d in zip(stores, drive, strict=True):
            if s.hours is None:
                is_open, today = "?", "unknown"
            else:
                is_open = "yes" if s.hours.is_open(when, calendar=cal) else "no"
                today = s.hours.describe_day(when.date(), cal)
            print(
                f"{s.id[-8:]:>8}  {s.chain_id:10} {s.format:11} {s.name[:32]:32} "
                f"{s.distance_m / 1000:4.1f} {'' if d is None else f'{d:4.1f}m':>5}  "
                f"{is_open:4}  {today} ({s.hours_source})"
            )
            if args.why:
                print(f"{'':10}format: {s.format_source}")
    finally:
        conn.close()
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    from bolo.db import connect, db_path
    from bolo.routing import Point, RoutingError, make_router
    from bolo.routing.check import check_seeds, format_checks

    cfg = load_config()
    conn = connect(db_path(cfg))
    try:
        router = make_router(cfg, conn, args.provider)
        if args.action == "check":
            if not cfg.seed_stores:
                print("No seed_stores in config.local.yaml to check against.", file=sys.stderr)
                return 1
            text, ok = format_checks(
                check_seeds(cfg, router, cfg.start), args.tolerance, router.provider
            )
            print(text)
            return 0 if ok else 3
        a = GeoPoint.parse(args.at) if args.at else cfg.start
        if not args.to:
            print("route: give --to LAT,LON", file=sys.stderr)
            return 1
        b = GeoPoint.parse(args.to)
        dur, dist = router.route(Point(a.lat, a.lon), Point(b.lat, b.lon))
        if dur is None:
            print("No route found.")
            return 3
        print(f"{dur / 60:.1f} min, {dist / 1000:.2f} km ({router.provider})")
        return 0
    except RoutingError as exc:
        print(f"routing failed: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()


def _cmd_osrm(args: argparse.Namespace) -> int:
    from bolo.routing import osrm_setup as o

    say = lambda msg: print(f"  ... {msg}", flush=True)  # noqa: E731
    port = int(load_config().routing.osrm_url.rsplit(":", 1)[-1].strip("/") or 5000)
    try:
        if args.action == "setup":
            region = args.region or load_config().opening_hours.osm_region
            o.setup(region, port, say, force=args.force)
            print(f"OSRM is running on http://127.0.0.1:{port}. Check: uv run bolo route check")
        elif args.action == "start":
            prepared = o.prepared_file()
            if prepared is None:
                print("No prepared routing data. Run: uv run bolo osrm setup", file=sys.stderr)
                return 1
            o.start(prepared, port)
            print(f"started {o.CONTAINER} on 127.0.0.1:{port}")
        elif args.action == "stop":
            o.stop()
            print(f"stopped {o.CONTAINER}")
        else:
            state = o.container_state()
            prepared = o.prepared_file()
            print(f"Docker running:  {'yes' if o.docker_running() else 'no'}")
            print(f"Routing data:    {prepared.name if prepared else 'not prepared'}")
            print(f"Container:       {o.CONTAINER} {state or 'not created'}")
            return 0 if state == "running" else 3
    except o.OsrmSetupError as exc:
        print(f"osrm {args.action} failed: {exc}", file=sys.stderr)
        return 2
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    from bolo.db import connect, db_path
    from bolo.optimizer.planner import make_plans
    from bolo.optimizer.report import format_result
    from bolo.routing import RoutingError, make_router

    cfg = load_config()
    recipe = load_recipe(args.recipe)
    at = GeoPoint.parse(args.at) if args.at else cfg.start
    label = "custom point" if args.at else cfg.start.label
    depart = _parse_when(args.when)
    skip = [s.strip() for s in (args.skip or "").split(",") if s.strip()]
    known = {i.id for i in recipe.items}
    unknown = sorted(set(skip) - known)
    if unknown:
        print(f"unknown items {unknown}; recipe items: {sorted(known)}", file=sys.stderr)
        return 1
    vot = cfg.value_of_time_lei_per_min if args.vot is None else args.vot
    conn = connect(db_path(cfg))
    try:
        router = make_router(cfg, conn, args.provider)
        result, report = make_plans(
            conn, cfg, recipe, router, at=at, depart=depart, value_of_time=vot,
            max_stops=args.max_stops, radius_km=args.radius, skip=skip,
        )  # fmt: skip
    except RoutingError as exc:
        print(f"routing failed: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if report.stores_in_radius == 0:
        print("No stores in the database around this point. Run: uv run bolo collect --from ...")
        return 1
    print(
        format_result(
            result,
            report,
            label=label,
            depart=depart,
            value_of_time=vot,
            items=not args.brief,
            front=args.front,
        )  # fmt: skip
    )
    if args.milp and result.cheapest is not None:
        from bolo.optimizer.milp import verify

        size, checks = verify(report.problem, result.cheapest, result.fastest, result.balanced)
        print(
            f"\nMILP check (HiGHS): {size.variables} variables ({size.binaries} binary), "
            f"{size.constraints} constraints."
        )
        for c in checks:
            mv = "no answer" if c.milp is None else f"{c.milp:.2f}"
            print(
                f"  {c.name:9} search {c.search:8.2f}  MILP {mv:>9} {c.measure:10} "
                f"{'same' if c.agrees else 'DIFFERENT'}  ({c.seconds:.1f} s)"
            )
    return 0 if result.cheapest is not None else 3


def _cmd_gui(args: argparse.Namespace) -> int:
    from bolo.web.server import serve

    serve(load_config(), load_recipe(args.recipe), port=args.port, open_browser=not args.no_open)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows pipes default to cp1252: never crash on a store name with ă or ț.
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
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

    p_stores = sub.add_parser(
        "stores", help="stores near a point: format, opening hours, drive time"
    )
    p_stores.add_argument("--from", dest="at", metavar="LAT,LON", help="default: config start")
    p_stores.add_argument(
        "--at", dest="when", metavar="'YYYY-MM-DD HH:MM'", help="check open status at this time"
    )
    p_stores.add_argument("--radius", type=float, help="km (default: search.radius_km)")
    p_stores.add_argument("--chain", help="only this chain id, e.g. profi")
    p_stores.add_argument("--limit", type=int, default=30, help="show the nearest N (0 = all)")
    p_stores.add_argument("--no-drive", action="store_true", help="skip drive times")
    p_stores.add_argument("--why", action="store_true", help="show which rule set the format")
    p_stores.add_argument(
        "--refresh", action="store_true", help="re-decide formats and hours for all stores"
    )
    p_stores.add_argument(
        "--download",
        action="store_true",
        help="download a fresh OpenStreetMap extract first (~350 MB), then refresh",
    )
    p_stores.set_defaults(func=_cmd_stores)

    p_route = sub.add_parser("route", help="drive times: check against seed stores, or A to B")
    p_route.add_argument("action", choices=["check", "to"], help="check | to")
    p_route.add_argument("--from", dest="at", metavar="LAT,LON")
    p_route.add_argument("--to", metavar="LAT,LON")
    p_route.add_argument("--provider", choices=["osrm", "ors", "estimate"])
    p_route.add_argument("--tolerance", type=float, default=0.2)
    p_route.set_defaults(func=_cmd_route)

    p_osrm = sub.add_parser("osrm", help="your own OSRM router in Docker")
    p_osrm.add_argument("action", choices=["setup", "start", "stop", "status"])
    p_osrm.add_argument("--region", default=None, help="Geofabrik path (default: config)")
    p_osrm.add_argument("--force", action="store_true", help="re-prepare the routing data")
    p_osrm.set_defaults(func=_cmd_osrm)

    p_plan = sub.add_parser("plan", help="the cheapest, fastest and balanced shopping plans")
    p_plan.add_argument("--from", dest="at", metavar="LAT,LON", help="default: config start")
    p_plan.add_argument(
        "--at", dest="when", metavar="'YYYY-MM-DD HH:MM'", help="departure time (default: now)"
    )
    p_plan.add_argument(
        "--vot", type=float, help="value of time, lei per minute (default: config, 0.5)"
    )
    p_plan.add_argument("--max-stops", type=int, help="most stores per plan (default: 4)")
    p_plan.add_argument("--radius", type=float, help="km (default: search.radius_km)")
    p_plan.add_argument("--skip", metavar="ITEM,ITEM", help="items you already have")
    p_plan.add_argument("--provider", choices=["osrm", "ors", "estimate"])
    p_plan.add_argument("--recipe", default="bolognese")
    p_plan.add_argument("--brief", action="store_true", help="hide the item lines")
    p_plan.add_argument("--front", action="store_true", help="also list the Pareto front")
    p_plan.add_argument(
        "--milp", action="store_true", help="also solve the MILP model with HiGHS and compare"
    )
    p_plan.set_defaults(func=_cmd_plan)

    p_gui = sub.add_parser("gui", help="the planner in your browser: map, plans, Pareto front")
    p_gui.add_argument("--port", type=int, default=8766)
    p_gui.add_argument("--recipe", default="bolognese")
    p_gui.add_argument("--no-open", action="store_true", help="don't open the browser")
    p_gui.set_defaults(func=_cmd_gui)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
