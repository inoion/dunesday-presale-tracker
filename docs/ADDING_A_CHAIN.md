# Adding a chain

The adapters in `src/presale_tracker/chains/live.py` are stubs until each chain has been checked by hand. Do all of this in a normal browser, with DevTools open on the Network tab, **before** writing any code.

## Checks (all must pass)

1. **No sign-in needed.** You can reach the seat map in a private window, signed out.
2. **No seat hold on load.** Open a seat map, then open it again in a second private window. Seat counts match, and no "your seats are reserved for 10:00" timer appears. In the Network tab, no request with POST/PUT creates a session, cart, basket or order.
   If loading the map creates a hold, **drop the chain**. Don't work around it.
3. **The data is readable with a GET.** Note whether seat status comes from a JSON response (best), embedded page JSON, or only the rendered DOM (needs Playwright).
4. **The request cost is known.** Count the requests needed for one theater's showtimes and for one seat map. Multiply by your sample to get the daily total.

## Implementing

```python
@register("amc")
class AMC(ChainAdapter):
    def list_showings(self, theater, dates):
        data = self.client.get_json(SHOWTIMES_URL.format(...))
        return [Showing(...) for ... in data if film_matches(...)]

    def seat_snapshot(self, showing):
        data = self.client.get_json(SEATMAP_URL.format(...))
        total = ...; sold = ...
        return SeatSnapshot(showing, now_utc(), total, sold, price_min, price_max, "USD")
```

- Use `self.client`. Never make your own `httpx` or `requests` session: it would skip the read-only and rate-limit guards.
- Map the chain's format names to `standard`, `imax`, `imax-70mm` or `premium`.
- Map the film by title match plus release date, not by ID alone. Chains sometimes list a film more than once (dubbed, sensory-friendly, fan events).
- Add a fixture JSON from one real response, with IDs changed, and a test.
- **Reject a wrong page.** Raise the chain's page error (the client then retries) if the page is for a different showing than the one asked for, or if the seat count is impossible. AMC does both: see `page_identity`, `MIN_SEATS` and `MAX_SEATS` in `chains/amc.py`. If a chain's page can't name its showing, say so (`extra["page_id"] = "unknown"`) and the snapshot is flagged in the integrity report. See `docs/METHODOLOGY.md`, "Data integrity".
- **Leave out whole-room bookings.** Private rentals aren't seats on sale (`models.is_private_rental`).
- **Return the page too, if you can.** `seat_snapshot_with_page(showing)` returns `(snapshot, page_text)`. Live verification keeps `page_text` as private evidence. The default calls `seat_snapshot` and returns no page, so verification still compares the numbers but keeps nothing.

## Record what you found

Add a short note to this file per chain: date checked, where the data comes from, whether a browser is needed, requests per theater per day.

---

## AMC: verified 27 Nov 2026

| Check | Result |
|---|---|
| Sign-in needed | No |
| Seat hold on load | No. The seat page is one server-rendered GET; no POST, cart or timer. AMC only reserves after a seat is clicked. |
| Data location | JSON inside the Next.js payload (`self.__next_f.push`), plain HTML GET, no browser needed |
| Bot protection | Cloudflare and a Queue-it waiting room. Basic proxied requests got 200s; a queue page raises `AMCPageError` |
| Requests | 1 per theater per date (showtime list) + 1 per showing (seat map) |
| Page size | Theater page ~1 MB, seat page 2–4 MB |

**Showtimes:** `/movie-theatres/{market}/{theatre}/showtimes/all/{date}/{theatre}/all`.
Each showtime has `showtimeId`, `showDateTimeUtc`, `status` (`Sellable`, `AlmostFull`, `Soldout`) and an `aria-describedby` string: `{movie-slug} {movie-slug}-{theatre} {movie-slug}-{theatre}-{format}…`.

