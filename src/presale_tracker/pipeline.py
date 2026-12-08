"""The four steps (discover, snapshot, plan, report) and `run`, which chains them.

Use from Python:

    from presale_tracker import Settings, run
    result = run(Settings(theaters="config/theaters.amc.csv"))
    print(result.report_dir, result.headline)

or from the command line: `presale-tracker run`.
"""
from __future__ import annotations

import dataclasses
import logging
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from itertools import zip_longest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import analysis, db, integrity, report
from .chains import get_adapter
from .config import DEFAULT_WORKERS, OPENING_WEEKEND, Settings, evidence_dir, proxy_configured, read_theaters
from .fetch import PoliteClient, ProxyAuthError
from .models import Theater
from .verify import Verifier, VerifyConfig

# A run whose first this-many seat maps all fail has a systematic problem (a page format
# change, the network down). It stops instead of failing the other thousands the same way.
EARLY_FAILURES_STOP = 60

log = logging.getLogger("presale_tracker")

# Seconds per seat-map request seen through a proxy API before any run has
# been timed (measured 29 Nov 2026: ~9 s average, 4-17 s range).
PROXY_SECONDS_PER_REQUEST = 9.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> str:
    return _now().date().isoformat()


# --- running requests in parallel ---------------------------------------------

def parallel(fn, items: list, workers: int):
    """Yield (item, result, error) as each call finishes, `workers` at a time.

    Only the network calls run in worker threads. The caller handles results
    (and all database writes) on its own thread, because a SQLite connection
    can't be shared between threads. Politeness doesn't depend on `workers`:
    the shared PoliteClient spaces request starts per site regardless.
    On Ctrl-C, queued calls are cancelled; what finished is already saved.
    """
    if workers <= 1 or len(items) <= 1:
        for it in items:
            try:
                yield it, fn(it), None
            except Exception as e:
                yield it, None, e
        return
    ex = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fetch")
    try:
        pending = {ex.submit(fn, it): it for it in items}
        while pending:
            # a short timeout keeps Ctrl-C responsive on Windows
            done, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for f in done:
                it = pending.pop(f)
                e = f.exception()
                yield it, (None if e else f.result()), e
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _adapters(chains, client) -> dict:
    return {c: get_adapter(c, client) for c in sorted(set(chains))}


# --- discover ---------------------------------------------------------------

def discover(conn, theaters: list[Theater], interval: float = 3.0, workers: int = DEFAULT_WORKERS) -> int:
    """Find opening-weekend showings at each theater and store them. Returns the count."""
    db.upsert_theaters(conn, theaters)
    total = 0
    with PoliteClient(min_interval=interval) as client:
        ads = _adapters((t.chain for t in theaters), client)

        def work(t):
            return ads[t.chain].list_showings(t, OPENING_WEEKEND)

        for t, shows, err in parallel(work, theaters, workers):
            if isinstance(err, ProxyAuthError):
                raise err                   # last_discover not set: next run tries again
            if isinstance(err, NotImplementedError):
                log.warning("%s", err)
            elif err:  # keep going; one theater failing shouldn't stop the run
                log.error("%s/%s: %s", t.chain, t.theater_id, err)
            else:
                total += db.upsert_showings(conn, shows)
                log.info("%s %s: %d showings", t.chain, t.name, len(shows))
    db.set_meta(conn, "last_discover", _now().isoformat(timespec="seconds"))
    log.info("discovered %d showings", total)
    return total


def needs_discover(conn, theaters: list[Theater], max_age_days: int) -> bool:
    """True if there are no showings yet, the theater list gained a cinema,
    or the last discover is older than `max_age_days`."""
    if not db.load_showings(conn):
        return True
    known = {tuple(r) for r in conn.execute("SELECT chain, theater_id FROM theaters")}
    if any((t.chain, t.theater_id) not in known for t in theaters):
        return True
    last = db.get_meta(conn, "last_discover")
    if last is None:
        return False   # database from before this was tracked; showings exist, so don't force it
    return _now() - datetime.fromisoformat(last) > timedelta(days=max_age_days)


