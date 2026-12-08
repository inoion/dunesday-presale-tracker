"""The rules that decide whether stored data agrees with a live read, the flags put on odd
snapshots, the hindsight audit, and the day's integrity verdict. No network."""
import json

import pytest

from presale_tracker import analysis as A
from presale_tracker import db, integrity
from presale_tracker.integrity import Obs, compare, flag_snapshot, rounds_target, tolerance
from presale_tracker.models import SeatSnapshot, Showing, Theater, is_private_rental

H = 3600


# --- compare: one stored read against one live read -------------------------------

def ob(total=200, sold=100, sold_out=False, price=20.0):
    return Obs(total, sold, sold_out, price)


@pytest.mark.parametrize("stored,live,gap,expect", [
    # honest reads of the same page agree, a few seats apart is noise (holds in carts)
    (ob(), ob(), 30, "ok"),
    (ob(sold=100), ob(sold=103), 60, "ok"),
    (ob(sold=100), ob(sold=97), 60, "ok"),
    # close in time, a bigger gap is a failure in either direction
    (ob(sold=100), ob(sold=60), 120, "fail"),            # stored too high
    (ob(sold=0), ob(sold=120), 60, "fail"),              # stored too low: a "sold 0" read of a page that is 120 sold
    (ob(sold=100), ob(sold=101, total=120), 60, "fail"), # capacity differs
    # far apart: sales since then are normal, only impossible things are noted
    (ob(sold=100), ob(sold=140), 3 * H, "ok"),
    (ob(sold=100), ob(sold=60), 3 * H, "warn"),          # sold seats went backwards by 40 hours later: warn, not fail
    (ob(sold=100), ob(sold=100, total=120), 3 * H, "warn"),
    # a sell-out in minutes at 3 seats a minute is the ceiling
    (ob(sold=100), ob(sold=108), 120, "ok"),             # +8 in 2 minutes: tol 4 + 6 allowed
    (ob(sold=100), ob(sold=130), 120, "fail"),
])
def test_compare_by_gap(stored, live, gap, expect):
    assert compare(stored, live, gap).status == expect


def test_stored_sold_out_contradicted_by_a_live_page_with_free_seats():
    stored = ob(total=117, sold=117, sold_out=True)
    live = ob(total=119, sold=4)
    v = compare(stored, live, 3.4 * H)
    assert v.status == "fail" and "117" not in v.reason.split("stored as sold out")[0]
    assert "115 of 119 seats free" in v.reason
    assert compare(stored, live, 12 * H).status == "warn"                # a long time later: seats may have been released
    assert compare(stored, live, 12 * H, suspect=True).status == "fail"  # ...unless it was flagged on capture
    # still sold out on the live page: fine
    assert compare(stored, Obs(None, None, True, 20.0), 3 * H).status == "ok"
    assert compare(stored, ob(total=117, sold=116), 3 * H).status == "ok"   # one seat released is not a contradiction


def test_unknown_capacity_sold_out_can_only_be_checked_for_status():
    stored = Obs(None, None, True, 20.0)
    assert compare(stored, Obs(None, None, True, 20.0), 60).status == "ok"
    v = compare(stored, ob(), 60)
    assert v.status == "warn" and "unknown capacity" in v.reason


def test_live_page_sold_out_while_stored_had_many_seats_free():
    # the glitch can be on the live side too: a sell-out of 100 free seats within a minute is not believable
    v = compare(ob(total=117, sold=4), Obs(None, None, True, 20.0), 60)
    assert v.status == "fail" and "faster than a showing can sell" in v.reason
    # hours later the same difference can be real sales
    assert compare(ob(total=117, sold=100), Obs(None, None, True, 20.0), 3 * H).status == "ok"


def test_price_change_is_only_a_warning():
    v = compare(ob(price=20.0), ob(price=23.5), 60)
    assert v.status == "warn" and "price differs" in v.reason
    assert compare(ob(price=20.0), ob(price=20.3), 60).status == "ok"


