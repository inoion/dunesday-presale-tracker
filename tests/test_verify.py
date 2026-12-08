"""Live verification: scheduling, sampling, arbitration, quarantine, evidence, and the
promise that it can never stop a run. A fake adapter plays "the live site"; no network."""
import gzip
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from presale_tracker import analysis as A
from presale_tracker import db, integrity, pipeline
from presale_tracker.chains.base import REGISTRY, ChainAdapter
from presale_tracker.models import SeatSnapshot, Showing, Theater
from presale_tracker.verify import Verifier, VerifyConfig

STORED_AT = datetime(2026, 12, 4, 1, 0, 0, tzinfo=timezone.utc)


class Site:
    """What the live site says. `truth[sid]` is (total, sold, sold_out); `script[sid]` is a list of
    values (or exceptions) served first, one per read, before falling back to the truth."""

    def __init__(self):
        self.truth: dict[str, tuple] = {}
        self.script: dict[str, list] = {}
        self.reads: list[str] = []
        self.gate: threading.Event | None = None
        self._n = 0
        self._lock = threading.Lock()

    def read(self, showing):
        if self.gate is not None:
            self.gate.wait(10)
        with self._lock:
            self.reads.append(showing.showing_id)
            self._n += 1
            at = (STORED_AT + timedelta(minutes=1, seconds=5 * self._n)).isoformat(timespec="seconds")
            queue = self.script.get(showing.showing_id)
            value = queue.pop(0) if queue else self.truth[showing.showing_id]
        if isinstance(value, Exception):
            raise value
        total, sold, sold_out = value
        snap = SeatSnapshot(showing, at, total, sold, 20.0, 20.0, "USD", {"adult_price": 20.0, "page_id": "match"},
                            sold_out)
        return snap, f"<html>live page for {showing.showing_id}: {total} {sold}</html>"


class FakeAdapter(ChainAdapter):
    name = "amc"

    def __init__(self, site):
        self.site = site

    def list_showings(self, theater, dates):
        return []

    def seat_snapshot(self, showing):
        return self.site.read(showing)[0]

    def seat_snapshot_with_page(self, showing):
        return self.site.read(showing)


@pytest.fixture()
def env(tmp_path):
    conn = db.connect(tmp_path / "v.sqlite")
    db.upsert_theaters(conn, [Theater("amc", "x/y", "AMC X", "Austin", "US")])
    site = Site()
    return conn, site, tmp_path


def make(env, planned=10, **cfg):
    conn, site, tmp = env
    cfg.setdefault("settle_s", 0.0)
    cfg.setdefault("workers", 2)
    cfg.setdefault("evidence_dir", tmp / "evidence")
    run_id = "2026-12-04T01:00:00+00:00"
    db.start_run(conn, run_id, planned, integrity.rounds_target(planned, cfg.get("min_rounds", 6)))
    return Verifier(conn, {"amc": FakeAdapter(site)}, VerifyConfig(**cfg), run_id, planned)


FILMS = ("dune-part-three", "avengers-doomsday")


def film_of(sid):
    return FILMS[int(sid[-1]) % 2] if sid[-1].isdigit() else FILMS[0]


def store(env, v, sid, total, sold, sold_out=False, n=0, flags=(), film=None):
    """Store a snapshot the way the run does, and tell the verifier about it."""
    conn, site, _ = env
    show = Showing("amc", "x/y", film or film_of(sid), sid, "2026-12-18T20:00", "standard")
    conn.execute("INSERT OR IGNORE INTO showings (chain, showing_id, theater_id, film, starts_at, fmt) "
                 "VALUES ('amc', ?, 'x/y', ?, '2026-12-18T20:00', 'standard')", (sid, show.film))
    snap = SeatSnapshot(show, (STORED_AT + timedelta(seconds=n)).isoformat(timespec="seconds"), total, sold,
                        20.0, 20.0, "USD", {"adult_price": 20.0, **({"flags": list(flags)} if flags else {})}, sold_out)
    db.insert_snapshot(conn, snap)
    site.truth.setdefault(sid, (total, sold, sold_out))
    v.record(snap)
    return snap