**Seat map:** `/showtimes/{showtimeId}/seats`.
`seatingLayout.seats[]` has `available` and `type` (`CanReserve`, `Wheelchair`, `Companion`, `NotASeat`). Seats on sale = every cell except `NotASeat`; taken = `available: false`. `prices[]` holds per-ticket-type prices (`Adult`, `Child`…).

**Sold-out showtimes (checked 29 Nov 2026):** the seat page has the showtime and `prices` but **no `seatingLayout`**, and shows "This showtime is sold out, please choose another." The showtimes list marks the same showings `status: "Soldout"`. The adapter records these as sold out instead of raising `AMCPageError`. A page with no seat map and no sold-out sign still raises. At AMC Anaheim GardenWalk 6 on 29 Nov, 8 of 54 tracked showings were already sold out (7 Dune, 1 Doomsday).

**Every chain adapter must handle sold-out showings** the same way: return `SeatSnapshot(..., seats_total=None, seats_sold=None, sold_out=True)`. Leave capacity blank rather than guessing it; `snapshot` fills it in from the showing's last capture if there is one.

**Page identity (checked 4 Dec 2026):** the showtime's own id appears on its seat page (canonical URL, `og:url` and the Next.js route data), on sold-out pages as well as seat maps. 3 of 3 live pages matched. A page that names other showtimes but not this one is rejected and retried.

**Private rentals:** `Private Theatre Rental` listings sit next to ordinary showtimes, with format codes starting `prvt` (`prvtrntall`) and a price for the whole room ($118 to $424; 8 such listings by 4 Dec). Not seats on sale, so they're skipped.

**Film slugs:** `avengers-doomsday-70533`, `dune-part-three-77032`. Matching is by prefix, with fan events and insider screenings excluded.

**Format codes seen:** `laseratamc` (standard), `imax70mm`, `dolbycinemaatamcprime`.

**Live check, AMC Lincoln Square 13, Fri 18 Dec, captured 27 Nov:** 36 tracked showings on the date page. Four seat maps parsed end to end:

| Film | Format | Taken / seats |
|---|---|---|
| Doomsday | Laser (standard) | 165 / 198 |
| Doomsday | Dolby Cinema | 289 / 297 |
| Dune | IMAX 70mm | 478 / 480 |
| Dune | Laser (standard) | 11 / 150 |

Four showings at one theater. This shows the parser works; it is not a finding.

## Probe log

Checked 27 Nov 2026 from a browser on a non-US IP.

| Chain | Result |
|---|---|
| AMC | Blocked (Cloudflare "you have been blocked"). Recheck from a US IP. |
| Regal | Blocked (Cloudflare). Recheck from a US IP. |
| Cinemark | Blocked (Cloudflare). Recheck from a US IP. |
| Cineworld UK | Blocked (Cloudflare). Recheck from a UK IP. |
| Vue UK | Site loads after a Cloudflare check. Showtime/seat data not yet traced. |
| ODEON UK | Loads after a Cloudflare check. See below. |

### ODEON UK

- Film IDs: Avengers: Doomsday `HO00009221`, Dune: Part Three `HO00009199`.
- The film page's showtime picker calls a Vista OData `Sessions` feed (JSON, GET, no login). Each row has `CinemaId`, `SessionId`, `Showtime`, `ScreenNumber`, `ScreenName`, `SeatsAvailable`, `SessionAttributesNames` (IMAX, Dolby, iSense, Luxe...), `FormatCode`.
- One filtered call per film returns every UK showing in a date range. No paging seen. On 27 Nov, for 17–20 Dec: Doomsday 6,201 showings at 100 cinemas; Dune 2,256 at 98.
- No seat map or booking page is needed, so no seat-hold risk.
- **Missing: screen capacity.** The feed gives seats *available*, not seats *sold*. Capacity per screen has to come from somewhere else before sell-through can be computed.
- The feed is served from a host run by ODEON's A/B-testing vendor (`*.webtrends-optimize.workers.dev`), not an ODEON domain. Treat it as unstable.