# --- snapshot ---------------------------------------------------------------

@dataclass
class SnapshotStats:
    attempted: int = 0
    ok: int = 0
    failed: int = 0
    sold_out: int = 0
    unknown_capacity: int = 0
    skipped: int = 0          # already captured today
    retried: int = 0          # failed on the first pass, tried once more at the end
    seconds: float = 0.0
    stopped: str = ""         # why the run stopped early (proxy kept rejecting the key)
    flagged: int = 0          # stored with a note about something odd (integrity.flag_snapshot)
    rounds: int = 0           # live verification rounds completed
    quarantined: int = 0      # stored snapshots found wrong and left out of the analysis

    def __str__(self) -> str:
        s = (f"{self.ok} ok ({self.sold_out} sold out, {self.unknown_capacity} of those with "
             f"unknown capacity), {self.failed} failed")
        if self.retried:
            s += f" ({self.retried} retried)"
        s += f", {self.skipped} already done today" if self.skipped else ""
        return s + (f"; STOPPED EARLY, {self.attempted - self.ok - self.failed} not tried"
                    if self.stopped else "")


def snapshot(conn, interval: float = 3.0, chain: str | None = None, limit: int | None = None,
             skip_done_today: bool = False, workers: int = DEFAULT_WORKERS,
             retry: bool = True, verify: VerifyConfig | None = None) -> SnapshotStats:
    """Read the seat map of every known showing once.

    Seat maps that fail (timeouts, a Queue-it page, a proxy error) are tried
    once more after everything else, when a passing problem has usually cleared.

    With `verify`, public pages are also reread live while this goes on and compared
    with what was stored (verify.py), and "sold out" reads that the next read of the
    same showing contradicts are quarantined (integrity.py). Verification never stops
    the run: if it fails, the run carries on without it."""
    shows = db.load_showings(conn, chain)
    stats = SnapshotStats()
    if skip_done_today:
        done = db.captured_on(conn, _today())
        before = len(shows)
        shows = [s for s in shows if (s.chain, s.showing_id) not in done]
        stats.skipped = before - len(shows)
    if limit:
        shows = spread_by_film(shows)[:limit]
    stats.attempted = len(shows)
    run_id = _now().isoformat(timespec="seconds")
    start = last_progress = time.monotonic()
    verifier: Verifier | None = None
    vref: Verifier | None = None        # verifier.rounds_done etc., even if verification was dropped
    requests = 0
    try:
        with PoliteClient(min_interval=interval) as client:
            ads = _adapters((s.chain for s in shows), client)
            if shows:
                db.start_run(conn, run_id, len(shows),
                             integrity.rounds_target(len(shows), verify.min_rounds) if verify else 0)
                if verify:
                    verifier = vref = Verifier(conn, ads, verify, run_id, len(shows))
            said_once: set[str] = set()

            def work(s):
                return ads[s.chain].seat_snapshot(s)

            def save(s, snap) -> None:
                snap = fill_sold_out_capacity(conn, snap)
                flags = integrity.flag_snapshot(snap, db.last_snapshot(conn, s.chain, s.showing_id))
                snap = integrity.with_flags(snap, flags)
                db.insert_snapshot(conn, snap)
                stats.ok += 1
                if flags:
                    stats.flagged += 1
                    # "page named no showtime id" would repeat on every page if the format changed
                    for f in flags:
                        if f != "id_unconfirmed" or f not in said_once:
                            log.warning("%s/%s: stored, but flagged: %s", s.chain, s.showing_id, f)
                        said_once.add(f)
                if snap.sold_out:
                    stats.sold_out += 1
                    if snap.seats_total is None:
                        stats.unknown_capacity += 1
                        log.warning("%s/%s: sold out, capacity unknown (no earlier snapshot)",
                                    s.chain, s.showing_id)
                if verifier is not None:
                    verifier.record(snap)

            again = []
            for i, (s, snap, err) in enumerate(parallel(work, shows, workers), 1):
                try:
                    if err:
                        raise err
                    save(s, snap)
                except ProxyAuthError as e:
                    stats.stopped = str(e)
                    break                       # pending work is cancelled; done seat maps are saved
                except NotImplementedError as e:
                    stats.failed += 1
                    log.error("%s/%s: %s", s.chain, s.showing_id, e)
                except Exception as e:
                    if retry:
                        again.append(s)
                        log.warning("%s/%s: %s (will retry at the end)", s.chain, s.showing_id, e)
                    else:
                        stats.failed += 1
                        log.error("%s/%s: %s", s.chain, s.showing_id, e)
                if not stats.ok and len(again) + stats.failed >= EARLY_FAILURES_STOP:
                    stats.stopped = (f"the first {EARLY_FAILURES_STOP} seat maps all failed, so the run stopped "
                                     f"instead of failing the rest the same way (see the errors above)")
                    log.error("%s", stats.stopped)
                    break
                verifier = _verify_step(verifier, "tick", i)
                now = time.monotonic()
                if i < len(shows) and (i % 25 == 0 or now - last_progress > 300):
                    last_progress = now
                    eta = (now - start) / i * (len(shows) - i)
                    log.info("progress: %d/%d seat maps, about %s left", i, len(shows), _hm(eta))

            if again and not stats.stopped:
                stats.retried = len(again)
                log.info("retrying %d seat maps that failed", len(again))
                for s, snap, err in parallel(work, again, workers):
                    try:
                        if err:
                            raise err
                        save(s, snap)
                    except ProxyAuthError as e:
                        stats.stopped = str(e)
                        break
                    except Exception as e:
                        stats.failed += 1
                        log.error("%s/%s: %s (failed twice)", s.chain, s.showing_id, e)
            if not stats.stopped:
                verifier = _verify_step(verifier, "finish")     # last round, once everything is stored
                try:
                    stats.quarantined += len(integrity.audit_reversals(conn))
                except Exception:
                    log.exception("checking sold-out reads against the next read failed (ignored)")
            if vref is not None:
                stats.rounds = vref.rounds_done
                stats.quarantined += vref.quarantined
            latency, requests = client.seconds_per_request, client.requests_made
    finally:
        if vref is not None:
            vref.close()
    stats.seconds = time.monotonic() - start
    if shows:
        db.update_run(conn, run_id, finished_at=_now().isoformat(timespec="seconds"), ok=stats.ok,
                      failed=stats.failed, requests=requests, rounds=stats.rounds,
                      stopped=stats.stopped or None)
    if latency:   # proxy response time per request, independent of `workers`
        db.set_meta(conn, "seconds_per_request", f"{latency:.2f}")
    log.info("snapshots: %s", stats)
    return stats


