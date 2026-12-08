# Dunesday presale tracker

Daily snapshots of the **public seat maps** for two films that open on the same day (Avengers: Doomsday and Dune: Part Three, 18 Dec 2026), read with plain HTTPS GETs, checked against the live site while they run, and turned into a sell-through comparison.

![Headline numbers from the 7 Dec report](docs/images/04-report-headline.png)

> **Status (7 Dec 2026): the daily runs are stopped for now.** The dataset is 1 to 7 Dec; the latest report is [`results/2026-12-07/`](results/2026-12-07/). 1–3 Dec are NOT VERIFIED (live checks didn't exist yet); 4–7 Dec each passed.
>
> **Read before you run it.** AMC's robots.txt disallows `/showtimes/` for all user agents (checked 6 Dec 2026), and the seat pages are at `/showtimes/<id>/seats`. The tracker doesn't consult robots.txt. AMC's terms of use grant a limited personal-use licence; I found nothing in them about automated access but can't say whether this use fits it. The client is GET-only, never signs in and never selects a seat, which limits the footprint but is not permission. Check both yourself before pointing this at any site.

**Contents:** [Results](#results) · [How it works](#how-it-works) · [Extracting the seat map](#extracting-the-seat-map) · [On the wire](#on-the-wire) · [Rate limiting and concurrency](#rate-limiting-and-concurrency) · [Checking the data](#checking-the-data) · [Edge cases](#edge-cases-and-what-broke) · [Run it](#run-it) · [Data model](#data-model) · [Layout](#layout) · [Limits](#what-it-does-not-measure)

---

## Results

92 AMC cinemas in 10 US metros, 15,048 opening-weekend (17–20 Dec) showings, one pass a day. Share of seats taken, at cinemas that sell both films:

| Capture day | Doomsday | Dune: Part Three | Gap (pts) | Integrity |
|---|---|---|---|---|
| 1 Dec (partial) | 42.2% | 23.2% | 19.0 | NOT VERIFIED |
| 2 Dec | 37.2% | 18.5% | 18.8 | NOT VERIFIED |
| 3 Dec | 37.9% | 18.9% | 19.0 | NOT VERIFIED |
| 4 Dec | 34.9% | 19.0% | 15.9 | PASS |
| 5 Dec | 36.0% | 19.6% | 16.4 | PASS |
| 6 Dec | 36.9% | 20.1% | 16.8 | PASS |
| 7 Dec | 38.0% | 20.8% | 17.2 | PASS |

How to read it: 1 Dec covers only about 6,400 showings. The 4 Dec dip is mostly about 1,900 new showings being added (new showings start empty), not cancellations. Doomsday has been on sale since July, so the curve starts late. It's one chain, a sample, and not a box-office forecast.

![Every day so far, with its integrity verdict](docs/images/06-report-every-day.png)

![Sell-through over time and by format](docs/images/07-report-curve.png)

Each day's folder in [`results/`](results/) has the aggregate CSVs (by day, format, show date, city, country and chain), the charts, `summary.json`, `integrity.json`, a self-contained `report.html` and `report.png`. Only aggregates are published.

## How it works

```mermaid
flowchart LR
    T[Task Scheduler / cron] --> R[presale-tracker run]
    R --> D[1 discover<br/>showtimes pages<br/>every ~3 days]
    R --> S[2 snapshot<br/>one seat page per showing<br/>24 workers]
    S -. in parallel .-> V[live verification<br/>re-read, compare, quarantine]
    D --> DB[(SQLite)]
    S --> DB
    V --> DB
    DB --> P[3 report<br/>CSVs, charts, report.html, report.png]
    P --> X{daily verdict<br/>PASS / WARN / FAIL / NOT VERIFIED}
    S --> F[PoliteClient<br/>GET only, 3 s per host]
    D --> F
    V --> F
    F --> Y[proxy API, US exit] --> A[AMC pages]
```

`presale-tracker run` is the whole daily job:

1. **Discover** opening-weekend showings at every cinema in `config/theaters.amc.csv` (93 cinemas × 4 dates = 372 pages). Skipped if it ran in the last 3 days, because chains add showtimes as demand builds.
2. **Snapshot** the seat map of every known showing (about 15,000 requests), with progress and time left in the log. Live verification rounds run alongside.
3. **Report** in `reports/YYYY-MM-DD/`, plus `report.png`, a screenshot of the HTML page taken with headless Edge or Chrome.

![One real run, from the log](docs/images/03-run-log.png)

## Extracting the seat map

Two plain GETs. Both pages are server-rendered Next.js, with the data inside script chunks of the form `self.__next_f.push([1,"..."])`.

| Page | URL | What it gives |
|---|---|---|
| Showtimes | `/movie-theatres/{market}/{theatre}/showtimes/all/{YYYY-MM-DD}/{theatre}/all` | per showing: `showtimeId`, `showDateTimeUtc`, `status` (`Sellable`, `AlmostFull`, `Soldout`) and an `aria-describedby` label naming film slug, cinema and format |
| Seat page | `/showtimes/{showtimeId}/seats` | `seatingLayout.seats[]` (each cell has `available` and `type`: `CanReserve`, `Wheelchair`, `Companion`, `NotASeat`…) and `prices[]` |

The server cuts the JSON at arbitrary points, even inside a word, so the chunks must be joined *before* decoding:

![A trimmed fixture page: a chunk boundary falls inside the word false](docs/images/08-the-payload.png)

```python
_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')

def flight_payload(page: str) -> str:
    chunks = _CHUNK.findall(html.unescape(page))
    if not chunks:
        raise AMCPageError("no Next.js payload found (blocked, queue page or layout change)")
    return "".join(json.loads(f'"{c}"') for c in chunks)

def _decode_object(text: str, key: str):
    i = text.find(f'"{key}":')
    obj, _ = json.JSONDecoder().raw_decode(text[i + len(key) + 3:])   # one object, no schema needed
    return obj
```

- Seats on sale are every cell except `NotASeat` and hidden cells; taken is `available: false`. Wheelchair and companion spaces count; each loveseat half counts as a seat.
- Film and format come from the `aria-describedby` string, `{film-slug} {film-slug}-{theatre} {film-slug}-{theatre}-{format}`. Film slugs are matched by prefix; fan events and special screenings are excluded by name.
- The parser fails loudly: no payload or no layout raises, and it never guesses.
- A **sold-out** seat page has no `seatingLayout`, only the message "This showtime is sold out". It is recorded as sold out, with capacity taken from an earlier capture if one exists, otherwise left unknown. A missing seat map is the signal.
- **Dates:** the payload's UTC time moves evening shows to the next day, so a showing uses the date of the page it was listed on, plus the local clock time.

## On the wire

Every request is one GET to a proxy API with a US exit, with the real URL as a query parameter. Direct requests from outside the US got Cloudflare block pages. AMC also uses a Queue-it waiting room, and a queue page is treated as an error and retried.

```
PC ── DNS + TCP ──► proxy API ── GET /v1/?api_key=…&url=<page>&country=us ──► (US exit) ──► AMC
   ◄── TLS 1.3 ──                ◄─────── 200 OK, 0.6–4 MB HTML, 8–31 s ───────────────────
```

![Three measured TLS handshakes to the proxy host (host masked)](docs/images/09-handshake.png)

| Layer | Observed |
|---|---|
| TCP connect | 160–230 ms from the author's PC |
| TLS | 1.3, `TLS_AES_256_GCM_SHA384`, 170–235 ms; a new connection costs ~0.4 s |
| HTTP | 1.1 (no h2 negotiated), pooled keep-alive connections (httpx defaults: 100 max, 20 idle) |
| Request headers | a desktop-Chrome `User-Agent` and `Accept-Language: en-US` |
| Response | 0.6–4 MB HTML, 8–31 s depending on the day (about 9 s on 5–7 Dec) |
| State | no login, no cookies or sessions managed, no JavaScript executed |

httpx uses its own CA bundle (certifi), not the OS store. A bare `ssl` handshake from the standard library on the author's Windows machine failed with `certificate has expired` while httpx was fine, so know which trust store your client uses.

## Rate limiting and concurrency

[`fetch.py`](src/presale_tracker/fetch.py) enforces the rules in code:

- **GET only**; any other method raises `WriteAttempted`.
- **Checkout-looking URLs are refused**, matched as whole words of the path (`hold`, `reserve`, `cart`, `order`, `checkout`…). The first version used a substring match and blocked a cinema called "Block 37" because "block" contains "lock".
- **One request start per host every 3 s plus up to 1.5 s of jitter**, across all threads, with exponential backoff on 429/5xx:

```python
def _throttle(self, host):
    with self._lock:                  # reserve a start time, don't sleep yet
        now = time.monotonic()
        earliest = self._last_hit.get(host, float("-inf")) + self.min_interval
        slot = now if earliest <= now else earliest + random.uniform(0, self.min_interval * 0.5)
        self._last_hit[host] = slot
    time.sleep(max(0, slot - time.monotonic()))   # wait outside the lock
```

Workers only overlap the *waiting*. With one request start per ~3.75 s and each response taking 8–30 s, Little's law gives roughly 2–8 requests in flight, so 24 workers is generous and 200 would not be faster. Measured: 13,114 seat pages in 13 h 55 min on 3 Dec, 15,048 in 15 h 54 min on 7 Dec, both about 3.8 s a page. All SQLite writes happen on the main thread.

**Rejected key:** if the proxy returns 401 (or 407 for an HTTP proxy), every worker pauses together and retries after 1, 2, 4 and 8 minutes, then every 10 minutes. After 2 hours it gives up so it doesn't burn through every showing; finished seat maps are kept. This path has only been exercised in tests.

## Checking the data

It's public data, but it can still be wrong: a page that loaded half-way, a parser that read the wrong number, a proxy that served a different showtime. A run checks itself as it goes, in four layers.

![The integrity block of the 7 Dec report](docs/images/05-report-integrity.png)

1. **At read time.** A seat map for a different showtime than the one asked for (its id must appear in the canonical URL, `og:url` or route data), or with an impossible seat count (under 5 or over 2,000), is rejected and retried. It's never stored.
2. **At save time.** A snapshot that looks odd is stored with a flag: a price outside $4–80, capacity that moved more than 5% (and at least 5 seats), "sold out" when the last capture was under 80% sold, or sold seats that dropped.
3. **Against the live page.** At least every 2 hours, and at least 6 times per run, the tracker rereads public seat maps and compares them with what it stored: the 3 newest snapshots, any suspect sold-outs, a sold-out spot check and 3 random showings across both films. Rereads run in 3 extra workers through the same 3-second gap, so they add well under 1% to the requests. If a reread disagrees, a second one decides which side was wrong.
4. **Hindsight.** An audit at the end of the run quarantines sold-out reads that the next read contradicted. A sold-out show doesn't un-sell.

```python
tol = max(3, math.ceil(0.02 * stored.total))
if abs(live.total - stored.total) > tol:                problem = "capacity differs"
elif live.sold < stored.sold - tol:                     problem = "sold seats fell"
elif live.sold > stored.sold + tol + 0.05 * gap_s:      problem = "sold faster than a showing can sell"
```

**Quarantine, not deletion.** A stored value the live pages contradict is replaced by the live read and moved to a `quarantine` table that every analysis leaves out. **A verdict for the day:** `PASS`, `WARN`, `FAIL` or `NOT VERIFIED`, with the counts behind it, in `integrity.json`, `summary.json` and at the top of `report.html`. `run` exits 1 on `FAIL`. The re-read pages are kept, gzipped, in a private `evidence/` folder.

**Track record.** From 4 to 7 Dec, 262 live re-reads, 261 agreed (the other could not be read); the median gap between a stored value and its re-read was 0 seats. Replaying the checks over the first three days found three false "sold out" readings and eight private-room rentals counted as showings, neither of which raised an error.

**What it can't catch:** the stored read and the live read take the same route. If both were served the same wrong page, they'd agree. "Agree" also only means the number matches the public map a moment later; a taken seat still isn't always a sold ticket.

## Edge cases and what broke

| Symptom | Cause | Handling |
|---|---|---|
| "no seatingLayout in page" on the busiest showings | sold-out pages have no seat map | record as sold out, capacity from an earlier capture or unknown |
| One cinema failed discovery | URL guard matched "lock" inside "Block 37" | whole-word matching |
| Eight "showings" priced $118–$424 | private theatre rentals (`prvt…` format codes) | excluded |
| Three false sold-outs (4 of 117 seats, then "sold out", then 4 of 119) | sold-out handling fired on a bad moment | second live read, hindsight audit, quarantine |
| 240 failures in packs of exactly 24 | home-network blips hit every worker at once (DNS `getaddrinfo failed`) | end-of-run retry |
| ~1 in 80 pages with no seat map or no payload | cause unknown | retried at the end of the run; none failed for good |
| Proxy 401 for about 80 minutes | key rejected | pause-and-retry logic (section above) |
| Half a day's data on the wrong date | PC slept across midnight UTC | resumable runs; 1 Dec labelled partial |
| API key in every log line | httpx logs request URLs at INFO | log filter rewrites `api_key=…` to `api_key=***` |
| Evening shows on the wrong day | payload times are UTC | use the listing page's date plus local clock time |
| Wrong-page or impossible seat counts | proxy or site served something else | identity check and 5–2,000 seat bounds |

## Run it

![The code layout and the plan command](docs/images/01-plan-and-layout.png)

```bash
git clone <repo-url>
cd dunesday-presale-tracker
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env                                   # then add SCRAPEOPS_API_KEY (or SCRAPER_PROXY_URL)
presale-tracker run --trial                            # one cinema, 3 seat maps
presale-tracker run                                    # the real daily run
```

No key? The offline demo runs the whole pipeline on bundled fixture pages, without touching a real site:

```bash
pip install -e ".[dev]" && pytest
FIXTURE_DIR=tests/fixtures presale-tracker run --theaters tests/fixtures/theaters.csv --db data/demo.sqlite --interval 0
```

![The offline demo](docs/images/10-run-it.png)

**Safe to rerun.** Showings already captured today (UTC) are skipped, so if the machine sleeps or the run is stopped, run the same command again. **One run at a time:** `run`, `discover`, `snapshot` and `verify` take a machine-wide lock; a second one exits with code 2 instead of doubling the request rate. On Windows the run also keeps the machine awake until it finishes. **Retries:** seat maps that fail are tried once more at the end of the run.

**Speed and plan.** `presale-tracker plan` estimates a run for your list (requests, time, using the response time measured on the last run). A run is about showings × 3.75 s: roughly 16 hours for 15,000 showings. Start it early in the UTC day (00:15 UTC) so it finishes on the same date. If `plan` says more than about 22 hours, trim the cinema list.

| Option | Effect |
|---|---|
| `--trial` | first cinema only, 3 seat maps, in `data/trial.sqlite` and `reports/trial/` |
| `--theaters FILE` | a different cinema list |
| `--limit N` | at most N seat maps this run, split across both films |
| `--workers N` | requests in flight at once (default 24; `1` = one at a time) |
| `--fresh` | retake showings already captured today |
| `--rediscover` | look for new showtimes now, even if not due |
| `--no-verify` | don't reread pages during the run |
| `--verify-hours H` | a verification round at least every H hours (default 2) |
| `--min-rounds N` | verification rounds per run, however short (default 6) |
| `--evidence DIR` | where the live pages are kept (default: `evidence/` next to the database) |
| `--db FILE` | another database (default: `PRESALE_DB` in `.env`, else `data/presales.sqlite`) |
| `-v` | debug logging |

Single steps: `discover`, `plan`, `snapshot [--resume]`, `verify` (one live check of the last 36 hours; exit 1 on any failure), `report --out DIR [--public]`. `report` rebuilds from the database without touching the site; `--public` builds the publishable version (no theater names or showing ids, with a "How to read this" section). From Python:

```python
from presale_tracker import Settings, run
result = run(Settings(theaters="config/theaters.amc.csv"))
print(result.stats, result.report_dir, result.headline)
```

**Keep the database out of synced folders.** A 13-hour run writes to SQLite all day, and OneDrive or Dropbox syncing it can lock it or create conflict copies. Set `PRESALE_DB` in `.env` to a local path such as `C:\data\presales.sqlite`.

### Scheduling

Example cron entry, 00:15 UTC:

```
15 0 * * * cd /path/to/repo && .venv/bin/presale-tracker run
```

On Windows, create a Task Scheduler task: **Action** `.venv\Scripts\presale-tracker.exe` with argument `run`, "Start in" the repo folder. **Triggers:** daily at 00:15 UTC plus a catch-up later in the day (it only fills in what a stopped run missed). **Settings:** do not start a new instance, wake the computer to run, run as soon as possible after a missed start, a time limit of about 23 hours.

![The scheduled task and the data folder (paths shortened)](docs/images/02-scheduled-task.png)

## Data model

SQLite, in [`db.py`](src/presale_tracker/db.py):

| Table | Holds |
|---|---|
| `theaters`, `showings` | the sample, and each showing's film, start, format, status and first-seen date |
| `snapshots` | one row per showing per read: `seats_total`, `seats_sold`, price range, `sold_out`, flags in `extra` |
| `runs` | each run's planned/ok/failed/request counts and verification rounds |
| `verifications` | every live re-read: kind (`recent`, `sample`, `soldout`, `suspect`, `recheck`), stored vs live values, verdict, action taken |
| `quarantine` | snapshots excluded from every analysis, with the reason |

## What it measures

For every showing, once a day: seats on sale vs taken, format (standard, IMAX / IMAX 70mm, other premium), and ticket price range.

| Metric | Why |
|---|---|
| **Sell-through %** (sold ÷ on sale) | The main number. Raw seats sold mostly measures screen count. |
| **Seats sold per showing** | Demand per screen, independent of how many showings each film got. |
| **Matched-theater gap** | Only theaters that sell *both* films, so one chain's booking choices don't skew the result. |
| **Daily gap** | How the difference between the films moves over time. |
| **Sold-out showings** | Counted separately. A sold-out show with no earlier capture has no known capacity, so it can't be in sell-through %. |

Breakdowns: by country, chain, city, format and show date. Private-rental listings (a whole auditorium booked by one group) are left out.

## What it does *not* measure

- **It's a sample, not a census.** 93 AMC cinemas in 10 US metros (92 had showings of either film), no other chain.
- **Tracking starts on 1 Dec.** Doomsday tickets went on sale in July; earlier sales are in the totals but not in the daily curve.
- **The formats aren't equal.** Dune has IMAX to itself for its first three weeks. Compare formats separately.
- **A taken seat isn't always a sold seat.** Blocked seats, house seats and other people's temporary holds can all look taken.
- **It isn't a box-office forecast.** It's a snapshot of advance demand.

## Ground rules

Enforced in code, not just written here:

- **Read-only.** GET only, and no URLs that look like seat-hold or checkout endpoints.
- **No sign-in, no seat selected.** Only pages any visitor can see. A chain is only added if opening its seat map creates no hold ([`docs/ADDING_A_CHAIN.md`](docs/ADDING_A_CHAIN.md)).
- **Low request rate.** At most one request start per site every 3 seconds, with jitter and backoff, across all workers.
- **Only aggregates are published.** No raw seat maps or per-showing dumps. Verification evidence stays in a private `evidence/` folder and the daily `reports/` folder (which names re-checked showings) is git-ignored. What gets published comes from `presale-tracker report --public --out results/<date>`.

## Chains

| Chain | Status |
|---|---|
| AMC | Working. Verified 27 Nov 2026 ([`docs/ADDING_A_CHAIN.md`](docs/ADDING_A_CHAIN.md)) |
| Regal, Cinemark, ODEON, Cineworld, Vue | Not checked yet |

## Layout

```
src/presale_tracker/
  pipeline.py    discover, snapshot, plan, report, and run (all of them in order)
  cli.py         command line: presale-tracker run / discover / snapshot / verify / plan / report
  config.py      defaults, Settings, .env loading, theater list
  logs.py        logging, with API keys masked
  models.py      Theater, Showing, SeatSnapshot
  fetch.py       read-only, rate-limited HTTP client
  runguard.py    one run at a time, keep the machine awake
  db.py          SQLite schema, quarantine
  integrity.py   flags, live-vs-stored comparison rules, hindsight audit, daily verdict
  verify.py      live verification rounds: which snapshots to reread, concurrency, evidence
  analysis.py    sell-through, matched theaters, daily gap
  report.py      CSVs + charts
  htmlreport.py  report.html and its PNG screenshot
  chains/
    base.py      adapter interface
    fixture.py   offline adapter used by tests
    amc.py       AMC (verified)
    live.py      Regal, Cinemark, ODEON, Cineworld, Vue (stubs until verified)
docs/            METHODOLOGY.md, ADDING_A_CHAIN.md, images/
results/         published reports, one folder per date (aggregates only)
tests/           pytest suite and fixture pages
```

## Tools used

- **Python** (3.10+ declared, tested on 3.13), **httpx**, **pandas**, **matplotlib**, **SQLite**, **pytest**
- **ScrapeOps** proxy API for the requests (any HTTP proxy works: set `SCRAPER_PROXY_URL`)
- **Microsoft Edge or Google Chrome**, optional, only to screenshot the HTML report

## Contributing

Corrections to the method are the most useful thing you can send. Second most useful: a verified adapter for another chain, or a country outside the US.

## Licence

MIT. Data published in `results/` is aggregate only. Film titles belong to their studios; this project isn't affiliated with any studio or cinema chain.
