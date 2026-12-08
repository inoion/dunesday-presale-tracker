"""SQLite storage. One row per showing, one row per (showing, capture)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, NamedTuple

from .models import SeatSnapshot, Showing, is_private_rental

SNAPSHOTS_DDL = """
CREATE TABLE IF NOT EXISTS snapshots (
    chain TEXT NOT NULL,
    showing_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    seats_total INTEGER,              -- NULL only for sold-out with unknown capacity
    seats_sold INTEGER,
    price_min REAL,
    price_max REAL,
    currency TEXT,
    extra TEXT,
    sold_out INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chain, showing_id, captured_at),
    FOREIGN KEY (chain, showing_id) REFERENCES showings (chain, showing_id)
);
"""

VERIFY_DDL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,           -- UTC start time of the run
    started_at TEXT NOT NULL,
    finished_at TEXT,
    planned INTEGER NOT NULL DEFAULT 0,        -- seat maps this run set out to read
    ok INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,       -- requests sent, retries and verification reads included
    target_rounds INTEGER NOT NULL DEFAULT 0,  -- verification rounds this run should complete
    rounds INTEGER NOT NULL DEFAULT 0,         -- verification rounds completed
    stopped TEXT
);
CREATE TABLE IF NOT EXISTS verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    round INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    kind TEXT NOT NULL,                -- recent | sample | soldout | suspect | recheck
    chain TEXT NOT NULL,
    showing_id TEXT NOT NULL,
    stored_at TEXT NOT NULL,           -- captured_at of the stored snapshot that was checked
    stored_total INTEGER, stored_sold INTEGER, stored_sold_out INTEGER,
    live_total INTEGER, live_sold INTEGER, live_sold_out INTEGER,
    gap_seconds REAL,
    verdict TEXT NOT NULL,             -- ok | warn | fail | error
    reason TEXT,
    action TEXT NOT NULL DEFAULT 'none'  -- none | quarantined | live_outlier | unstable | unresolved
);
CREATE INDEX IF NOT EXISTS verifications_run ON verifications (run_id);
CREATE INDEX IF NOT EXISTS verifications_day ON verifications (checked_at);
-- A snapshot proven wrong is never deleted: it is listed here and left out of
-- every analysis (see JOINED_QUERY), so the decision can be reviewed or undone.
CREATE TABLE IF NOT EXISTS quarantine (
    chain TEXT NOT NULL,
    showing_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    quarantined_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (chain, showing_id, captured_at)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS theaters (
    chain TEXT NOT NULL,
    theater_id TEXT NOT NULL,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    country TEXT NOT NULL,
    PRIMARY KEY (chain, theater_id)
);
CREATE TABLE IF NOT EXISTS showings (
    chain TEXT NOT NULL,
    showing_id TEXT NOT NULL,
    theater_id TEXT NOT NULL,
    film TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    fmt TEXT NOT NULL,
    first_seen TEXT NOT NULL DEFAULT (datetime('now')),
    status TEXT,
    PRIMARY KEY (chain, showing_id)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
""" + SNAPSHOTS_DDL + VERIFY_DDL

SNAPSHOT_COLS = ("chain, showing_id, captured_at, seats_total, seats_sold, "
                 "price_min, price_max, currency, extra, sold_out")


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring databases created before sold-out support up to the current schema."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(showings)")}
    if "status" not in cols:
        conn.execute("ALTER TABLE showings ADD COLUMN status TEXT")
    info = {r[1]: r for r in conn.execute("PRAGMA table_info(snapshots)")}
    # Old snapshots table: seats_total NOT NULL and no sold_out column. SQLite
    # can't drop a NOT NULL constraint in place, so rebuild the table.
    if "sold_out" not in info or info["seats_total"][3]:
        old = ", ".join(c for c in SNAPSHOT_COLS.split(", ") if c in info)
        conn.commit()
        conn.executescript(
            "BEGIN;\n"
            "ALTER TABLE snapshots RENAME TO snapshots_old;\n"
            f"{SNAPSHOTS_DDL}\n"
            f"INSERT INTO snapshots ({old}) SELECT {old} FROM snapshots_old;\n"
            "DROP TABLE snapshots_old;\n"
            "COMMIT;\n"
        )
    conn.commit()


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def upsert_theaters(conn: sqlite3.Connection, theaters: Iterable) -> None:
    conn.executemany(
        "INSERT OR REPLACE INTO theaters VALUES (?, ?, ?, ?, ?)",
        [(t.chain, t.theater_id, t.name, t.city, t.country) for t in theaters],
    )
    conn.commit()


def upsert_showings(conn: sqlite3.Connection, showings: Iterable[Showing]) -> int:
    rows = [(s.chain, s.showing_id, s.theater_id, s.film, s.starts_at, s.fmt, s.status) for s in showings]
    conn.executemany(
        """INSERT INTO showings (chain, showing_id, theater_id, film, starts_at, fmt, status)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (chain, showing_id) DO UPDATE SET
               starts_at = excluded.starts_at, fmt = excluded.fmt,
               status = COALESCE(excluded.status, showings.status)""",
        rows,
    )
    conn.commit()
    return len(rows)


def load_showings(conn: sqlite3.Connection, chain: str | None = None,
                  include_private: bool = False) -> list[Showing]:
    """Known showings. Private theatre rentals (see models.is_private_rental) are
    left out unless asked for: they are not seats on sale."""
    sql = "SELECT chain, theater_id, film, showing_id, starts_at, fmt, status FROM showings"
    args: tuple = ()
    if chain:
        sql += " WHERE chain = ?"
        args = (chain,)
    rows = [Showing(*row) for row in conn.execute(sql, args)]
    return rows if include_private else [s for s in rows if not is_private_rental(s.fmt)]