def verify_now(conn, interval: float, cfg: VerifyConfig | None, chain: str | None = None) -> list[dict]:
    """One live verification round, outside a run: reread public pages for the newest
    snapshots (last 36 hours) and compare. Returns one dict per check, [] if there was
    nothing to check."""
    cfg = cfg or VerifyConfig()
    shows = db.load_showings(conn, chain)
    if not shows:
        return []
    run_id = _now().isoformat(timespec="seconds")
    with PoliteClient(min_interval=interval) as client:
        ads = _adapters((s.chain for s in shows), client)
        db.start_run(conn, run_id, 0, 0)
        v = Verifier(conn, ads, cfg, run_id, planned=0)
        try:
            if not v.load_recent() or not v.run_once():
                return []
        finally:
            v.close()
        db.update_run(conn, run_id, finished_at=_now().isoformat(timespec="seconds"),
                      requests=client.requests_made, rounds=v.rounds_done)
    return [{"kind": r[0], "showing_id": r[1], "stored": integrity._fmt_counts(r[2], r[3]),
             "live": integrity._fmt_counts(r[4], r[5]), "verdict": r[6], "reason": r[7], "action": r[8]}
            for r in conn.execute(
                """SELECT kind, showing_id, stored_total, stored_sold, live_total, live_sold, verdict, reason, action
                   FROM verifications WHERE run_id = ? ORDER BY id""", (run_id,))]


