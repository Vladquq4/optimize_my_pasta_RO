"""Text output for `bolo plan`."""

from __future__ import annotations

from datetime import datetime

from bolo.optimizer.engine import Plan, Result
from bolo.optimizer.planner import PlanReport


def _plan_lines(title: str, plan: Plan, items: bool, same_as: str | None) -> list[str]:
    head = (
        f"{title:9} {plan.money:7.2f} lei  (groceries {plan.groceries:.2f} + fuel "
        f"{plan.fuel:.2f})  {plan.minutes:5.1f} min  ({plan.drive_min:.0f} driving, "
        f"{plan.shop_min:.0f} in stores)  {plan.km:.1f} km  back {plan.back:%H:%M}"
    )
    if same_as:
        return [head, f"          same plan as {same_as}"]
    lines = [head]
    for stop in plan.stops:
        s = stop.store
        lines.append(
            f"  {stop.arrive:%H:%M}  {s.name}  [{s.chain_id}, {s.format}, id {s.id}]  "
            f"{len(stop.offers)} item{'s' if len(stop.offers) != 1 else ''}, "
            f"{stop.groceries:.2f} lei"
        )
        if items:
            for o in stop.offers:
                lines.append(f"           {o.item_id:15} {o.cost:6.2f}  {o.describe()}")
    return lines


def format_result(
    result: Result,
    report: PlanReport,
    *,
    label: str,
    depart: datetime,
    value_of_time: float,
    items: bool = True,
    front: bool = False,
) -> str:
    out = [
        f"Plans from {label}, leaving {depart:%a %d %b %Y %H:%M}; time valued at "
        f"{value_of_time:.2f} lei/min ({value_of_time * 60:.0f} lei/hour).",
        f"{report.stores_in_radius} stores in range, {report.stores_with_prices} with prices, "
        f"{report.candidates} after pruning. Fuel {report.fuel_price:.2f} lei/L "
        f"({report.fuel_source}).",
    ]
    if report.skipped_items:
        out.append(f"Not buying (pantry): {', '.join(report.skipped_items)}.")
    if result.missing:
        out.append(f"WARNING: no store nearby sells: {', '.join(result.missing)}. Plans skip them.")
    if result.cheapest is None:
        out.append("\nNo plan found: no store set covers the list while open. Try another time.")
        return "\n".join(out)

    shown: dict[tuple, str] = {}
    for title, plan in (
        ("CHEAPEST", result.cheapest),
        ("FASTEST", result.fastest),
        ("BALANCED", result.balanced),
    ):
        key = tuple((s.store.id, s.arrive) for s in plan.stops)
        out.append("")
        out.extend(_plan_lines(title, plan, items, shown.get(key)))
        shown.setdefault(key, title.capitalize())

    saving = result.fastest.money - result.cheapest.money
    extra = result.cheapest.minutes - result.fastest.minutes
    if extra > 0.5:
        out.append(
            f"\nThe cheapest plan saves {saving:.2f} lei over the fastest and takes "
            f"{extra:.0f} min longer: {saving / extra * 60:.0f} lei per extra hour."
        )
    if front:
        out.append(f"\nPareto front: {len(result.front)} plans no other plan beats on both")
        for p in result.front:
            out.append(
                f"  {p.money:7.2f} lei  {p.minutes:5.1f} min  "
                + " -> ".join(f"{s.store.name} ({len(s.offers)})" for s in p.stops)
            )
    if report.unknown_hours:
        out.append(f"\nNote: opening hours unknown (assumed open) for {len(report.unknown_hours)} "
                   "stores.")  # fmt: skip
    out.append(f"\nComputed in {report.seconds.get('total', 0):.2f} s.")
    return "\n".join(out)
