"""Offline adapter that reads seat maps from local JSON files.

Used by the tests and for trying the pipeline without touching any chain.
Layout: <fixture_dir>/<theater_id>.json

{
  "showings": [
    {"showing_id": "...", "film": "dune-part-three", "starts_at": "2026-12-18T19:00",
     "fmt": "imax-70mm", "seats_total": 400, "seats_sold": 312,
     "price_min": 24.99, "price_max": 27.99, "currency": "USD"}
  ]
}

A sold-out row may set "sold_out": true and leave out the seat counts.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from ..models import SeatSnapshot, Showing, Theater
from .base import ChainAdapter, register


@register("fixture")
class FixtureAdapter(ChainAdapter):
    def __init__(self, client) -> None:
        super().__init__(client)
        self.dir = Path(os.getenv("FIXTURE_DIR", Path(__file__).resolve().parents[3] / "tests" / "fixtures"))
        self._index: dict[str, dict] = {}

    def _load(self, theater_id: str) -> list[dict]:
        return json.loads((self.dir / f"{theater_id}.json").read_text())["showings"]

    def list_showings(self, theater: Theater, dates: list[date]) -> list[Showing]:
        wanted = {d.isoformat() for d in dates}
        out = []
        for row in self._load(theater.theater_id):
            if row["starts_at"][:10] not in wanted:
                continue
            self._index[row["showing_id"]] = row
            out.append(Showing(self.name, theater.theater_id, row["film"], row["showing_id"],
                               row["starts_at"], row["fmt"], row.get("status")))
        return out

    def seat_snapshot(self, showing: Showing) -> SeatSnapshot:
        row = self._index.get(showing.showing_id)
        if row is None:
            row = next(r for r in self._load(showing.theater_id) if r["showing_id"] == showing.showing_id)
        return SeatSnapshot(
            showing=showing,
            captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            seats_total=row.get("seats_total"),
            seats_sold=row.get("seats_sold"),
            price_min=row.get("price_min"),
            price_max=row.get("price_max"),
            currency=row.get("currency"),
            sold_out=row.get("sold_out", False),
        )