def _verify_step(v: Verifier | None, step: str, *args) -> Verifier | None:
    """Run one verifier step. If it raises, say so, drop verification and let the run go on."""
    if v is None:
        return None
    try:
        getattr(v, step)(*args)
        return v
    except Exception:
        log.exception("verification failed at '%s'; the run carries on without it", step)
        v.close()
        return None


def spread_by_film(shows: list) -> list:
    """Alternate films (D1, U1, D2, U2, ...) so a `limit` covers both, not just the first."""
    groups: dict[str, list] = {}
    for s in shows:
        groups.setdefault(s.film, []).append(s)
    return [s for row in zip_longest(*groups.values()) for s in row if s is not None]


def fill_sold_out_capacity(conn, snap):
    """A sold-out page usually has no seat map. Use the showing's capacity from
    its last snapshot so it counts as 100% sold rather than dropping out."""
    if not snap.sold_out or snap.seats_total is not None:
        return snap
    cap = db.last_capacity(conn, snap.showing.chain, snap.showing.showing_id)
    if cap is None:
        return snap
    return dataclasses.replace(snap, seats_total=cap, seats_sold=cap,
                               extra={**snap.extra, "capacity_source": "last_snapshot"})


# --- plan -------------------------------------------------------------------

def plan(conn, chain: str | None = None, interval: float = 3.0,
         workers: int = DEFAULT_WORKERS) -> str | None:
    """Text estimate of one daily snapshot run, or None if nothing is discovered yet."""
    shows = db.load_showings(conn, chain)
    if not shows:
        return None
    by_film = Counter((s.chain, s.film) for s in shows)
    theaters = len({(s.chain, s.theater_id) for s in shows})
    total = len(shows)
    secs, per, basis = estimate(conn, total, interval, workers)
    lines = [f"theaters with showings: {theaters}"]
    lines += [f"  {c:10s} {f:20s} {n:6d} showings" for (c, f), n in sorted(by_film.items())]
    lines += [f"seat-map requests per snapshot run: {total}",
              f"estimated run time: ~{_hm(secs)} with {workers} workers, "
              f"{per:.1f}s per response ({basis})",
              f"days 1 Dec -> 17 Dec: {17 * total:,} requests in total (plus discover runs)"]
    return "\n".join(lines)


def seconds_per_request(conn, interval: float) -> tuple[float, str]:
    """Typical wait for one response: measured on the last run if there was one."""
    measured = db.get_meta(conn, "seconds_per_request")
    if measured:
        return float(measured), "measured on the last run"
    if proxy_configured():
        return PROXY_SECONDS_PER_REQUEST, "typical proxy-API speed"
    return 1.0, "guess"


def estimate(conn, n: int, interval: float, workers: int) -> tuple[float, float, str]:
    """(run seconds, seconds per response, basis) for `n` requests to one site.

    Two limits: `workers` responses in flight at once, and request starts to a
    site spaced `interval` apart (+ up to 50% jitter, so ~1.25x on average).
    Whichever is slower sets the pace, plus one wait for the last responses."""
    per, basis = seconds_per_request(conn, interval)
    if n <= 0:
        return 0.0, per, basis
    return n * max(per / max(workers, 1), interval * 1.25) + per, per, basis


# --- report -----------------------------------------------------------------

def build_report(conn, out: str | Path, public: bool = False, day: str | None = None) -> tuple[list[Path], dict]:
    """Write the report (aggregate CSVs, charts, the HTML page and its screenshot, the
    integrity section and the day-by-day record). Returns (files, integrity summary); no
    files if there are no snapshots yet. `public=True` writes the version that is safe to
    publish: no theater names or showing ids anywhere, and a "How to read this" section."""
    df = analysis.load_frame(conn)
    if day:                                                  # a past day: only what was known up to then
        df = df[df["capture_date"].astype(str) <= day]
    if df.empty:
        return [], {}
    day = str(df["capture_date"].max())                      # the UTC day this report is about
    summary = integrity.summarize(conn, day)
    shown = integrity.public_view(summary) if public else summary
    days = [r for r in integrity.by_day(conn) if r["day"] <= day]
    files = report.build(df, out, integrity=shown, by_day=days, public=public)
    return files, summary