def test_tolerance_scales_with_the_room():
    assert tolerance(50) == 3 and tolerance(200) == 4 and tolerance(500) == 10


# --- flags on a fresh snapshot ---------------------------------------------------------

SHOW = Showing("amc", "t", "dune-part-three", "1", "2026-12-18T20:00", "standard")


def snap(total, sold, sold_out=False, price=20.0, **extra):
    return SeatSnapshot(SHOW, "2026-12-02T10:00:00+00:00", total, sold, price, price, "USD",
                        {"adult_price": price, **extra}, sold_out)


def earlier(total=117, sold=4, sold_out=False):
    return db.Earlier("2026-12-01T10:00:00+00:00", total, sold, sold_out, 20.0)


def test_flags_nothing_for_an_ordinary_snapshot():
    assert flag_snapshot(snap(117, 9, page_id="match"), earlier()) == []
    assert flag_snapshot(snap(117, 9), None) == []


def test_flag_sold_out_jump():
    assert flag_snapshot(snap(117, 117, True), earlier(117, 4)) == ["sold_out_jump"]      # 3% -> sold out
    assert flag_snapshot(snap(117, 117, True), earlier(117, 100)) == []                   # was 85% sold: believable
    assert flag_snapshot(snap(117, 117, True), None) == []                                # nothing to compare with
    assert flag_snapshot(snap(None, None, True), earlier(None, None)) == []


def test_flag_capacity_change_and_sold_drop():
    assert flag_snapshot(snap(68, 8), earlier(134, 8)) == ["capacity_changed"]
    assert flag_snapshot(snap(117, 10), earlier(117, 60)) == ["sold_dropped"]
    # a drop that comes with a capacity change is the capacity change, not a second problem
    assert flag_snapshot(snap(68, 10), earlier(134, 60)) == ["capacity_changed"]
    # refunds: 259 -> 247 of 302 is ordinary
    assert flag_snapshot(snap(302, 247), earlier(302, 259)) == []


def test_flag_odd_price_and_unconfirmed_page():
    assert flag_snapshot(snap(100, 5, price=424.4), None) == ["price_odd"]
    assert flag_snapshot(snap(100, 5, price=1.99), None) == ["price_odd"]
    assert flag_snapshot(snap(100, 5, price=8.72), None) == []            # a real discount price in the data
    assert flag_snapshot(snap(100, 5, page_id="unknown"), None) == ["id_unconfirmed"]


# --- hindsight audit ----------------------------------------------------------------------

def put(conn, sid, at, total, sold, sold_out=False, extra=None):
    conn.execute("INSERT OR IGNORE INTO showings (chain, showing_id, theater_id, film, starts_at, fmt) "
                 "VALUES ('amc', ?, 'x/y', 'dune-part-three', '2026-12-18T20:00', 'standard')", (sid,))
    conn.execute("INSERT INTO snapshots (chain, showing_id, captured_at, seats_total, seats_sold, sold_out, extra, "
                 "price_min) VALUES ('amc', ?, ?, ?, ?, ?, ?, 20.0)",
                 (sid, at, total, sold, int(sold_out), json.dumps(extra) if extra else None))
    conn.commit()


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.sqlite")
    db.upsert_theaters(c, [Theater("amc", "x/y", "AMC X", "Austin", "US")])
    return c


