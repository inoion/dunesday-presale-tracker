"""AMC Theatres adapter.

Checked 27 Nov 2026 (see docs/ADDING_A_CHAIN.md, "AMC"):

* Theater showtimes page, one per date, server-rendered:
    /movie-theatres/{market}/{theatre}/showtimes/all/{YYYY-MM-DD}/{theatre}/all
  Each showtime carries its ID, UTC start, status (Sellable / AlmostFull /
  Soldout) and an aria-describedby string naming the film slug and format.
* Seat page, server-rendered:
    /showtimes/{showtimeId}/seats
  Embeds a `seatingLayout` object: every cell has `available` and `type`
  (CanReserve, Wheelchair, Companion, NotASeat...). Also embeds ticket prices.
* No sign-in. Loading the seat page is a plain GET and creates no hold;
  AMC only reserves seats after one is selected, which this adapter never does.

Both pages are Next.js: the data lives in `self.__next_f.push([1,"..."])`
script chunks, which are decoded and searched as one string.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, timezone

from ..models import ALMOST_FULL, ON_SALE, SOLD_OUT, SeatSnapshot, Showing, Theater, is_private_rental
from .base import ChainAdapter, register

BASE = "https://www.amctheatres.com"

# AMC movie slugs start with these. Matching by prefix also picks up the
# same film listed under a new ID; anything else at the theater is ignored.
FILM_PREFIXES = {
    "avengers-doomsday": "avengers-doomsday",
    "dune-part-three": "dune-part-three",
}
# Separate event listings we don't count as opening-weekend showings.
EXCLUDE_SLUG_WORDS = ("fan-event", "insider", "double-feature", "marathon", "sensory-friendly")

STANDARD_CODES = {"laseratamc", "reald3d", "digital", "standard", ""}

_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_SHOWTIME_RE = re.compile(
    r'\{"showtime":(\{"showtimeId":\d+.*?\}),"selectTheatreOnClick":[^,]*,"aria-describedby":"([^"]+)"'
)
_SHOWTIME_ID_RE = re.compile(r'"showtimeId":\s*"?(\d+)')
_ROUTE_ID_RE = re.compile(r'"showtimes","(\d+)"')

# A real auditorium has a handful of seats at least and well under this many (the
# 3 days of data so far: 25 to 542). A seat map outside the range is a broken page,
# not a cinema, so it is rejected and retried instead of stored.
MIN_SEATS, MAX_SEATS = 5, 2000


class AMCPageError(RuntimeError):
    """The page didn't contain the expected data (blocked, queue page, layout change)."""


def page_identity(flight: str, showing_id: str) -> str:
    """Is this page the one we asked for?

    "match"     the showtime's own id appears in the page
    "mismatch"  the page names other showtimes but not this one (a wrong page was served)
    "unknown"   the page names no showtime id at all (page format not recognised: the
                snapshot is kept, marked, and counted in the integrity report)
    """
    ids = set(_SHOWTIME_ID_RE.findall(flight)) | set(_ROUTE_ID_RE.findall(flight))
    if str(showing_id) in ids:
        return "match"
    return "mismatch" if ids else "unknown"


def flight_payload(page: str) -> str:
    """Join and decode the Next.js flight chunks of a page."""
    page = html.unescape(page)
    chunks = _FLIGHT_RE.findall(page)
    if not chunks:
        raise AMCPageError("no Next.js payload found (blocked, queue page or layout change)")
    return "".join(json.loads(f'"{c}"') for c in chunks)


def normalise_format(code: str) -> str:
    code = code.lower()
    if code in STANDARD_CODES:
        return "standard"
    if code.startswith("imax70"):
        return "imax-70mm"
    if code.startswith("imax"):
        return "imax"
    return code  # Dolby, Prime, ScreenX, 4DX, Infinity Vision... -> "premium" in analysis


def film_for_slug(slug: str) -> str | None:
    if any(w in slug for w in EXCLUDE_SLUG_WORDS):
        return None
    for prefix, film in FILM_PREFIXES.items():
        if slug.startswith(prefix + "-"):
            return film
    return None


def _to_24h(t: str, ampm: str) -> str:
    h, m = (int(x) for x in t.split(":"))
    if ampm.lower() == "pm" and h != 12:
        h += 12
    if ampm.lower() == "am" and h == 12:
        h = 0
    return f"{h:02d}:{m:02d}"


def parse_theater_page(page: str, theater: Theater, business_date: date) -> list[Showing]:
    """Showings of the tracked films on one theater/date page.

    `starts_at` uses the business date of the page plus the local clock time,
    so a 2:00am show on the 18th page stays on the 18th, as the chain lists it.
    """
    flight = flight_payload(page)
    out: list[Showing] = []
    seen = set()
    for m in _SHOWTIME_RE.finditer(flight):
        st = json.loads(m.group(1))
        parts = m.group(2).split()
        if len(parts) < 3:
            continue
        slug, slug_theatre, slug_fmt = parts[0], parts[1], parts[2]
        film = film_for_slug(slug)
        if not film or st["showtimeId"] in seen:
            continue
        seen.add(st["showtimeId"])
        fmt_code = slug_fmt[len(slug_theatre) + 1:] if slug_fmt.startswith(slug_theatre) else slug_fmt
        fmt = normalise_format(fmt_code)
        if is_private_rental(fmt):          # a booked-out room, not seats on sale
            continue
        disp = st.get("display") or {}
        clock = _to_24h(disp["time"], disp["amPm"]) if disp.get("time") else st["showDateTimeUtc"][11:16]
        out.append(Showing(
            chain="amc",
            theater_id=theater.theater_id,
            film=film,
            showing_id=str(st["showtimeId"]),
            starts_at=f"{business_date.isoformat()}T{clock}",
            fmt=fmt,
            status=normalise_status(st.get("status")),
        ))
    return out


