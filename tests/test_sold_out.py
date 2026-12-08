"""Sold-out showings and secret redaction.

AMC leaves the seat map out of sold-out showtimes (checked live 29 Nov 2026):
the page has the showtime and prices but no `seatingLayout`, and says
"This showtime is sold out, please choose another." These must be recorded as
sold out, not dropped, or the busiest showings vanish from the results.
"""
import json
import logging
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from helpers import for_showing

from presale_tracker import analysis as A
from presale_tracker import cli, db
from presale_tracker.chains.amc import AMCPageError, parse_seat_page, parse_theater_page
from presale_tracker.fetch import PoliteClient
from presale_tracker.models import SOLD_OUT, SeatSnapshot, Showing, Theater

FIX = Path(__file__).parent / "fixtures" / "amc"
TH = Theater("amc", "new-york-city/amc-example-16", "AMC Example 16", "New York", "US")
SHOW = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
SOLDOUT_PAGE = (FIX / "soldout_page.html").read_text()
# Real Next.js payload, but no seat map and no sold-out message (e.g. a layout change).
NO_LAYOUT_PAGE = SOLDOUT_PAGE.replace("This showtime is sold out, please choose another.", "Select seats")


# --- parsing -----------------------------------------------------------------

def test_theater_page_reads_status():
    shows = parse_theater_page((FIX / "theater_page.html").read_text(), TH, date(2026, 12, 18))
    assert {s.showing_id: s.status for s in shows} == {
        "1001": "sold_out", "1002": "on_sale", "2001": "almost_full", "2002": "on_sale",
    }


def test_sold_out_page_is_recorded_not_dropped():
    snap = parse_seat_page(SOLDOUT_PAGE, SHOW, captured_at="2026-12-01T06:00:00+00:00")
    assert snap.sold_out is True
    assert snap.seats_total is None and snap.seats_sold is None   # capacity unknown from this page
    assert snap.price_min == snap.price_max == 25.49               # prices are still on the page


def test_page_without_seat_map_still_fails_unless_sold_out():
    with pytest.raises(AMCPageError):
        parse_seat_page(NO_LAYOUT_PAGE, SHOW)
    # ...but if discover saw the showing as sold out, trust that.
    sold = Showing(*[getattr(SHOW, f) for f in ("chain", "theater_id", "film", "showing_id",
                                                 "starts_at", "fmt")], status=SOLD_OUT)
    assert parse_seat_page(NO_LAYOUT_PAGE, sold).sold_out is True


def test_queue_page_still_raises_even_if_sold_out():
    sold = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard", SOLD_OUT)
    with pytest.raises(AMCPageError):
        parse_seat_page((FIX / "queue_page.html").read_text(), sold)


def test_snapshot_validation_for_sold_out():
    SeatSnapshot(SHOW, "t", seats_total=None, seats_sold=None, sold_out=True)
    SeatSnapshot(SHOW, "t", seats_total=80, seats_sold=80, sold_out=True)
    with pytest.raises(ValueError):
        SeatSnapshot(SHOW, "t", seats_total=None, seats_sold=None)              # missing counts, not sold out
    with pytest.raises(ValueError):
        SeatSnapshot(SHOW, "t", seats_total=80, seats_sold=70, sold_out=True)   # sold out but seats left


# --- CLI: capacity filled from the last snapshot ------------------------------

class _Resp:
    def __init__(self, text):
        self.text, self.status_code = text, 200

    def raise_for_status(self):
        pass


def _run_cli(tmp_path, monkeypatch, seat_pages):
    """discover + one snapshot per entry in seat_pages (a list of page texts)."""
    theater_page = (FIX / "theater_page.html").read_text()
    current = {"seat": None}

    def fake_get(self, url, country=None, **kw):
        return _Resp(for_showing(current["seat"], url) if url.endswith("/seats") else theater_page)

    monkeypatch.setattr(PoliteClient, "get", fake_get)
    csv = tmp_path / "t.csv"
    csv.write_text("chain,theater_id,name,city,country\namc,new-york-city/amc-example-16,AMC Example 16,New York,US\n")
    base = ["--db", str(tmp_path / "db.sqlite"), "--interval", "0"]
    assert cli.main(base + ["discover", "--theaters", str(csv)]) == 0
    for i, page in enumerate(seat_pages):
        current["seat"] = page
        # distinct capture times so each run is its own row
        monkeypatch.setattr("presale_tracker.chains.amc.datetime",
                            type("D", (), {"now": staticmethod(lambda tz=None, i=i: _At(i))}))
        assert cli.main(base + ["snapshot"]) == 0
    return db.connect(tmp_path / "db.sqlite"), base


class _At:
    def __init__(self, i):
        self.i = i

    def isoformat(self, timespec=None):
        return f"2026-12-0{self.i + 1}T06:00:00+00:00"


def test_sold_out_uses_capacity_from_last_snapshot(tmp_path, monkeypatch):
    conn, _ = _run_cli(tmp_path, monkeypatch, [(FIX / "seat_page.html").read_text(), SOLDOUT_PAGE])
    rows = conn.execute("SELECT showing_id, captured_at, seats_total, seats_sold, sold_out, extra "
                        "FROM snapshots WHERE captured_at LIKE '2026-12-02%' ORDER BY showing_id").fetchall()
    assert len(rows) == 4
    for sid, _, total, sold, so, extra in rows:
        assert (total, sold, so) == (10, 10, 1)          # day-1 capacity, counted 100% sold
        assert json.loads(extra)["capacity_source"] == "last_snapshot"