def run_round(v):
    assert v._start_round(final=True, done=10)
    v._wait(time.time() + 10)
    assert not v.open


def rows(conn, where="1=1"):
    return conn.execute(f"SELECT kind, showing_id, verdict, action, reason FROM verifications WHERE {where} "
                        "ORDER BY id").fetchall()


# --- what a round checks ------------------------------------------------------------------------

def test_round_rereads_the_newest_three_plus_a_sample_and_all_agree(env):
    conn, site, tmp = env
    v = make(env, planned=40)
    for i in range(12):
        store(env, v, f"s{i}", 200, 10 * i, n=i)
    run_round(v)
    got = rows(conn)
    kinds = [r[0] for r in got]
    assert kinds.count("recent") == 3 and kinds.count("sample") == 3 and len(got) == 6
    assert {r[1] for r in got if r[0] == "recent"} == {"s11", "s10", "s9"}              # the newest three
    assert {r[2] for r in got} == {"ok"} and {r[3] for r in got} == {"none"}
    assert len({r[1] for r in got}) == 6                                                # nothing checked twice
    assert conn.execute("SELECT rounds FROM runs").fetchone()[0] == 1
    # samples cover both films when the pool has both
    films = {conn.execute("SELECT film FROM showings WHERE showing_id = ?", (r[1],)).fetchone()[0]
             for r in got if r[0] == "sample"}
    assert films == set(FILMS)


def test_live_pages_are_kept_as_gzipped_evidence(env):
    conn, site, tmp = env
    v = make(env, planned=5)
    store(env, v, "s1", 200, 40)
    run_round(v)
    files = list((tmp / "evidence").rglob("*.html.gz"))
    assert len(files) == 1 and files[0].parent.name == "2026-12-04" and "-amc-s1-recent" in files[0].name
    assert "live page for s1: 200 40" in gzip.open(files[0], "rt", encoding="utf-8").read()


def test_a_snapshot_is_never_checked_twice_in_a_run(env):
    conn, site, tmp = env
    v = make(env, planned=40)
    for i in range(5):
        store(env, v, f"s{i}", 200, 10, n=i)
    run_round(v)
    assert not v._start_round(final=True, done=10)                  # all five already checked: nothing left
    assert len(rows(conn)) == 5


# --- a stored value the live page contradicts ----------------------------------------------------

def test_wrong_stored_value_confirmed_by_two_live_reads_is_quarantined_and_replaced(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "s1", 200, 0, n=1)                                # stored: "sold 0"...
    site.truth["s1"] = (200, 120, False)                            # ...the page says 120 sold, both times
    run_round(v)
    first, recheck = rows(conn)
    assert (first[0], first[2], first[3]) == ("recent", "fail", "quarantined")
    assert recheck[0] == "recheck" and "sold seats rose" in first[4]
    # the stored read is quarantined (kept, excluded); the live read is stored in its place
    assert conn.execute("SELECT reason FROM quarantine").fetchone()[0].startswith("verification:")
    df = A.load_frame(conn)
    assert list(df["seats_sold"]) == [120]
    assert ("amc", "s1") in db.captured_on(conn, "2026-12-04")      # the showing still counts as captured today
    assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE extra LIKE '%recaptured_by%'").fetchone()[0] == 1
    assert v.quarantined == 1


def test_a_live_glitch_is_ruled_out_by_the_recheck(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "s1", 200, 50, n=1)
    site.script["s1"] = [(200, 0, False)]                           # the first live read is the odd one out
    run_round(v)
    first, recheck = rows(conn)
    assert (first[2], first[3]) == ("warn", "live_outlier") and "recheck sided with the stored value" in first[4]
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 0
    assert list(A.load_frame(conn)["seats_sold"]) == [50]


def test_three_different_answers_mean_an_unstable_page_and_nothing_changes(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "s1", 200, 50, n=1)
    site.script["s1"] = [(200, 0, False), (200, 150, False)]
    run_round(v)
    first, _ = rows(conn)
    assert (first[2], first[3]) == ("warn", "unstable")
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 0