_STATUS = {"sellable": ON_SALE, "almostfull": ALMOST_FULL, "soldout": SOLD_OUT}


def normalise_status(raw: str | None) -> str | None:
    if not raw:
        return None
    return _STATUS.get(raw.lower(), raw.lower())


def _decode_object(text: str, key: str):
    i = text.find(f'"{key}":')
    if i < 0:
        return None
    obj, _ = json.JSONDecoder().raw_decode(text[i + len(key) + 3:])
    return obj


SOLD_OUT_TEXT = "this showtime is sold out"


def _prices(flight: str) -> tuple[list[float], list[float]]:
    prices = _decode_object(flight, "prices") or []
    adult = [p["price"] for p in prices if isinstance(p, dict) and p.get("type") == "Adult" and "price" in p]
    all_prices = [p["price"] for p in prices if isinstance(p, dict) and "price" in p]
    return adult, all_prices


def parse_seat_page(page: str, showing: Showing, captured_at: str | None = None) -> SeatSnapshot:
    flight = flight_payload(page)
    captured_at = captured_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    page_id = page_identity(flight, showing.showing_id)
    if page_id == "mismatch":
        raise AMCPageError(f"showtime {showing.showing_id}: the page is for a different showtime")
    adult, all_prices = _prices(flight)
    layout = _decode_object(flight, "seatingLayout")
    if not layout or "seats" not in layout:
        # AMC leaves the seat map out of sold-out showtimes and shows a
        # "This showtime is sold out" message instead (checked 29 Nov 2026).
        # Record it as sold out; the caller fills capacity from an earlier
        # snapshot if there is one. Anything else is still an error.
        if SOLD_OUT_TEXT in flight.lower() or showing.status == SOLD_OUT:
            return SeatSnapshot(
                showing=showing,
                captured_at=captured_at,
                seats_total=None,
                seats_sold=None,
                price_min=min(adult or all_prices) if (adult or all_prices) else None,
                price_max=max(adult or all_prices) if (adult or all_prices) else None,
                currency="USD",
                extra={"adult_price": adult[0] if adult else None, "page_id": page_id},
                sold_out=True,
            )
        raise AMCPageError(f"showtime {showing.showing_id}: no seatingLayout in page")

    seats = [s for s in layout["seats"] if s.get("type") != "NotASeat" and s.get("shouldDisplay", True)]
    total = len(seats)
    if not MIN_SEATS <= total <= MAX_SEATS:
        raise AMCPageError(f"showtime {showing.showing_id}: seat map has {total} seats "
                           f"(expected {MIN_SEATS}-{MAX_SEATS}), not stored")
    sold = sum(1 for s in seats if not s.get("available"))

    by_type: dict[str, list[int]] = {}
    for s in seats:
        by_type.setdefault(s["type"], [0, 0])
        by_type[s["type"]][0] += 1
        by_type[s["type"]][1] += 0 if s.get("available") else 1

    return SeatSnapshot(
        showing=showing,
        captured_at=captured_at,
        seats_total=total,
        seats_sold=sold,
        price_min=min(adult or all_prices) if (adult or all_prices) else None,
        price_max=max(adult or all_prices) if (adult or all_prices) else None,
        currency="USD",
        extra={"by_type": by_type, "adult_price": adult[0] if adult else None, "page_id": page_id},
    )


@register("amc")
class AMC(ChainAdapter):
    """theater_id format in theaters.csv: "{market}/{theatre-slug}",
    e.g. "new-york-city/amc-lincoln-square-13"."""

    def theater_url(self, theater: Theater, d: date) -> str:
        market, slug = theater.theater_id.split("/", 1)
        return f"{BASE}/movie-theatres/{market}/{slug}/showtimes/all/{d.isoformat()}/{slug}/all"

    def list_showings(self, theater: Theater, dates: list[date]) -> list[Showing]:
        out: list[Showing] = []
        for d in dates:
            resp = self.client.get(self.theater_url(theater, d), country="us")
            resp.raise_for_status()
            out += parse_theater_page(resp.text, theater, d)
        return out

    def seat_snapshot_with_page(self, showing: Showing) -> tuple[SeatSnapshot, str | None]:
        resp = self.client.get(f"{BASE}/showtimes/{showing.showing_id}/seats", country="us")
        resp.raise_for_status()
        return parse_seat_page(resp.text, showing), resp.text

    def seat_snapshot(self, showing: Showing) -> SeatSnapshot:
        return self.seat_snapshot_with_page(showing)[0]