def headline(conn) -> dict:
    """Matched-theater sell-through per film from the latest snapshots."""
    df = analysis.load_frame(conn)
    if df.empty:
        return {}
    h = analysis.head_to_head(analysis.matched_theaters(analysis.latest(df)))
    if h.empty:
        return {}
    row = h.iloc[0]
    return {k: (None if row[k] != row[k] else float(row[k]))   # NaN -> None
            for k in h.columns if k.startswith(("sell_through_pct__", "sold_out_showings__", "showings__"))}


# --- run: everything in order ------------------------------------------------

@dataclass
class RunResult:
    discovered: int | None              # None if discover was skipped
    stats: SnapshotStats
    report_dir: Path | None
    files: list[Path] = field(default_factory=list)
    headline: dict = field(default_factory=dict)
    ok: bool = True
    integrity: dict = field(default_factory=dict)       # integrity.summarize() for the report's day


def run(settings: Settings | None = None, *, fresh: bool = False, rediscover: bool = False) -> RunResult:
    """Daily job: discover (when due), snapshot every showing, write the report.

    Safe to rerun the same day: showings already captured today are skipped,
    so an interrupted run carries on where it stopped. `fresh=True` retakes them.
    """
    cfg = settings or Settings()
    theaters = read_theaters(cfg.theaters, cfg.chain, cfg.max_theaters)
    if not theaters:
        log.error("no theaters in %s", cfg.theaters)
        return RunResult(None, SnapshotStats(), None, ok=False)
    if not proxy_configured() and any(t.chain != "fixture" for t in theaters):
        log.warning("no SCRAPEOPS_API_KEY or SCRAPER_PROXY_URL set: requests go direct, "
                    "and cinema sites usually block that. Add one to .env.")

    conn = db.connect(cfg.db)
    discovered = None
    if rediscover or needs_discover(conn, theaters, cfg.rediscover_days):
        log.info("step 1/3: discover showings at %d theaters", len(theaters))
        try:
            discovered = discover(conn, theaters, cfg.interval, cfg.workers)
        except ProxyAuthError:
            return RunResult(None, SnapshotStats(), None, ok=False)
    else:
        log.info("step 1/3: discover skipped (last run under %d days ago)", cfg.rediscover_days)
    if not db.load_showings(conn, cfg.chain):
        log.error("no showings found; nothing to snapshot")
        return RunResult(discovered, SnapshotStats(), None, ok=False)

    todo = len(db.load_showings(conn, cfg.chain))
    if not fresh:
        todo -= len(db.captured_on(conn, _today()))
    todo = max(0, min(todo, cfg.limit or todo))
    secs, per, basis = estimate(conn, todo, cfg.interval, cfg.workers)
    log.info("step 2/3: snapshot %d seat maps with %d workers, about %s (%.0fs per response, %s)",
             todo, cfg.workers, _hm(secs), per, basis)
    stats = snapshot(conn, cfg.interval, cfg.chain, cfg.limit, skip_done_today=not fresh,
                     workers=cfg.workers, verify=verify_config(cfg))

    out = Path(cfg.reports) / _today()
    log.info("step 3/3: report -> %s", out)
    files, summary = build_report(conn, out)
    if summary:
        for line in integrity.render_text(summary).splitlines():
            log.info("%s", line)
    ok = (bool(files) and not (stats.attempted and stats.ok == 0) and not stats.stopped
          and summary.get("verdict") != "FAIL")
    return RunResult(discovered, stats, out if files else None, files, headline(conn), ok, summary)


def verify_config(cfg: Settings) -> VerifyConfig | None:
    """Verification settings for a run, or None if it is switched off."""
    if not cfg.verify:
        return None
    return VerifyConfig(every_s=cfg.verify_hours * 3600, min_rounds=cfg.min_rounds,
                        evidence_dir=evidence_dir(cfg.db, cfg.evidence))


def _hm(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 1:
        return "under 1m"
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"
