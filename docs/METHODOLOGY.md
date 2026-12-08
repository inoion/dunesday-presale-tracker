# Methodology

## Sample

- A fixed list of cinemas in `config/theaters.amc.csv`. It was chosen once, before tracking started, and doesn't change during the run. Adding cinemas part-way through would make the daily curve jump.
- **AMC only, in the US**: 93 cinemas across 10 metros (Atlanta, Chicago, Dallas-Fort Worth, Denver, Houston, Kansas City, Los Angeles, New York, Phoenix, the San Francisco Bay Area). One of the 93 listed no showings of either film, so the numbers cover 92. Only chains whose adapter passes the checks in `ADDING_A_CHAIN.md` are included; Regal, Cinemark and the UK chains are not (yet).
- Spread across large and mid-size metros, and suburban as well as city-centre sites, so the result isn't just a Times Square story.

## Window

- Showings: Thursday 17 – Sunday 20 December 2026, local time (Thursday is the US early-preview day).
- Snapshots: one pass a day from 1 Dec, starting about 00:15 UTC. A full pass takes roughly 14–16 hours at the 3-second-per-site pace, so a day's snapshots are taken across that stretch, not at one instant. The first day (1 Dec) is partial: that run crossed midnight UTC.
- `discover` is rerun every few days, because chains add showtimes as demand builds. New showings are tracked from the day they're first seen.

## Counting

- `seats_total`: every seat the public map shows as a seat, excluding ones marked broken or unavailable for sale.
- `seats_sold`: seats shown as taken. This includes some seats that are blocked, held by other buyers, or reserved by the house. Not separable from outside.
- Wheelchair and companion seats count as seats.
- **Sold-out showings are kept, not dropped.** Chains often show no seat map for a sold-out showing (AMC just says "This showtime is sold out"). Dropping those would remove the busiest showings and understate whichever film sells out more.
  - If the showing was captured earlier with a seat map, that capacity is used and it counts as 100% sold.
  - If it sold out before it was ever captured, its capacity is unknown. It's counted in `sold_out_showings` and `unknown_capacity_showings` but left out of sell-through %, because there's no denominator. No capacity is guessed.
  - Read sell-through % together with the sold-out counts, especially in the first days of tracking.

## Comparing the films

Headline numbers use **matched theaters only**: cinemas that list showings of both films. Within those:

- **Sell-through %** = Σ sold ÷ Σ on sale, per film.
- **Sold per showing** = Σ sold ÷ number of showings, per film.
- **Seats-sold ratio** = Doomsday sold ÷ Dune sold. Reported, but it carries the screen-allocation caveat.

Formats are always reported separately as well as combined, since IMAX is Dune-only.

## Data integrity

Public data can still be wrong in ways that don't look wrong: a half-loaded page, a parsing slip, a proxy that served another showtime, a glitchy "sold out". Four layers, cheapest first. The rules are in `integrity.py`, the live checks in `verify.py`.

1. **Gates at read time.** A seat map whose page names a different showtime than the one requested, or whose map has fewer than 5 or more than 2,000 seats, is rejected and retried. It's never stored.
2. **Flags at save time.** A snapshot is stored but marked if, next to the previous one of the same showing: capacity moved by more than 5% (and at least 5 seats); it says "sold out" straight after a read that was under 80% sold; sold seats dropped by more than 10% (and at least 10) with the capacity unchanged. Also if the adult price is outside $4–80, or the page doesn't name its showtime. Flags never delete anything. They tell the live check where to look first. Capacity does change for real now and then, because AMC re-seats auditoriums: 18 of about 13,000 showings in the first days of data.
3. **Live verification.** At least every 2 hours, and at least 6 times per run, public seat pages are reread and compared with what was stored: the 3 newest snapshots, up to 10 flagged ones, one sold-out snapshot and 3 random ones across both films. A reread of a snapshot taken under 15 minutes earlier must agree within `max(3, 2% of capacity)` seats, and sold seats can't have grown faster than 3 a minute. For older snapshots, sales since then are expected, so only capacity and the direction of sold seats are judged, as warnings. A stored "sold out" that the live page contradicts (more than 20% of seats free) is still a failure within 6 hours. When a live read disagrees badly, a second one arbitrates. If it sides with the stored value, the first live read was the odd one out. If the two live reads agree with each other, the stored value was wrong. If all three differ, the page is unstable: flagged, nothing changed.
4. **Quarantine.** A stored value that two live reads contradict moves to the `quarantine` table and is replaced by the live read. Quarantined reads stay in the database and are left out of every analysis, chart and count. At the end of a run, an audit adds sold-out reads that the next read of the same showing, within 24 hours, contradicts with at least half the seats free. On the first three days of real data that found three that reversed within hours (for example 117 of 117 sold, then 4 of 119 three hours later), and on 6 Dec one more: a 70-seat showing that had read 13 of 70 taken for three days was stored as sold out on 5 Dec, a live re-read 43 minutes later agreed, and the next day's read was 0 of 70. The kept page for that one carries AMC's own "This showtime is sold out" message, so it was not a parsing slip. Why it was sold out and then empty is not known.

The day's verdict is `PASS`, `WARN`, `FAIL` or `NOT VERIFIED` (no run with live checks that day). It sits in `integrity.json`, `summary.json` and at the top of `report.html`, with the counts behind it: checks made and how many agreed, what was quarantined, flags by type, rounds completed against the run's target, and how many of the day's snapshots were stored before verification started that day.

What it can't catch: the stored read and the live read take the same route, through the same proxy to the same site. A page that's wrong in the same way every time, such as a cached copy or a site-wide fault, looks consistent. The checks find a wrong page, a parsing slip, a one-off glitch and drift. They don't prove AMC's own numbers are right: in the 5 Dec case above the stored read and its live re-read both said sold out, and only the next day's read disagreed, which the end-of-run audit caught.

Each live read is kept, gzipped, in a private `evidence/` folder next to the database, so a disputed number can be traced. It's never published.

**Private rentals.** AMC lists whole-auditorium bookings ("Private Theatre Rental", format codes starting `prvt`, priced at $100+ for the room) next to ordinary showtimes. They aren't public seats on sale, so they're left out of discovery, snapshots and every count.

## Known biases

1. Sample cinemas skew to the chains that expose seat maps publicly.
2. Pre-1 Dec sales are in the totals but not in the daily curve.
3. Some "taken" seats are holds, not sales. This inflates both films roughly equally on busy shows.
4. Chains add showings late for strong sellers, which lowers sell-through % just as demand rises. Read sell-through together with showing count.
5. Showings that sold out before tracking started have no known capacity, so they're missing from sell-through %. This lowers the % for whichever film sold out earliest. The sold-out counts show how big the effect is.
6. A "sold out" is read from the page's text or the listing's status, not from a seat map. That's a weaker signal than a count of seats, which is why sold-out reads get the closest checking (flags, a live spot check each round, the hindsight audit).

## What gets published

Aggregate CSVs, charts, `summary.json`, and the public version of the report (`presale-tracker report --public`): `report.html`, its screenshot, `integrity.json` and `integrity_by_day.csv`. No raw seat maps, no per-showing rows, no theater names, no showing ids, no data that would let someone rebuild a chain's inventory. The public report says how many live checks didn't simply agree, not which showing they were about.

The private report that the daily run writes to `reports/` does name the showings that were re-checked, so a flagged number can be traced, and the live pages in `evidence/` are the raw material. Both stay private (git ignores `reports/` and `evidence/`). Published reports go in `results/`.