def insert_snapshot(conn: sqlite3.Connection, snap: SeatSnapshot) -> None:
    s = snap.showing
    conn.execute(
        f"INSERT OR REPLACE INTO snapshots ({SNAPSHOT_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            s.chain, s.showing_id, snap.captured_at, snap.seats_total, snap.seats_sold,
            snap.price_min, snap.price_max, snap.currency,
            json.dumps(snap.extra) if snap.extra else None, int(snap.sold_out),
        ),
    )
    conn.commit()


# A snapshot is "trusted" unless it is listed in `quarantine`.
_NOT_QUARANTINED = """NOT EXISTS (SELECT 1 FROM quarantine q WHERE q.chain = sn.chain
                      AND q.showing_id = sn.showing_id AND q.captured_at = sn.captured_at)"""
# Private theatre rentals (see models.is_private_rental) are left out of every published number,
# including the day-by-day counts of what was read. Same alias as above: `sn` is a snapshot.
_NOT_PRIVATE = """NOT EXISTS (SELECT 1 FROM showings ps WHERE ps.chain = sn.chain
                      AND ps.showing_id = sn.showing_id AND lower(ps.fmt) LIKE 'prvt%')"""


def last_capacity(conn: sqlite3.Connection, chain: str, showing_id: str) -> int | None:
    """seats_total from the most recent trusted snapshot of this showing that has one."""
    row = conn.execute(
        f"""SELECT sn.seats_total FROM snapshots sn
            WHERE sn.chain = ? AND sn.showing_id = ? AND sn.seats_total IS NOT NULL AND {_NOT_QUARANTINED}
            ORDER BY sn.captured_at DESC LIMIT 1""",
        (chain, showing_id),
    ).fetchone()
    return row[0] if row else None


class Earlier(NamedTuple):
    """The previous trusted snapshot of a showing, as the integrity checks need it."""
    captured_at: str
    seats_total: int | None
    seats_sold: int | None
    sold_out: bool
    price_min: float | None


def last_snapshot(conn: sqlite3.Connection, chain: str, showing_id: str) -> Earlier | None:
    row = conn.execute(
        f"""SELECT sn.captured_at, sn.seats_total, sn.seats_sold, sn.sold_out, sn.price_min
            FROM snapshots sn WHERE sn.chain = ? AND sn.showing_id = ? AND {_NOT_QUARANTINED}
            ORDER BY sn.captured_at DESC LIMIT 1""",
        (chain, showing_id),
    ).fetchone()
    return Earlier(row[0], row[1], row[2], bool(row[3]), row[4]) if row else None


def captured_on(conn: sqlite3.Connection, day: str) -> set[tuple[str, str]]:
    """(chain, showing_id) pairs that already have a trusted snapshot on this UTC date (YYYY-MM-DD)."""
    return set(conn.execute(
        f"""SELECT DISTINCT sn.chain, sn.showing_id FROM snapshots sn
            WHERE substr(sn.captured_at, 1, 10) = ? AND {_NOT_QUARANTINED}""", (day,)))


# --- integrity bookkeeping: runs, live verifications, quarantine ----------------

def quarantine(conn: sqlite3.Connection, chain: str, showing_id: str, captured_at: str,
               reason: str, when: str) -> None:
    """Leave one snapshot out of every analysis. The row itself stays in `snapshots`."""
    conn.execute("INSERT OR REPLACE INTO quarantine VALUES (?, ?, ?, ?, ?)",
                 (chain, showing_id, captured_at, when, reason))
    conn.commit()


def start_run(conn: sqlite3.Connection, run_id: str, planned: int, target_rounds: int) -> None:
    conn.execute("INSERT OR REPLACE INTO runs (run_id, started_at, planned, target_rounds) VALUES (?, ?, ?, ?)",
                 (run_id, run_id, planned, target_rounds))
    conn.commit()


def update_run(conn: sqlite3.Connection, run_id: str, **fields) -> None:
    allowed = {"finished_at", "ok", "failed", "requests", "rounds", "stopped"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown run fields: {sorted(bad)}")
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE runs SET {sets} WHERE run_id = ?", (*fields.values(), run_id))
        conn.commit()


VERIFICATION_COLS = ("run_id", "round", "checked_at", "kind", "chain", "showing_id", "stored_at",
                     "stored_total", "stored_sold", "stored_sold_out",
                     "live_total", "live_sold", "live_sold_out", "gap_seconds", "verdict", "reason", "action")


def insert_verification(conn: sqlite3.Connection, **row) -> int:
    row.setdefault("action", "none")
    cols = ", ".join(VERIFICATION_COLS)
    cur = conn.execute(f"INSERT INTO verifications ({cols}) VALUES ({', '.join('?' * len(VERIFICATION_COLS))})",
                       tuple(row.get(c) for c in VERIFICATION_COLS))
    conn.commit()
    return int(cur.lastrowid)


def update_verification(conn: sqlite3.Connection, vid: int, verdict: str, reason: str, action: str) -> None:
    conn.execute("UPDATE verifications SET verdict = ?, reason = ?, action = ? WHERE id = ?",
                 (verdict, reason, action, vid))
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
    conn.commit()


JOINED_QUERY = f"""
SELECT sn.chain, sn.showing_id, sh.theater_id, t.name AS theater_name, t.city, t.country,
       sh.film, sh.starts_at, sh.fmt, sn.captured_at, sn.seats_total, sn.seats_sold,
       sn.price_min, sn.price_max, sn.currency, sn.sold_out
FROM snapshots sn
JOIN showings sh USING (chain, showing_id)
LEFT JOIN theaters t ON t.chain = sh.chain AND t.theater_id = sh.theater_id
WHERE {_NOT_QUARANTINED}
"""