def test_audit_quarantines_a_sold_out_that_the_next_read_contradicts(conn):
    # the real pattern from 2 Dec: 4 of 117 sold, "sold out" 117/117, three hours later 4 of 119
    put(conn, "a", "2026-12-01T09:12:00+00:00", 117, 4)
    put(conn, "a", "2026-12-02T22:57:16+00:00", 117, 117, True, {"capacity_source": "last_snapshot"})
    put(conn, "a", "2026-12-03T02:19:24+00:00", 119, 4)
    # a showing that really sold out and stayed that way
    put(conn, "b", "2026-12-01T09:00:00+00:00", 69, 0)
    put(conn, "b", "2026-12-02T17:45:00+00:00", 69, 69, True)
    put(conn, "b", "2026-12-03T00:00:00+00:00", 69, 69, True)
    # a sold-out with nothing before it (capacity unknown): can't be judged, left alone
    put(conn, "c", "2026-12-01T07:38:00+00:00", None, None, True)
    put(conn, "c", "2026-12-02T15:37:00+00:00", 217, 209)

    got = integrity.audit_reversals(conn, when="2026-12-04T00:00:00+00:00")
    assert got == [("amc", "a", "2026-12-02T22:57:16+00:00")]
    assert integrity.audit_reversals(conn) == []                                   # running it again changes nothing
    reason = conn.execute("SELECT reason FROM quarantine").fetchone()[0]
    assert reason.startswith("audit:") and "4 of 119" in reason

    # the quarantined read is gone from every analysis and from "what did we capture today"
    df = A.load_frame(conn)
    assert len(df[df["showing_id"] == "a"]) == 2 and not df[df["showing_id"] == "a"]["sold_out"].any()
    assert ("amc", "a") not in db.captured_on(conn, "2026-12-02")
    assert db.last_capacity(conn, "amc", "a") == 119
    assert db.last_snapshot(conn, "amc", "a").seats_total == 119
    # ...but the row is still in the table: nothing is deleted
    assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE showing_id = 'a'").fetchone()[0] == 3


def test_audit_ignores_a_reversal_that_comes_too_late(conn):
    put(conn, "a", "2026-12-01T09:00:00+00:00", 100, 5)
    put(conn, "a", "2026-12-02T10:00:00+00:00", 100, 100, True)
    put(conn, "a", "2026-12-04T10:00:00+00:00", 100, 10)        # 48 hours later: seats may simply have been released
    assert integrity.audit_reversals(conn) == []


# --- rounds and verdicts -----------------------------------------------------------------

def test_rounds_target():
    assert rounds_target(0, 6) == 0
    assert rounds_target(3, 6) == 1 and rounds_target(60, 6) == 2
    assert rounds_target(15_000, 6) == 6 and rounds_target(15_000, 8) == 8
    assert rounds_target(15_000, 0) == 0


def add_run(conn, run_id, planned=1000, ok=1000, failed=0, target=6, rounds=6, stopped=None):
    conn.execute("INSERT INTO runs (run_id, started_at, planned, ok, failed, requests, target_rounds, rounds, stopped) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, run_id, planned, ok, failed, planned + 50, target,
                                                         rounds, stopped))
    conn.commit()


def add_check(conn, n, verdict="ok", kind="sample", action="none", reason=None, day="2026-12-04",
              stored=(100, 50), live=(100, 50)):
    for i in range(n):
        db.insert_verification(
            conn, run_id=f"{day}T00:15:00+00:00", round=1, checked_at=f"{day}T0{i % 9}:00:00+00:00", kind=kind,
            chain="amc", showing_id=str(i), stored_at=f"{day}T00:00:00+00:00", stored_total=stored[0],
            stored_sold=stored[1], stored_sold_out=0, live_total=live[0], live_sold=live[1], live_sold_out=0,
            gap_seconds=60.0, verdict=verdict, reason=reason, action=action)


def day_with_snapshots(conn, day="2026-12-04", n=3):
    for i in range(n):
        put(conn, f"s{i}", f"{day}T01:0{i}:00+00:00", 100, 10)


def test_verdict_pass_when_every_round_ran_and_all_agree(conn):
    day_with_snapshots(conn)
    add_run(conn, "2026-12-04T00:15:00+00:00")
    add_check(conn, 36)
    s = integrity.summarize(conn, "2026-12-04")
    assert s["verdict"] == "PASS" and s["reasons"] == []
    assert s["verification"]["checks"] == 36 and s["verification"]["agree_pct"] == 100.0
    assert "integrity: PASS" in integrity.render_text(s)