def test_sold_out_without_history_is_counted_but_not_in_sell_through(tmp_path, monkeypatch):
    conn, base = _run_cli(tmp_path, monkeypatch, [SOLDOUT_PAGE])
    rows = conn.execute("SELECT seats_total, seats_sold, sold_out FROM snapshots").fetchall()
    assert rows and all(r == (None, None, 1) for r in rows)

    df = A.latest(A.load_frame(conn))
    st = A.sell_through(df, by=[])
    assert set(st["sold_out_showings"]) == {2}           # 2 tracked showings per film in the fixture
    assert set(st["unknown_capacity_showings"]) == {2}
    assert st["sell_through_pct"].isna().all()           # no denominator, so no % (not 0%)

    out = tmp_path / "rep"
    assert cli.main(base + ["report", "--out", str(out)]) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["sold_out_showings"] == 4 and summary["unknown_capacity_showings"] == 4
    assert "sold_out_showings__dune-part-three" in (out / "overall_matched.csv").read_text()


def test_mixed_sold_out_and_on_sale_sell_through():
    """Known-capacity sold-out rows count at 100%; unknown ones only in the counts."""
    import pandas as pd
    df = pd.DataFrame([
        dict(showing_id="a", film="dune-part-three", seats_total=100, seats_sold=50, price_min=10, sold_out=False),
        dict(showing_id="b", film="dune-part-three", seats_total=80, seats_sold=80, price_min=10, sold_out=True),
        dict(showing_id="c", film="dune-part-three", seats_total=None, seats_sold=None, price_min=10, sold_out=True),
    ])
    r = A.sell_through(df, by=[]).iloc[0]
    assert (r["showings"], r["seats_total"], r["seats_sold"]) == (2, 180, 130)
    assert r["sell_through_pct"] == round(130 / 180 * 100, 2)
    assert (r["sold_out_showings"], r["unknown_capacity_showings"]) == (2, 1)


def test_head_to_head_by_city_has_no_invented_rows_and_keeps_empty_metrics():
    import pandas as pd
    rows = []
    for th, country, city, known in [("T1", "US", "Austin", True), ("T2", "UK", "London", False)]:
        for film in (A.DOOMSDAY, A.DUNE):
            rows.append(dict(chain="f", theater_id=th, country=country, city=city, showing_id=th + film,
                             film=film, seats_total=100 if known else None, seats_sold=50 if known else None,
                             price_min=10, sold_out=not known))
    h = A.head_to_head(pd.DataFrame(rows), by=["country", "city"])
    assert list(zip(h["country"], h["city"])) == [("UK", "London"), ("US", "Austin")]
    assert "sell_through_pct__dune-part-three" in h.columns
    assert h.set_index("city").loc["London", "sold_out_showings__dune-part-three"] == 1


# --- DB migration ------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE showings (chain TEXT NOT NULL, showing_id TEXT NOT NULL, theater_id TEXT NOT NULL,
  film TEXT NOT NULL, starts_at TEXT NOT NULL, fmt TEXT NOT NULL,
  first_seen TEXT NOT NULL DEFAULT (datetime('now')), PRIMARY KEY (chain, showing_id));
CREATE TABLE snapshots (chain TEXT NOT NULL, showing_id TEXT NOT NULL, captured_at TEXT NOT NULL,
  seats_total INTEGER NOT NULL, seats_sold INTEGER NOT NULL, price_min REAL, price_max REAL,
  currency TEXT, extra TEXT, PRIMARY KEY (chain, showing_id, captured_at));
INSERT INTO showings (chain, showing_id, theater_id, film, starts_at, fmt)
  VALUES ('amc', '1', 'x/y', 'dune-part-three', '2026-12-18T19:00', 'standard');
INSERT INTO snapshots VALUES ('amc', '1', '2026-11-29T13:00:00+00:00', 83, 11, 15.59, 15.59, 'USD', NULL);
"""


def test_old_database_is_migrated(tmp_path):
    p = tmp_path / "old.sqlite"
    c = sqlite3.connect(p)
    c.executescript(OLD_SCHEMA)
    c.close()

    conn = db.connect(p)
    assert conn.execute("SELECT seats_total, seats_sold, sold_out FROM snapshots").fetchall() == [(83, 11, 0)]
    assert db.load_showings(conn)[0].status is None
    assert db.last_capacity(conn, "amc", "1") == 83
    db.insert_snapshot(conn, SeatSnapshot(db.load_showings(conn)[0], "2026-11-30T13:00:00+00:00",
                                          None, None, sold_out=True))      # NULLs now allowed
    conn.close()
    db.connect(p).close()                                                   # idempotent


# --- secrets in logs ---------------------------------------------------------

def test_api_key_is_redacted_from_logs():
    rec = logging.LogRecord("httpx", logging.INFO, __file__, 1,
                            'HTTP Request: %s %s "%s"',
                            ("GET", "https://proxy.scrapeops.io/v1/?api_key=abc-123-SECRET&url=x&country=us",
                             "HTTP/1.1 200 OK"), None)
    assert cli.RedactSecrets().filter(rec)
    assert "abc-123-SECRET" not in rec.getMessage()
    assert "api_key=***&url=x" in rec.getMessage()


def test_cli_sets_up_redaction_and_quiet_httpx():
    cli.setup_logging(verbose=False)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert all(any(isinstance(f, cli.RedactSecrets) for f in h.filters) for h in logging.getLogger().handlers)
