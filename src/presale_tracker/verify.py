"""Live verification: while a run goes on, reread public seat pages and compare them
with what was stored a while ago.

A round picks, from the snapshots this run has stored so far:

* the newest 3 ("recent"): a live read seconds or minutes later must match closely,
  which tests the read-and-parse path itself;
* every snapshot flagged on capture as a suspect "sold out" ("suspect");
* one sold-out snapshot ("soldout"), because sold-out pages are the easiest to get wrong;
* a few random others, spread over both films ("sample").

Rounds start when `every_s` (2 hours) has passed since the last one, or when the run has
moved on by 1/`min_rounds` of its length, whichever is first, once early on (after about 40
snapshots, to catch a systematic fault fast) and once more after everything else. A short
run still gets its rounds, so every run, long or short, is checked at least `min_rounds`
times.

The live reads run in their own small thread pool, at the same time as the main pass, but
through the same PoliteClient: they queue behind the same per-site spacing, so verifying
never makes the run faster or ruder, it adds about 0.3% to the requests. All database
work happens on the thread that calls `tick`, never in the pool.

If a live read disagrees badly with the stored value, a second live read decides:

* the recheck agrees with the stored value   -> the first live read was the odd one out;
* the two live reads agree with each other   -> the stored value was wrong: quarantined
  (kept, left out of every analysis) and replaced by the live read;
* all three disagree                         -> the page is unstable; flagged, nothing changed.

The live pages are kept, gzipped, in a private evidence folder outside the repository.
"""
from __future__ import annotations

import gzip
import json
import logging
import random
import time
from collections import Counter, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import db, integrity
from .integrity import Obs, compare, obs_of
from .models import SeatSnapshot, Showing

log = logging.getLogger("presale_tracker")


@dataclass(frozen=True)
class VerifyConfig:
    every_s: float = 2 * 3600.0     # a round at least this often (wall clock)
    min_rounds: int = 6             # rounds each run completes, however short it is
    recent: int = 3                 # newest stored snapshots reread each round
    sample: int = 3                 # random others reread each round
    suspects: int = 10              # at most this many flagged snapshots reread per round
    workers: int = 3                # live reads in flight at once
    early_after: int = 40           # first round once this many snapshots are stored
    settle_s: float = 300.0         # a sampled or flagged snapshot is this old before it is reread
    final_wait_s: float = 900.0     # longest wait for the last round
    evidence_dir: Path | None = None


@dataclass
class Stored:
    """A snapshot this run stored, kept in memory so rounds need no database scan."""
    showing: Showing
    captured_at: str
    obs: Obs
    flags: tuple[str, ...]
    t: float                        # clock() when it was stored

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.showing.chain, self.showing.showing_id, self.captured_at)


@dataclass
class Job:
    kind: str                       # recent | suspect | soldout | sample | recheck
    item: Stored
    round_no: int
    parent_vid: int | None = None   # recheck: the verification row it settles
    first: tuple[SeatSnapshot, integrity.Verdict] | None = None   # recheck: the first live read


