"""Adapters for chains not verified yet. AMC is done: see amc.py.

These are intentionally left as stubs in the public repo. Each chain's
showtime and seat-map endpoints change often, and before an adapter is
written its flow has to be checked by hand:

  1. Is the seat map available without signing in?
  2. Does loading the seat map create a seat hold or checkout session?
     If yes, the chain is dropped. No exceptions.
  3. Is the data in a JSON response, or only in the rendered page?

Fill in `list_showings` and `seat_snapshot` once a chain passes those checks.
`docs/ADDING_A_CHAIN.md` has the checklist.
"""
from __future__ import annotations

from datetime import date

from ..models import SeatSnapshot, Showing, Theater
from .base import ChainAdapter, register


class _Unverified(ChainAdapter):
    country = "US"

    def list_showings(self, theater: Theater, dates: list[date]) -> list[Showing]:
        raise NotImplementedError(
            f"{self.name}: adapter not written yet. See docs/ADDING_A_CHAIN.md"
        )

    def seat_snapshot(self, showing: Showing) -> SeatSnapshot:
        raise NotImplementedError(
            f"{self.name}: adapter not written yet. See docs/ADDING_A_CHAIN.md"
        )


@register("regal")
class Regal(_Unverified):
    country = "US"


@register("cinemark")
class Cinemark(_Unverified):
    country = "US"


@register("odeon")
class Odeon(_Unverified):
    country = "UK"


@register("cineworld")
class Cineworld(_Unverified):
    country = "UK"


@register("vue")
class Vue(_Unverified):
    country = "UK"
