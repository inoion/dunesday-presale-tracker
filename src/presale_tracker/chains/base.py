"""Chain adapter interface.

Each cinema chain gets one adapter with two jobs:

* `list_showings` – opening-weekend performances of both films at one theater
* `seat_snapshot` – read the public seat map for one performance and count seats

Adapters must only read. They receive a `PoliteClient`, which refuses
anything that isn't a GET and anything that looks like a hold/checkout URL.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

from ..fetch import PoliteClient
from ..models import SeatSnapshot, Showing, Theater

REGISTRY: dict[str, type["ChainAdapter"]] = {}


def register(name: str):
    def deco(cls):
        cls.name = name
        REGISTRY[name] = cls
        return cls
    return deco


class ChainAdapter(ABC):
    name: str = "base"

    def __init__(self, client: PoliteClient) -> None:
        self.client = client

    @abstractmethod
    def list_showings(self, theater: Theater, dates: list[date]) -> list[Showing]:
        ...

    @abstractmethod
    def seat_snapshot(self, showing: Showing) -> SeatSnapshot:
        ...

    def seat_snapshot_with_page(self, showing: Showing) -> tuple[SeatSnapshot, str | None]:
        """The seat map plus the raw page it was read from (None if there is no page).
        Live verification keeps that page as private evidence of what the site said."""
        return self.seat_snapshot(showing), None


def get_adapter(chain: str, client: PoliteClient) -> ChainAdapter:
    try:
        return REGISTRY[chain](client)
    except KeyError:
        raise SystemExit(f"no adapter for chain '{chain}'. Known: {', '.join(sorted(REGISTRY))}")