def _seconds_between(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Verifier:
    def __init__(self, conn, adapters: dict, cfg: VerifyConfig, run_id: str, planned: int,
                 clock: Callable[[], float] = time.time, rng: random.Random | None = None) -> None:
        self.conn = conn
        self.ads = adapters
        self.cfg = cfg
        self.run_id = run_id
        self.planned = planned
        self.clock = clock
        self.rng = rng or random.Random()
        self.target = integrity.rounds_target(planned, cfg.min_rounds)
        self.step = max(1, planned // max(self.target, 1))   # progress between rounds
        self.stored: list[Stored] = []
        self.checked: set[tuple[str, str, str]] = set()
        self.jobs: dict[Future, Job] = {}
        self.open: dict[int, int] = {}                       # round -> reads still outstanding
        self.round_counts: dict[int, Counter] = defaultdict(Counter)
        self.rounds_started = 0
        self.rounds_done = 0
        self.last_round_at = clock()
        self.done_at_last_round = 0
        self.counts: Counter = Counter()                     # verdicts of first reads
        self.quarantined = 0
        self.pool = ThreadPoolExecutor(max_workers=max(1, cfg.workers), thread_name_prefix="verify")

    # --- called from the main loop ---------------------------------------------

    def record(self, snap: SeatSnapshot) -> None:
        """Remember a snapshot the run has just stored (after capacity fill and flags)."""
        self.stored.append(Stored(snap.showing, snap.captured_at, obs_of(snap),
                                  tuple(snap.extra.get("flags") or ()), self.clock()))

    def tick(self, done: int) -> None:
        """Collect finished live reads; start a round if one is due. `done` = seat maps finished so far."""
        self._harvest()
        if self._due(done):
            self._start_round(final=False, done=done)

    def load_recent(self, hours: float = 36.0) -> int:
        """Fill the pool from the database (snapshots of the last `hours`), for a standalone
        `verify` that isn't part of a run. Returns how many were loaded."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        shows = {(s.chain, s.showing_id): s for s in db.load_showings(self.conn)}
        rows = self.conn.execute(
            f"""SELECT sn.chain, sn.showing_id, sn.captured_at, sn.seats_total, sn.seats_sold, sn.sold_out,
                       sn.price_min, sn.extra
                FROM snapshots sn WHERE sn.captured_at >= ? AND {db._NOT_QUARANTINED}
                ORDER BY sn.captured_at""", (cutoff,)).fetchall()
        for chain, sid, at, total, sold, so, price, extra in rows:
            show = shows.get((chain, sid))
            if show is None or chain not in self.ads:
                continue
            flags = tuple((json.loads(extra).get("flags") if extra else None) or ())
            self.stored.append(Stored(show, at, Obs(total, sold, bool(so), price), flags,
                                      self.clock() - 2 * self.cfg.settle_s))
        return len(self.stored)

    def run_once(self) -> bool:
        """One round now, waiting for it to finish. False if there was nothing to check."""
        started = self._start_round(final=True, done=0)
        self._wait(time.time() + self.cfg.final_wait_s)
        return started

    def finish(self) -> None:
        """The last round, after the main pass and its retries; waits for it to finish."""
        deadline = time.time() + self.cfg.final_wait_s
        self._wait(deadline)
        self._start_round(final=True, done=self.planned)
        self._wait(deadline)
        if self.open:
            log.warning("verification: %d live read(s) still outstanding after %ds; leaving them",
                        sum(self.open.values()), self.cfg.final_wait_s)

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    # --- scheduling ------------------------------------------------------------

    def _due(self, done: int) -> bool:
        if self.open:                                         # one round at a time
            return False
        if self.rounds_started == 0 and done >= min(self.cfg.early_after, self.step):
            return True                                       # catch a systematic fault early
        if self.clock() - self.last_round_at >= self.cfg.every_s:
            return True
        return (self.rounds_started < self.target - 1
                and done - self.done_at_last_round >= self.step)

    def _start_round(self, final: bool, done: int) -> bool:
        picks = self._select(final)
        if not picks:
            return False
        self.rounds_started += 1
        n = self.rounds_started
        self.last_round_at = self.clock()
        self.done_at_last_round = done
        self.open[n] = 0
        for kind, item in picks:
            self.checked.add(item.key)
            self._submit(Job(kind, item, n))
        log.info("verification round %d%s: rereading %d public page(s) (%s)", n, " (final)" if final else "",
                 len(picks), ", ".join(f"{c} {k}" for k, c in Counter(k for k, _ in picks).items()))
        return True

    def _select(self, final: bool) -> list[tuple[str, Stored]]:
        cfg, now = self.cfg, self.clock()
        fresh = [it for it in self.stored if it.key not in self.checked]
        picks: list[tuple[str, Stored]] = []
        used: set[tuple[str, str, str]] = set()

        def add(kind: str, it: Stored) -> bool:
            if it.key in used:
                return False
            used.add(it.key)
            picks.append((kind, it))
            return True

        def settled(it: Stored) -> bool:
            return final or now - it.t >= cfg.settle_s

        n = 0
        for it in reversed(fresh):                            # newest first
            if n >= cfg.recent:
                break
            n += add("recent", it)
        n = 0
        for it in fresh:
            if n >= cfg.suspects:
                break
            if "sold_out_jump" in it.flags and settled(it):
                n += add("suspect", it)
        so = [it for it in fresh if it.obs.sold_out and it.key not in used and settled(it)]
        if so:
            add("soldout", self.rng.choice(so))
        pool = [it for it in fresh if it.key not in used and settled(it)] \
            or [it for it in fresh if it.key not in used]
        by_film: dict[str, list[Stored]] = defaultdict(list)
        for it in pool:
            by_film[it.showing.film].append(it)
        films = list(by_film)
        self.rng.shuffle(films)
        k = 0
        while k < cfg.sample and any(by_film.values()):
            for f in films:
                if k >= cfg.sample:
                    break
                if by_film[f]:
                    k += add("sample", by_film[f].pop(self.rng.randrange(len(by_film[f]))))
        return picks

    # --- live reads --------------------------------------------------------------

    def _submit(self, job: Job) -> None:
        showing = job.item.showing
        self.jobs[self.pool.submit(self.ads[showing.chain].seat_snapshot_with_page, showing)] = job
        self.open[job.round_no] = self.open.get(job.round_no, 0) + 1

    def _wait(self, deadline: float) -> None:
        while self.open and time.time() < deadline:
            self._harvest()
            if self.open:
                time.sleep(0.05)

    def _harvest(self) -> None:
        for fut in [f for f in self.jobs if f.done()]:
            job = self.jobs.pop(fut)
            try:
                self._complete(job, fut)
            except Exception:                                 # verification must never stop the run
                log.exception("verification bookkeeping failed for %s/%s (ignored)",
                              job.item.showing.chain, job.item.showing.showing_id)
            finally:
                self._job_done(job.round_no)

    def _job_done(self, n: int) -> None:
        self.open[n] -= 1
        if self.open[n] > 0:
            return
        del self.open[n]
        self.rounds_done += 1
        c = self.round_counts[n]
        log.info("verification round %d done: %d checked, %d agree, %d warn, %d fail, %d unread%s",
                 n, c["ok"] + c["warn"] + c["fail"] + c["error"], c["ok"], c["warn"], c["fail"], c["error"],
                 f", {c['quarantined']} quarantined" if c["quarantined"] else "")
        db.update_run(self.conn, self.run_id, rounds=self.rounds_done)

    def _complete(self, job: Job, fut: Future) -> None:
        item, exc = job.item, fut.exception()
        if exc is not None:
            if job.kind == "recheck":
                db.update_verification(self.conn, job.parent_vid, "warn",
                                       f"{job.first[1].reason}; the recheck could not be read ({_short(exc)})",
                                       "unresolved")
                self.round_counts[job.round_no]["fail"] -= 1
                self.round_counts[job.round_no]["warn"] += 1
                return
            self._record(job, None, "error", f"live read failed: {_short(exc)}", 0.0)
            self.counts["error"] += 1
            self.round_counts[job.round_no]["error"] += 1
            return
        snap, page = fut.result()
        self._keep_evidence(job, snap, page)
        gap = _seconds_between(item.captured_at, snap.captured_at)
        suspect = "sold_out_jump" in item.flags
        verdict = compare(item.obs, obs_of(snap), gap, suspect=suspect)
        if job.kind == "recheck":
            self._arbitrate(job, snap, verdict, gap)
            return
        vid = self._record(job, snap, verdict.status, verdict.reason, gap)
        self.counts[verdict.status] += 1
        self.round_counts[job.round_no][verdict.status] += 1
        if verdict.status != "ok":
            log.warning("verify %s/%s (%s): %s: %s", item.showing.chain, item.showing.showing_id,
                        job.kind, verdict.status, verdict.reason)
        if verdict.status == "fail":
            self._submit(Job("recheck", item, job.round_no, vid, (snap, verdict)))

    def _arbitrate(self, job: Job, second: SeatSnapshot, vs_stored: integrity.Verdict, gap: float) -> None:
        item = job.item
        first, first_verdict = job.first
        self._record(job, second, vs_stored.status, vs_stored.reason, gap)
        if vs_stored.status != "fail":
            reason = f"{first_verdict.reason}; the recheck sided with the stored value"
            db.update_verification(self.conn, job.parent_vid, "warn", reason, "live_outlier")
            self.round_counts[job.round_no]["fail"] -= 1
            self.round_counts[job.round_no]["warn"] += 1
            return
        two_live = integrity.compare(obs_of(first), obs_of(second),
                                     _seconds_between(first.captured_at, second.captured_at))
        if two_live.status != "fail":
            self._replace_stored(item, second, first_verdict.reason)
            db.update_verification(self.conn, job.parent_vid, "fail", first_verdict.reason, "quarantined")
            self.round_counts[job.round_no]["quarantined"] += 1
        else:
            reason = f"{first_verdict.reason}; two more live reads disagree with each other too"
            db.update_verification(self.conn, job.parent_vid, "warn", reason, "unstable")
            self.round_counts[job.round_no]["fail"] -= 1
            self.round_counts[job.round_no]["warn"] += 1

    def _replace_stored(self, item: Stored, live: SeatSnapshot, reason: str) -> None:
        """Two live reads agree and the stored value does not: quarantine it, keep the live read."""
        from .pipeline import fill_sold_out_capacity           # (imported here: pipeline imports this module)
        db.quarantine(self.conn, item.showing.chain, item.showing.showing_id, item.captured_at,
                      f"verification: {reason}", _utc_now())
        if live.captured_at <= item.captured_at:               # never share a key with the row just quarantined
            bumped = datetime.fromisoformat(item.captured_at) + timedelta(seconds=1)
            live = replace(live, captured_at=bumped.isoformat(timespec="seconds"))
        snap = fill_sold_out_capacity(self.conn, live)
        db.insert_snapshot(self.conn, replace(
            snap, extra={**snap.extra, "recaptured_by": "verification", "replaces": item.captured_at}))
        self.quarantined += 1
        log.warning("%s/%s: stored read of %s was wrong (%s); replaced by the live read",
                    item.showing.chain, item.showing.showing_id, item.captured_at, reason)

    # --- bookkeeping -----------------------------------------------------------------

    def _record(self, job: Job, live: SeatSnapshot | None, verdict: str, reason: str, gap: float) -> int:
        item, o = job.item, job.item.obs
        return db.insert_verification(
            self.conn, run_id=self.run_id, round=job.round_no, checked_at=_utc_now(), kind=job.kind,
            chain=item.showing.chain, showing_id=item.showing.showing_id, stored_at=item.captured_at,
            stored_total=o.total, stored_sold=o.sold, stored_sold_out=int(o.sold_out),
            live_total=None if live is None else live.seats_total,
            live_sold=None if live is None else live.seats_sold,
            live_sold_out=None if live is None else int(live.sold_out),
            gap_seconds=gap, verdict=verdict, reason=reason or None, action="none")

    def _keep_evidence(self, job: Job, snap: SeatSnapshot, page: str | None) -> None:
        d = self.cfg.evidence_dir
        if d is None or not page:
            return
        try:
            folder = Path(d) / snap.captured_at[:10]
            folder.mkdir(parents=True, exist_ok=True)
            name = (f"{snap.captured_at[11:19].replace(':', '')}-{job.item.showing.chain}-"
                    f"{job.item.showing.showing_id}-{job.kind}.html.gz")
            with gzip.open(folder / name, "wb", compresslevel=6) as f:
                f.write(page.encode("utf-8"))
        except OSError as e:                                   # evidence is a bonus, never a reason to stop
            log.warning("could not keep evidence page: %s", e)


def _short(e: BaseException, n: int = 160) -> str:
    s = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    return s if len(s) <= n else s[: n - 1] + "…"