def test_an_unreadable_live_page_is_recorded_not_raised(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "s1", 200, 50, n=1)
    store(env, v, "s2", 200, 50, n=2)
    site.script["s1"] = [RuntimeError("503 from proxy")]
    site.script["s2"] = [(200, 0, False), RuntimeError("503 from proxy")]       # mismatch, then the recheck fails
    run_round(v)
    got = {r[1]: r for r in rows(conn) if r[0] != "recheck"}
    assert got["s1"][2] == "error" and "503 from proxy" in got["s1"][4]
    assert got["s2"][2] == "warn" and got["s2"][3] == "unresolved"
    assert conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0] == 0


def test_false_sold_out_flagged_on_capture_is_reread_first_and_quarantined(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "ok1", 100, 10, n=1)
    store(env, v, "so", 117, 117, sold_out=True, n=2, flags=["sold_out_jump"])
    for i in range(8):
        store(env, v, f"f{i}", 100, 10, n=10 + i)                   # newer snapshots: "so" is not among the newest three
    site.truth["so"] = (119, 4, False)                              # the page has plenty of seats
    run_round(v)
    got = {r[1]: r for r in rows(conn) if r[0] != "recheck"}
    assert got["so"][0] == "suspect" and got["so"][2] == "fail" and got["so"][3] == "quarantined"
    assert not A.load_frame(conn).query("showing_id == 'so'")["sold_out"].any()


def test_a_real_sell_out_that_stays_sold_out_passes(env):
    conn, site, tmp = env
    v = make(env, planned=10)
    store(env, v, "so", 117, 117, sold_out=True, n=1, flags=["sold_out_jump"])
    site.truth["so"] = (None, None, True)                           # live page: sold out, no seat map
    run_round(v)
    assert [(r[0], r[2]) for r in rows(conn)] == [("recent", "ok")]


def test_one_sold_out_snapshot_is_spot_checked_each_round(env):
    conn, site, tmp = env
    v = make(env, planned=40)
    store(env, v, "so", 80, 80, sold_out=True, n=1)
    for i in range(10):
        store(env, v, f"f{i}", 100, 10, n=10 + i)
    run_round(v)
    assert "soldout" in {r[0] for r in rows(conn)}


# --- when rounds happen -------------------------------------------------------------------------------------

def drive(env, planned, cfg=None, seconds_per_item=0.0, **kw):
    """Feed a run item by item through tick(), then finish(), on a fake clock."""
    conn, site, tmp = env
    t = {"now": 1_000_000.0}
    cfg = VerifyConfig(settle_s=0.0, workers=2, evidence_dir=None, **(cfg or {}))
    run_id = "2026-12-04T01:00:00+00:00"
    db.start_run(conn, run_id, planned, integrity.rounds_target(planned, cfg.min_rounds))
    v = Verifier(conn, {"amc": FakeAdapter(site)}, cfg, run_id, planned, clock=lambda: t["now"])
    for i in range(1, planned + 1):
        store(env, v, f"s{i}", 200, i % 150, n=i % 3000)
        t["now"] += seconds_per_item
        v.tick(i)
        if v.open:
            v._wait(time.time() + 10)
    v.finish()
    return v


@pytest.mark.parametrize("planned", [150, 400])
def test_every_run_gets_at_least_six_rounds_even_when_it_is_short(env, planned):
    v = drive(env, planned)
    assert v.rounds_done >= 6 and v.rounds_done == v.rounds_started
    assert env[0].execute("SELECT rounds FROM runs").fetchone()[0] == v.rounds_done


def test_a_three_showing_run_gets_its_one_round(env):
    v = drive(env, 3)
    assert v.rounds_done == 1 and len(rows(env[0])) == 3


def test_long_runs_get_a_round_every_two_hours(env, monkeypatch):
    starts = []
    orig = Verifier._start_round

    def spy(self, final, done):
        started = orig(self, final, done)
        if started:
            starts.append((done, final))
        return started

    monkeypatch.setattr(Verifier, "_start_round", spy)
    # 600 showings at 30 s each is 5 hours: the early round, then one every 2 hours (240 items), then the final
    v = drive(env, 600, seconds_per_item=30.0, cfg={"min_rounds": 1})
    assert starts == [(40, False), (280, False), (520, False), (600, True)]
    assert v.rounds_done == 4


