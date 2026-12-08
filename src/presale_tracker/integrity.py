"""Is the data right? Rules that catch wrong or poisoned numbers, and the report on them.

Four layers, cheapest first:

1. Gates at read time (chains/amc.py). A page that is for another showtime, or whose
   seat map has an impossible number of seats, is rejected and retried, never stored.
2. Flags at save time (`flag_snapshot`). A snapshot that looks odd next to the previous
   one of the same showing (a jump from 3% sold to "sold out", a capacity change, an
   odd price) is marked, and the live verifier looks at the marked ones first.
3. Live verification (verify.py). A fresh read of the same public page is compared with
   what was stored (`compare`). A stored value that two live reads contradict is
   quarantined: kept in the database, left out of every analysis, replaced by the live read.
4. Hindsight (`audit_reversals`). A "sold out" that the next read of the same showing
   contradicts is quarantined too.

`summarize` turns all of it into the integrity section of the daily report.

What this cannot catch: both reads go through the same proxy to the same site, so a
page that is wrong in the same way every time (a cached copy, a site-wide fault) looks
consistent. It finds a wrong page, a parsing slip, a one-off glitch and drift; it does not
prove AMC's own numbers are right.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from . import db
from .models import SeatSnapshot

log = logging.getLogger("presale_tracker")

RECENT_S = 900.0                 # reads this close in time must agree closely
LONG_GAP_S = 6 * 3600.0          # "sold out" that live pages contradict is a failure within this window
MAX_SALES_PER_SECOND = 0.05      # ceiling on how fast one showing can sell: 3 seats a minute
SOLD_OUT_JUMP = 0.8              # "sold out" straight after a read that was under 80% sold is suspect
PRICE_RANGE = (4.0, 80.0)        # US dollars for one adult ticket; outside it is a parsing slip
MIN_ROUNDS_FLOOR = 25            # one planned verification round per this many showings, at most


@dataclass(frozen=True)
class Obs:
    """What one read says about one showing, reduced to what can be compared."""
    total: int | None
    sold: int | None
    sold_out: bool = False
    price: float | None = None


def obs_of(snap: SeatSnapshot) -> Obs:
    return Obs(snap.seats_total, snap.seats_sold, snap.sold_out, snap.price_min)


@dataclass(frozen=True)
class Verdict:
    status: str                       # ok | warn | fail
    reasons: tuple[str, ...] = ()
    d_total: int | None = None        # live minus stored
    d_sold: int | None = None

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def tolerance(total: int) -> int:
    """Seats of difference that are not worth a flag: holds in other people's carts come
    and go, so two honest reads minutes apart can differ by a few."""
    return max(3, math.ceil(0.02 * total))


def compare(stored: Obs, live: Obs, gap_s: float, suspect: bool = False) -> Verdict:
    """Does a live read agree with a stored one taken `gap_s` seconds earlier?

    Close in time (<= RECENT_S) the reads must agree within `tolerance`, and sold seats
    can only have grown as fast as MAX_SALES_PER_SECOND allows. Far apart, sales since
    then are expected, so only things that should not change (capacity) or should not
    go backwards (sold seats, a stored "sold out") are judged, and as warnings.
    `suspect` marks a stored snapshot that was flagged when it was saved.
    """
    gap_s = max(gap_s, 0.0)
    recent = gap_s <= RECENT_S
    found: list[tuple[str, str]] = []

    def hard(msg: str) -> None:        # close in time a mismatch is a failure; far apart, a warning
        found.append(("fail" if recent else "warn", msg))

    if stored.total is None:           # sold out with unknown capacity: the status is all there is
        if live.sold_out:
            return Verdict("ok")
        return Verdict("warn", ("stored as sold out with unknown capacity; the live page has seats",))

    lt, ls = live.total, live.sold
    if live.sold_out and lt is None:   # live page says sold out and has no seat map
        lt = ls = stored.total
    if lt is None or ls is None:
        return Verdict("warn", ("live read has no seat counts",))
    d_total, d_sold = lt - stored.total, ls - stored.sold
    tol = tolerance(stored.total)

    if abs(d_total) > tol:
        hard(f"capacity differs: stored {stored.total}, live {lt}")
    if stored.sold_out and not live.sold_out and ls < SOLD_OUT_JUMP * lt:
        found.append(("fail" if (suspect or gap_s <= LONG_GAP_S) else "warn",
                      f"stored as sold out, live page has {lt - ls} of {lt} seats free"))
    elif d_sold < -tol:
        hard(f"sold seats fell by {-d_sold} (stored {stored.sold}, live {ls})")
    elif d_sold > tol + math.ceil(MAX_SALES_PER_SECOND * gap_s):
        hard(f"sold seats rose by {d_sold} in {_dur(gap_s)} (stored {stored.sold}, live {ls}), "
             f"faster than a showing can sell")
    if stored.price is not None and live.price is not None and abs(live.price - stored.price) > 0.5:
        found.append(("warn", f"price differs: stored {stored.price:.2f}, live {live.price:.2f}"))

    status = "fail" if any(s == "fail" for s, _ in found) else ("warn" if found else "ok")
    return Verdict(status, tuple(m for _, m in found), d_total, d_sold)


def _dur(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


# --- flags at save time -----------------------------------------------------------

def flag_snapshot(snap: SeatSnapshot, prev: db.Earlier | None) -> list[str]:
    """Things about a fresh snapshot that deserve a second look. Never rejects anything."""
    flags: list[str] = []
    if snap.extra.get("page_id") == "unknown":
        flags.append("id_unconfirmed")        # the page named no showtime id, so it could not be matched
    price = snap.extra.get("adult_price")
    if price is None:
        price = snap.price_min
    if price is not None and not PRICE_RANGE[0] <= price <= PRICE_RANGE[1]:
        flags.append("price_odd")
    if prev is None or prev.seats_total is None or prev.seats_sold is None:
        return flags
    cap_changed = (snap.seats_total is not None and
                   abs(snap.seats_total - prev.seats_total) > max(5, math.ceil(0.05 * prev.seats_total)))
    if cap_changed:
        flags.append("capacity_changed")      # real now and then: AMC re-seats auditoriums
    if snap.sold_out and not prev.sold_out and prev.seats_sold < SOLD_OUT_JUMP * prev.seats_total:
        flags.append("sold_out_jump")         # the live verifier rereads these first
    elif (not cap_changed and not snap.sold_out and snap.seats_sold is not None
          and snap.seats_sold < prev.seats_sold - max(10, math.ceil(0.10 * prev.seats_total))):
        flags.append("sold_dropped")
    return flags


def with_flags(snap: SeatSnapshot, flags: list[str]) -> SeatSnapshot:
    if not flags:
        return snap
    return replace(snap, extra={**snap.extra, "flags": flags})


# --- hindsight --------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def audit_reversals(conn, when: str | None = None) -> list[tuple[str, str, str]]:
    """Quarantine "sold out" reads that the next read of the same showing contradicts.

    A sold-out read is suspect if the read before it was under SOLD_OUT_JUMP sold. It is
    quarantined if the read after it, within 24 hours, shows at least half the seats
    free. (Checked on the first three days of real data: 4 such jumps, 3 reversed within
    hours, e.g. 117 of 117 sold, then 4 of 119 three hours later.) Returns
    (chain, showing_id, captured_at) of what was quarantined; safe to run repeatedly.
    """
    when = when or _utc_now()
    out: list[tuple[str, str, str]] = []
    cands = conn.execute(
        f"""SELECT sn.chain, sn.showing_id, sn.captured_at FROM snapshots sn
            WHERE sn.sold_out = 1 AND {db._NOT_QUARANTINED}""").fetchall()
    for chain, sid, at in cands:
        prev = conn.execute(
            f"""SELECT sn.seats_total, sn.seats_sold, sn.sold_out FROM snapshots sn
                WHERE sn.chain = ? AND sn.showing_id = ? AND sn.captured_at < ? AND {db._NOT_QUARANTINED}
                ORDER BY sn.captured_at DESC LIMIT 1""", (chain, sid, at)).fetchone()
        if not prev or prev[0] is None or prev[1] is None or prev[2] or prev[1] >= SOLD_OUT_JUMP * prev[0]:
            continue
        nxt = conn.execute(
            f"""SELECT sn.captured_at, sn.seats_total, sn.seats_sold, sn.sold_out FROM snapshots sn
                WHERE sn.chain = ? AND sn.showing_id = ? AND sn.captured_at > ? AND {db._NOT_QUARANTINED}
                ORDER BY sn.captured_at ASC LIMIT 1""", (chain, sid, at)).fetchone()
        if not nxt or nxt[3] or nxt[1] is None or nxt[2] is None:
            continue
        hours = (datetime.fromisoformat(nxt[0]) - datetime.fromisoformat(at)).total_seconds() / 3600
        if hours > 24 or nxt[2] >= 0.5 * nxt[1]:
            continue
        reason = (f"audit: sold out, but the next read {hours:.1f} h later had {nxt[2]} of {nxt[1]} seats "
                  f"sold (the read before was {prev[1]} of {prev[0]})")
        db.quarantine(conn, chain, sid, at, reason, when)
        log.warning("%s/%s: quarantined the sold-out read of %s: %s", chain, sid, at, reason)
        out.append((chain, sid, at))
    return out


# --- the report -------------------------------------------------------------------

def rounds_target(planned: int, min_rounds: int) -> int:
    """Verification rounds a run of `planned` seat maps should complete: `min_rounds`,
    fewer for short runs (one round per 25 showings), and none if nothing is read."""
    if planned <= 0 or min_rounds <= 0:
        return 0
    return max(1, min(min_rounds, planned // MIN_ROUNDS_FLOOR))


def summarize(conn, day: str) -> dict:
    """Integrity facts for one UTC day (YYYY-MM-DD), read from the database."""
    like = day + "%"
    runs = [dict(zip(("run_id", "planned", "ok", "failed", "requests", "target_rounds", "rounds", "stopped"), r))
            for r in conn.execute(
                "SELECT run_id, planned, ok, failed, requests, target_rounds, rounds, stopped "
                "FROM runs WHERE started_at LIKE ? ORDER BY started_at", (like,))]
    vrows = conn.execute(
        """SELECT v.id, v.checked_at, v.kind, v.chain, v.showing_id, v.stored_total, v.stored_sold,
                  v.live_total, v.live_sold, v.verdict, v.reason, v.action, v.run_id, v.round,
                  t.name
           FROM verifications v
           LEFT JOIN showings sh ON sh.chain = v.chain AND sh.showing_id = v.showing_id
           LEFT JOIN theaters t ON t.chain = sh.chain AND t.theater_id = sh.theater_id
           WHERE v.checked_at LIKE ? ORDER BY v.checked_at""", (like,)).fetchall()
    primary = [r for r in vrows if r[2] != "recheck"]
    counts = {k: sum(1 for r in primary if r[9] == k) for k in ("ok", "warn", "fail", "error")}
    compared = counts["ok"] + counts["warn"] + counts["fail"]
    recent_d = [abs(r[8] - r[6]) for r in primary
                if r[2] == "recent" and r[9] != "error" and r[8] is not None and r[6] is not None]
    by_kind: dict[str, int] = {}
    for r in primary:
        by_kind[r[2]] = by_kind.get(r[2], 0) + 1
    actions = {a: sum(1 for r in primary if r[11] == a)
               for a in ("quarantined", "live_outlier", "unstable", "unresolved")}

    flags: dict[str, int] = {}
    snaps = flagged = sold_out = unknown_cap = 0
    for extra, so, total in conn.execute(
            f"""SELECT sn.extra, sn.sold_out, sn.seats_total FROM snapshots sn
                WHERE sn.captured_at LIKE ? AND {db._NOT_QUARANTINED} AND {db._NOT_PRIVATE}""", (like,)):
        snaps += 1
        sold_out += bool(so)
        unknown_cap += total is None
        fl = (json.loads(extra).get("flags") if extra else None) or []
        flagged += bool(fl)
        for f in fl:
            flags[f] = flags.get(f, 0) + 1
    q_verify = conn.execute("SELECT COUNT(*) FROM quarantine WHERE quarantined_at LIKE ? AND reason LIKE 'verification:%'",
                            (like,)).fetchone()[0]
    q_audit = conn.execute("SELECT COUNT(*) FROM quarantine WHERE quarantined_at LIKE ? AND reason LIKE 'audit:%'",
                           (like,)).fetchone()[0]
    recaptured = conn.execute(
        "SELECT COUNT(*) FROM snapshots WHERE captured_at LIKE ? AND extra LIKE '%recaptured_by%'", (like,)).fetchone()[0]
    private = conn.execute("SELECT COUNT(*) FROM showings WHERE lower(fmt) LIKE 'prvt%'").fetchone()[0]
    # Snapshots stored earlier the same day by a run that had no live checks (the day verification
    # was switched on mid-run): they have only the hindsight audit, and the report says so.
    first_run = conn.execute("SELECT MIN(started_at) FROM runs WHERE started_at LIKE ? AND planned > 0",
                             (like,)).fetchone()[0]
    before = 0
    if first_run:
        before = conn.execute(
            f"""SELECT COUNT(*) FROM snapshots sn
                WHERE sn.captured_at LIKE ? AND substr(sn.captured_at, 1, 19) < substr(?, 1, 19)
                  AND {db._NOT_QUARANTINED} AND {db._NOT_PRIVATE}""", (like, first_run)).fetchone()[0]

    notable = [r for r in vrows if r[9] in ("warn", "fail", "error") or r[11] != "none"][:12]
    out = {
        "day": day,
        "runs": runs,
        "verification": {
            "rounds": sum(r["rounds"] for r in runs),
            "checks": len(primary), "compared": compared, **counts,
            "agree_pct": round(100 * counts["ok"] / compared, 1) if compared else None,
            "by_kind": by_kind,
            "rechecks": len(vrows) - len(primary),
            "recent_checks": len(recent_d),
            "recent_median_abs_sold_diff": statistics.median(recent_d) if recent_d else None,
            "recent_max_abs_sold_diff": max(recent_d) if recent_d else None,
        },
        "corrections": {"quarantined_by_verification": q_verify, "quarantined_by_audit": q_audit,
                        "recaptured": recaptured, **{k: v for k, v in actions.items() if k != "quarantined"}},
        "snapshots": {"total": snaps, "flagged": flagged, "flags": dict(sorted(flags.items())),
                      "sold_out": sold_out, "unknown_capacity": unknown_cap, "before_verification": before},
        "excluded": {"private_rentals": private},
        "events": [{"checked_at": r[1], "kind": r[2], "showing_id": r[4], "theater": r[14],
                    "stored": _fmt_counts(r[5], r[6]), "live": _fmt_counts(r[7], r[8]),
                    "verdict": r[9], "reason": r[10], "action": r[11]} for r in notable],
    }
    out["verdict"], out["reasons"], out["notes"] = _verdict(out)
    return out


def by_day(conn) -> list[dict]:
    """One row per UTC day that has snapshots or runs: the record of every past day's
    checking (verdict, how much was read, how much was checked live, what was corrected)."""
    days = sorted({r[0] for r in conn.execute("SELECT DISTINCT substr(captured_at, 1, 10) FROM snapshots")}
                  | {r[0] for r in conn.execute("SELECT DISTINCT substr(started_at, 1, 10) FROM runs")})
    rows = []
    for day in filter(None, days):
        s = summarize(conn, day)
        v, sn = s["verification"], s["snapshots"]
        # counted by the day the read was TAKEN, not the day it was found wrong: a false "sold out" from
        # 2 December that an audit caught on 4 December is a mark against 2 December's data
        left_out = conn.execute("SELECT COUNT(*) FROM quarantine WHERE captured_at LIKE ?", (day + "%",)).fetchone()[0]
        rows.append({
            "day": day, "verdict": s["verdict"], "runs": len(s["runs"]), "snapshots": sn["total"],
            "live_checks": v["checks"], "agree_pct": v["agree_pct"], "rounds": v["rounds"],
            "flagged": sn["flagged"], "left_out": left_out,
            "stored_before_checks": sn["before_verification"], "reasons": list(s["reasons"]),
        })
    return rows


def public_view(s: dict) -> dict:
    """The summary with the per-check list (theater names, showing ids) taken out, for
    anything that is published. The count of what was left out stays."""
    out = dict(s)
    out["events_withheld"] = len(s.get("events") or [])
    out["events"] = []
    return out


def _fmt_counts(total, sold) -> str:
    return "n/a" if total is None or sold is None else f"{sold}/{total}"


def _verdict(s: dict) -> tuple[str, list[str], list[str]]:
    """PASS / WARN / FAIL for the day, why not PASS, and what was caught and corrected."""
    v, c, snaps = s["verification"], s["corrections"], s["snapshots"]
    reasons: list[str] = []
    notes: list[str] = []
    level = 0                                    # 0 PASS, 1 WARN, 2 FAIL

    def raise_to(n: int, msg: str) -> None:
        nonlocal level
        level = max(level, n)
        reasons.append(msg)

    working = [r for r in s["runs"] if r["planned"] > 0]
    if not working:
        if snaps["total"]:
            return "NOT VERIFIED", ["no run with live verification recorded for this day"], notes
        return "NO DATA", ["no snapshots for this day"], notes
    for r in working:
        if r["rounds"] < r["target_rounds"]:
            raise_to(1, f"run {r['run_id'][11:16]}Z completed {r['rounds']} of {r['target_rounds']} verification rounds"
                        + (" (stopped early)" if r["stopped"] else ""))
    if v["checks"] == 0:
        # a proxy outage that stopped the run is a gap in checking, not wrong data
        down = all(r["stopped"] or not r["ok"] for r in working)
        raise_to(1 if down else 2, "no live check was made")
    else:
        if v["compared"] >= 10 and v["agree_pct"] is not None:
            if v["agree_pct"] < 90:
                raise_to(2, f"only {v['agree_pct']}% of live checks agreed with the stored data")
            elif v["agree_pct"] < 97:
                raise_to(1, f"{v['agree_pct']}% of live checks agreed with the stored data")
        if v["error"] > 0.25 * v["checks"]:
            raise_to(1, f"{v['error']} of {v['checks']} live reads failed, so those checks could not be made")
        bad = c["quarantined_by_verification"]
        if v["compared"] and bad > 0.05 * v["compared"]:
            raise_to(2, f"{bad} of {v['compared']} checked snapshots were wrong")
    if c["unresolved"] or c["unstable"]:
        raise_to(1, f"{c['unresolved'] + c['unstable']} mismatch(es) could not be settled by a second live read")
    if c["quarantined_by_verification"]:
        notes.append(f"{c['quarantined_by_verification']} stored snapshot(s) contradicted by two live reads: "
                     f"quarantined and replaced by the live read")
    if c["quarantined_by_audit"]:
        notes.append(f"{c['quarantined_by_audit']} sold-out read(s) contradicted by the next read: quarantined")
    if c["live_outlier"]:
        notes.append(f"{c['live_outlier']} live read(s) disagreed with the stored value but a recheck sided with it")
    if snaps["flagged"]:
        pretty = ", ".join(f"{k} {n}" for k, n in snaps["flags"].items())
        notes.append(f"{snaps['flagged']} snapshot(s) flagged on capture ({pretty})")
        if snaps["total"] and snaps["flagged"] > 0.02 * snaps["total"]:
            raise_to(1, f"{snaps['flagged']} of {snaps['total']} snapshots were flagged")
    if snaps.get("before_verification"):
        notes.append(f"{snaps['before_verification']} of {snaps['total']} snapshots were stored before verification "
                     f"started today, so none of them was checked against a live page")
    if s["excluded"]["private_rentals"]:
        notes.append(f"{s['excluded']['private_rentals']} private-theatre-rental listing(s) left out: "
                     f"they are rooms booked out, not seats on sale")
    return ("PASS", "WARN", "FAIL")[level], reasons, notes


def render_text(s: dict) -> str:
    """The integrity summary as plain lines, for the console and the log."""
    v, c = s["verification"], s["corrections"]
    lines = [f"integrity: {s['verdict']}"]
    if v["checks"]:
        lines.append(f"  live checks: {v['checks']} in {v['rounds']} round(s): {v['ok']} agree, "
                     f"{v['warn']} warn, {v['fail']} fail, {v['error']} unread"
                     + (f"  ({v['agree_pct']}% agree)" if v["agree_pct"] is not None else ""))
        if v["recent_max_abs_sold_diff"] is not None:
            lines.append(f"  fresh reads vs live: median {v['recent_median_abs_sold_diff']:g} seat(s) apart, "
                         f"max {v['recent_max_abs_sold_diff']:g}")
    elif s["verdict"] not in ("NOT VERIFIED", "NO DATA"):
        lines.append("  no live checks yet today")
    for msg in s["reasons"]:
        lines.append(f"  ! {msg}")
    for msg in s["notes"]:
        lines.append(f"  - {msg}")
    return "\n".join(lines)
