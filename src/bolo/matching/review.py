"""`bolo review`: a local web page to approve or reject candidate products.

Serves review.html on 127.0.0.1 only (never the network) and writes every
decision to data/matches.csv as you click. Stop it with Ctrl+C.
"""

from __future__ import annotations

import json
import threading
import webbrowser
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bolo.config import Recipe
from bolo.matching.candidates import CandidateSet
from bolo.matching.decisions import (
    MATCHES_PATH,
    apply_changes,
    coverage,
    load_decisions,
    save_decisions,
)

PAGE = Path(__file__).with_name("review.html")


def _payload(recipe: Recipe, cs: CandidateSet, matches_path: Path) -> dict:
    decisions = load_decisions(matches_path)
    items = []
    for item in recipe.items:
        cands = []
        for c in cs.for_item(item.id):
            d = decisions.get((recipe.name, item.id, c.product_id))
            row = asdict(c)
            row["status"] = d.status.value if d else None
            row["min_price"] = c.min_price
            cands.append(row)
        items.append(
            {
                "id": item.id,
                "label": item.label,
                "manual_review": item.manual_review,
                "variants": [v.id for v in item.enabled_variants],
                "candidates": cands,
            }
        )
    table = coverage(recipe, cs, decisions)
    return {
        "recipe": recipe.label,
        "start_label": cs.start_label,
        "radius_km": cs.radius_km,
        "generated_at": cs.generated_at,
        "chains": cs.chains,
        "items": items,
        "coverage": {i: {ch: cell.state for ch, cell in row.items()} for i, row in table.items()},
    }


def make_handler(recipe: Recipe, cs: CandidateSet, matches_path: Path = MATCHES_PATH):
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: dict, status: int = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/data":
                with lock:
                    self._json(_payload(recipe, cs, matches_path))
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self) -> None:
            if self.path != "/api/save":
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                changes = json.loads(self.rfile.read(length))["changes"]
                with lock:
                    decisions = apply_changes(load_decisions(matches_path), recipe.name, changes)
                    save_decisions(decisions, matches_path)
                    table = coverage(recipe, cs, decisions)
                self._json(
                    {
                        "saved": len(changes),
                        "coverage": {
                            i: {ch: cell.state for ch, cell in row.items()}
                            for i, row in table.items()
                        },
                    }
                )
            except (ValueError, KeyError, TypeError) as exc:
                self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return Handler


def serve(recipe: Recipe, cs: CandidateSet, *, port: int = 8765, open_browser: bool = True) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(recipe, cs))
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Review page: {url}\nDecisions are saved to {MATCHES_PATH} as you click.")
    print("Press Ctrl+C here when you are done.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
