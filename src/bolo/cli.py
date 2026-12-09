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

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
