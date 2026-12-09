"""Review decisions in data/matches.csv (committed to git) and coverage checks.

One row per decision: a product approved or rejected for a recipe item.
Products without a row are undecided. Only approved rows are used for prices.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from bolo.config import PROJECT_ROOT, Recipe
from bolo.matching.candidates import CandidateSet

MATCHES_PATH = PROJECT_ROOT / "data" / "matches.csv"
FIELDS = ["recipe", "item_id", "variant_id", "product_id", "product_name", "status", "reviewed_at"]


class Status(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class Decision:
    recipe: str
    item_id: str
    variant_id: str
    product_id: str
    product_name: str
    status: Status
    reviewed_at: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.recipe, self.item_id, self.product_id)


def load_decisions(path: Path = MATCHES_PATH) -> dict[tuple[str, str, str], Decision]:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8", newline="") as f:
        rows = [Decision(**{**row, "status": Status(row["status"])}) for row in csv.DictReader(f)]
    return {d.key: d for d in rows}


def save_decisions(
    decisions: dict[tuple[str, str, str], Decision], path: Path = MATCHES_PATH
) -> None:
    """Write sorted, so git diffs between reviews stay small."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(decisions.values(), key=lambda d: (d.recipe, d.item_id, d.status, d.product_name))
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        for d in rows:
            writer.writerow({k: str(getattr(d, k)) for k in FIELDS})


def apply_changes(
    decisions: dict[tuple[str, str, str], Decision],
    recipe: str,
    changes: list[dict],
) -> dict[tuple[str, str, str], Decision]:
    """Apply review-page changes: status approved, rejected, or None to clear a decision."""
    now = datetime.now().isoformat(timespec="seconds")
    out = dict(decisions)
    for ch in changes:
        key = (recipe, ch["item_id"], ch["product_id"])
        status = ch.get("status")
        if status is None:
            out.pop(key, None)
            continue
        out[key] = Decision(
            recipe=recipe,
            item_id=ch["item_id"],
            variant_id=ch.get("variant_id") or "",
            product_id=ch["product_id"],
            product_name=ch.get("product_name", ""),
            status=Status(status),
            reviewed_at=now,
        )
    return out


# ------------------------------------------------------------------- coverage


@dataclass(frozen=True)
class CoverageCell:
    approved: int  # approved products this chain sells near the start
    proposed: int  # proposed (rules pass) products it sells, undecided or approved

    @property
    def state(self) -> str:
        if self.approved:
            return "ok"
        if self.proposed:
            return "pending"  # the chain sells something plausible, nothing approved yet
        return "none"  # nothing plausible on sale here


def coverage(
    recipe: Recipe, cs: CandidateSet, decisions: dict[tuple[str, str, str], Decision]
) -> dict[str, dict[str, CoverageCell]]:
    """item id -> chain id -> cell. 'Done' means no cell is 'pending'."""
    table: dict[str, dict[str, CoverageCell]] = {}
    for item in recipe.items:
        row = {}
        for chain_id in cs.chains:
            approved = proposed = 0
            for c in cs.for_item(item.id):
                if chain_id not in c.offers:
                    continue
                d = decisions.get((recipe.name, item.id, c.product_id))
                if d is not None and d.status is Status.APPROVED:
                    approved += 1
                elif c.proposed and d is None:
                    proposed += 1
            row[chain_id] = CoverageCell(approved, proposed + approved)
        table[item.id] = row
    return table


def format_coverage(
    recipe: Recipe, cs: CandidateSet, table: dict[str, dict[str, CoverageCell]]
) -> str:
    chain_ids = list(cs.chains)
    width = max(len(i.id) for i in recipe.items) + 2
    head = "item".ljust(width) + "".join(cs.chains[c][:10].ljust(11) for c in chain_ids)
    lines = [head, "-" * len(head)]
    symbol = {"ok": "ok", "pending": "REVIEW", "none": "-"}
    pending = 0
    for item in recipe.items:
        cells = []
        for c in chain_ids:
            cell = table[item.id][c]
            pending += cell.state == "pending"
            text = f"{symbol[cell.state]}" + (f" ({cell.approved})" if cell.approved else "")
            cells.append(text.ljust(11))
        lines.append(item.id.ljust(width) + "".join(cells))
    lines.append("")
    lines.append(
        "Done: every chain that sells an item has an approved product."
        if pending == 0
        else f"{pending} item/chain pairs still need a decision (REVIEW)."
    )
    lines.append("ok (n) = n approved products on sale nearby; - = nothing plausible on sale.")
    return "\n".join(lines)