def test_verdict_warns_when_rounds_are_short_and_fails_on_disagreement(conn):
    day_with_snapshots(conn)
    add_run(conn, "2026-12-04T00:15:00+00:00", rounds=4)
    add_check(conn, 36)
    s = integrity.summarize(conn, "2026-12-04")
    assert s["verdict"] == "WARN" and "4 of 6 verification rounds" in s["reasons"][0]

    add_check(conn, 20, verdict="fail", reason="sold seats fell by 40", action="unresolved")
    s = integrity.summarize(conn, "2026-12-04")
    assert s["verdict"] == "FAIL" and any("agreed" in r for r in s["reasons"])      # 36/56 agree = 64%
    assert s["events"][0]["reason"] == "sold seats fell by 40"


def test_caught_and_corrected_problems_are_notes_not_a_failed_day(conn):
    day_with_snapshots(conn)
    add_run(conn, "2026-12-04T00:15:00+00:00")
    add_check(conn, 60)
    add_check(conn, 1, verdict="fail", reason="stored as sold out, live page has 100 of 117 seats free",
              action="quarantined")
    db.quarantine(conn, "amc", "s0", "2026-12-04T01:00:00+00:00", "verification: x", "2026-12-04T05:00:00+00:00")
    s = integrity.summarize(conn, "2026-12-04")
    assert s["verdict"] == "PASS"
    assert any("quarantined and replaced" in n for n in s["notes"])
    assert s["corrections"]["quarantined_by_verification"] == 1


def test_proxy_outage_is_a_gap_not_wrong_data(conn):
    day_with_snapshots(conn)
    add_run(conn, "2026-12-04T00:15:00+00:00", ok=0, failed=0, rounds=0, stopped="proxy kept rejecting the API key")
    s = integrity.summarize(conn, "2026-12-04")
    assert s["verdict"] == "WARN"


def test_days_without_verification_are_not_dressed_up_as_verified(conn):
    day_with_snapshots(conn, "2026-12-02")
    assert integrity.summarize(conn, "2026-12-02")["verdict"] == "NOT VERIFIED"
    assert integrity.summarize(conn, "2026-12-09")["verdict"] == "NO DATA"


def test_a_noop_rerun_does_not_need_rounds(conn):
    day_with_snapshots(conn)
    add_run(conn, "2026-12-04T00:15:00+00:00")
    add_check(conn, 36)
    add_run(conn, "2026-12-04T15:00:00+00:00", planned=0, ok=0, target=0, rounds=0)
    assert integrity.summarize(conn, "2026-12-04")["verdict"] == "PASS"


def test_snapshots_stored_before_verification_began_that_day_are_counted_not_hidden(conn):
    day_with_snapshots(conn, n=3)                                   # 01:00, 01:01, 01:02
    put(conn, "late", "2026-12-04T06:00:00+00:00", 100, 10)
    add_run(conn, "2026-12-04T05:00:00+00:00")                      # verification switched on at 05:00Z
    add_check(conn, 36)
    s = integrity.summarize(conn, "2026-12-04")
    assert s["snapshots"]["before_verification"] == 3 and s["verdict"] == "PASS"
    assert any("3 of 4 snapshots were stored before verification started" in n for n in s["notes"])

    day_with_snapshots(conn, "2026-12-05", n=3)                     # an ordinary day: the run came first
    add_run(conn, "2026-12-05T00:15:00+00:00")
    add_check(conn, 36, day="2026-12-05")
    s = integrity.summarize(conn, "2026-12-05")
    assert s["snapshots"]["before_verification"] == 0
    assert not any("before verification" in n for n in s["notes"])


def test_private_rentals_are_left_out():
    assert is_private_rental("prvtrntall") and not is_private_rental("standard")