def test_the_first_round_comes_early_to_catch_a_systematic_fault(env):
    conn, site, tmp = env
    v = make(env, planned=15_000)
    for i in range(1, 41):
        store(env, v, f"s{i}", 200, 10, n=i)
        v.tick(i)
        if i < 40:
            assert v.rounds_started == 0
    assert v.rounds_started == 1


def test_no_new_round_starts_while_the_last_is_still_reading(env):
    conn, site, tmp = env
    site.gate = threading.Event()                                  # live reads hang until released
    v = make(env, planned=150, every_s=0.0)
    for i in range(1, 12):
        store(env, v, f"s{i}", 200, 10, n=i)
        v.tick(i)
    assert v.rounds_started == 1                                   # every_s=0 would start one per tick otherwise
    site.gate.set()
    v._wait(time.time() + 10)
    assert v.rounds_done == 1


def test_no_snapshots_means_no_round(env):
    v = make(env, planned=5)
    v.finish()
    assert v.rounds_started == 0 and rows(env[0]) == []


# --- verification can never stop or break a run ----------------------------------------------------------------

class Boom(ChainAdapter):
    name = "boom"
    calls = 0

    def list_showings(self, theater, dates):
        return []

    def seat_snapshot(self, showing):
        Boom.calls += 1
        raise RuntimeError("page layout changed")


def test_a_run_whose_first_sixty_reads_all_fail_stops_instead_of_repeating_the_failure(env, monkeypatch):
    conn, site, tmp = env
    monkeypatch.setitem(REGISTRY, "boom", Boom)
    Boom.calls = 0
    conn.executemany("INSERT INTO showings (chain, showing_id, theater_id, film, starts_at, fmt) "
                     "VALUES ('boom', ?, 'x/y', 'dune-part-three', '2026-12-18T20:00', 'standard')",
                     [(str(i),) for i in range(200)])
    conn.commit()
    stats = pipeline.snapshot(conn, interval=0, workers=1, verify=VerifyConfig(evidence_dir=None))
    assert "first 60 seat maps all failed" in stats.stopped
    assert Boom.calls == 60 and stats.ok == 0                      # no retry pass either
    assert conn.execute("SELECT stopped FROM runs").fetchone()[0] == stats.stopped


def test_if_verification_itself_breaks_the_run_carries_on(env, tmp_path, monkeypatch, caplog):
    from presale_tracker.chains import fixture  # noqa: F401  (registers the offline chain)
    monkeypatch.setenv("FIXTURE_DIR", str(Path(__file__).parent / "fixtures"))
    conn, site, tmp = env
    pipeline.discover(conn, [Theater("fixture", "T1", "Fixture Plaza", "Austin", "US")], 0)

    def broken(self, done):
        raise RuntimeError("verifier bug")

    monkeypatch.setattr(Verifier, "tick", broken)
    with caplog.at_level(logging.ERROR, logger="presale_tracker"):
        stats = pipeline.snapshot(conn, interval=0, workers=1, verify=VerifyConfig(evidence_dir=None))
    assert stats.ok == 3 and stats.failed == 0                     # every seat map was still stored
    assert "verification failed at 'tick'" in caplog.text


def test_the_run_record_counts_requests_and_rounds(env, monkeypatch):
    from presale_tracker.chains import fixture  # noqa: F401
    monkeypatch.setenv("FIXTURE_DIR", str(Path(__file__).parent / "fixtures"))
    conn, site, tmp = env
    pipeline.discover(conn, [Theater("fixture", "T1", "Fixture Plaza", "Austin", "US")], 0)
    stats = pipeline.snapshot(conn, interval=0, workers=1, verify=VerifyConfig(evidence_dir=None))
    r = conn.execute("SELECT planned, ok, failed, requests, rounds, target_rounds, finished_at FROM runs").fetchone()
    assert r[:3] == (3, 3, 0) and r[4] == stats.rounds >= 1 and r[5] == 1 and r[6]
