"""Core data types."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

FILMS = ("avengers-doomsday", "dune-part-three")

# Showing.status values (normalised across chains). None = chain doesn't say.
ON_SALE, ALMOST_FULL, SOLD_OUT = "on_sale", "almost_full", "sold_out"


def is_private_rental(fmt: str) -> bool:
    """AMC lists "Private Theatre Rental" screenings (format code prvtrnt...) next to
    ordinary showtimes. They are bookings of a whole auditorium, priced at $100+ for
    the room, not public seats on sale, so they are left out of the comparison."""
    return fmt.lower().startswith("prvt")


@dataclass(frozen=True)
class Theater:
    chain: str          # amc | regal | cinemark | odeon | cineworld | vue | fixture
    theater_id: str     # the chain's own ID for the site
    name: str
    city: str
    country: str        # US | UK


@dataclass(frozen=True)
class Showing:
    chain: str
    theater_id: str
    film: str           # one of FILMS
    showing_id: str     # the chain's own ID for the performance
    starts_at: str      # ISO 8601, local time of the cinema
    fmt: str            # standard | imax | imax-70mm | premium (Dolby, Infinity Vision, ScreenX...)
    # Sale status from the showtimes listing at the last `discover` (ON_SALE /
    # ALMOST_FULL / SOLD_OUT). It changes over time, so it isn't part of identity.
    status: Optional[str] = field(default=None, compare=False)


@dataclass(frozen=True)
class SeatSnapshot:
    """One read of one showing's seat map.

    A sold-out showing usually has no seat map to read (the chain just says
    "sold out"). It is still recorded, with `sold_out=True`:
      * capacity known (from an earlier snapshot): seats_sold == seats_total
      * capacity unknown: seats_total and seats_sold are None. These rows count
        as sold-out showings but are left out of sell-through %.
    """
    showing: Showing
    captured_at: str    # ISO 8601 UTC
    seats_total: Optional[int]  # sellable seats (wheelchair/companion included, broken seats excluded)
    seats_sold: Optional[int]   # seats shown as unavailable on the public map
    price_min: Optional[float] = None
    price_max: Optional[float] = None
    currency: Optional[str] = None
    extra: dict = field(default_factory=dict, compare=False)
    sold_out: bool = False

    def __post_init__(self) -> None:
        if self.seats_total is None or self.seats_sold is None:
            if not (self.sold_out and self.seats_total is None and self.seats_sold is None):
                raise ValueError("seat counts may only be missing (both) on a sold-out snapshot")
            return
        if self.seats_total < 0 or self.seats_sold < 0:
            raise ValueError("seat counts must be non-negative")
        if self.seats_sold > self.seats_total:
            raise ValueError("seats_sold cannot exceed seats_total")
        if self.sold_out and self.seats_sold != self.seats_total:
            raise ValueError("a sold-out snapshot with known capacity must have seats_sold == seats_total")
