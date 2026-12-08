"""AMC parser tests. Fixtures are synthetic but follow the structure of the
real pages checked on 27 Nov 2026 (Next.js flight chunks, HTML-escaped body)."""
import json
from datetime import date
from pathlib import Path

import pytest
from helpers import Resp, for_showing

from presale_tracker.chains.amc import (
    AMC, AMCPageError, film_for_slug, normalise_format, parse_seat_page, parse_theater_page,
)
from presale_tracker.fetch import PoliteClient
from presale_tracker.models import Showing, Theater

FIX = Path(__file__).parent / "fixtures" / "amc"
TH = Theater("amc", "new-york-city/amc-example-16", "AMC Example 16", "New York", "US")


def test_theater_page_keeps_only_tracked_films():
    shows = parse_theater_page((FIX / "theater_page.html").read_text(), TH, date(2026, 12, 18))
    got = {(s.showing_id, s.film, s.fmt, s.starts_at) for s in shows}
    assert got == {
        ("1001", "dune-part-three", "imax-70mm", "2026-12-18T19:30"),
        ("1002", "dune-part-three", "standard", "2026-12-18T20:00"),
        ("2001", "avengers-doomsday", "standard", "2026-12-18T20:15"),
        ("2002", "avengers-doomsday", "dolbycinemaatamcprime", "2026-12-18T02:00"),
    }  # fan event and other films dropped; 2am show stays on the page's business date


def test_seat_page_counts():
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
    snap = parse_seat_page((FIX / "seat_page.html").read_text(), s, captured_at="2026-12-01T06:00:00+00:00")
    assert snap.seats_total == 10          # NotASeat excluded
    assert snap.seats_sold == 7            # 6 standard + 1 companion taken
    assert snap.price_min == snap.price_max == 25.49   # adult price
    assert snap.extra["by_type"]["Wheelchair"] == [1, 0]


def test_queue_or_block_page_raises():
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
    with pytest.raises(AMCPageError):
        parse_seat_page((FIX / "queue_page.html").read_text(), s)


@pytest.mark.parametrize("code,expected", [
    ("laseratamc", "standard"), ("imax70mm", "imax-70mm"), ("imaxwithlaseratamc", "imax"),
    ("dolbycinemaatamcprime", "dolbycinemaatamcprime"),
])
def test_formats(code, expected):
    assert normalise_format(code) == expected


def test_film_slugs():
    assert film_for_slug("avengers-doomsday-70533") == "avengers-doomsday"
    assert film_for_slug("dune-part-three-77032") == "dune-part-three"
    assert film_for_slug("dune-part-three-insider-screening-80000") is None
    assert film_for_slug("the-debut-84449") is None


def test_urls_are_read_only_safe():
    ad = AMC(PoliteClient(proxy_url="", scrapeops_api_key="", min_interval=0))
    url = ad.theater_url(TH, date(2026, 12, 18))
    assert url == ("https://www.amctheatres.com/movie-theatres/new-york-city/amc-example-16"
                   "/showtimes/all/2026-12-18/amc-example-16/all")


def test_scrapeops_wrapping():
    c = PoliteClient(scrapeops_api_key="KEY", scrapeops_params={"residential": "true"}, min_interval=0)
    target, params = c._build("https://www.amctheatres.com/showtimes/1/seats", "us")
    assert target == "https://proxy.scrapeops.io/v1/"
    assert params == {"api_key": "KEY", "url": "https://www.amctheatres.com/showtimes/1/seats",
                      "residential": "true", "country": "us"}


def _amc_cli(tmp_path, monkeypatch):
    """A theaters CSV with one AMC cinema, fake page fetching, and the common CLI options."""
    theater_page = (FIX / "theater_page.html").read_text()
    seat_page = (FIX / "seat_page.html").read_text()
    calls = []

    def fake_get(self, url, country=None, **kw):
        calls.append((url, country))
        return Resp(for_showing(seat_page, url) if url.endswith("/seats") else theater_page)

    monkeypatch.setattr(PoliteClient, "get", fake_get)
    csv = tmp_path / "t.csv"
    csv.write_text("chain,theater_id,name,city,country\namc,new-york-city/amc-example-16,AMC Example 16,New York,US\n")
    return csv, ["--db", str(tmp_path / "db.sqlite"), "--interval", "0"], calls


def test_cli_end_to_end_with_amc(tmp_path, monkeypatch):
    from presale_tracker import cli
    csv, base, calls = _amc_cli(tmp_path, monkeypatch)
    assert cli.main(base + ["discover", "--theaters", str(csv)]) == 0
    assert cli.main(base + ["snapshot", "--no-verify"]) == 0
    assert cli.main(base + ["report", "--out", str(tmp_path / "rep")]) == 0
    assert all(c == "us" for _, c in calls)
    assert sum(u.endswith("/seats") for u, _ in calls) == 4   # 4 tracked showings, 1 seat map each
    assert (tmp_path / "rep" / "overall_matched.csv").exists()


def test_cli_end_to_end_with_amc_rereads_pages_to_verify(tmp_path, monkeypatch):
    """Same run with verification on: each stored page is also read live and compared."""
    from presale_tracker import cli, db
    csv, base, calls = _amc_cli(tmp_path, monkeypatch)
    assert cli.main(base + ["discover", "--theaters", str(csv)]) == 0
    assert cli.main(base + ["snapshot"]) == 0
    assert sum(u.endswith("/seats") for u, _ in calls) == 8   # 4 stored + 4 read again to check them
    conn = db.connect(tmp_path / "db.sqlite")
    rows = conn.execute("SELECT kind, verdict, action FROM verifications").fetchall()
    assert len(rows) == 4 and {r[1] for r in rows} == {"ok"} and {r[2] for r in rows} == {"none"}
    assert conn.execute("SELECT planned, ok, failed, rounds, target_rounds FROM runs").fetchone() == (4, 4, 0, 1, 1)
    # the live pages were kept as private evidence, next to the database, not in the repository
    assert len(list((tmp_path / "evidence").rglob("*.html.gz"))) == 4


def test_page_for_another_showtime_is_rejected():
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "9999", "2026-12-18T20:15", "standard")
    with pytest.raises(AMCPageError, match="different showtime"):
        parse_seat_page((FIX / "seat_page.html").read_text(), s)       # this page is for showtime 2001


def test_page_naming_no_showtime_is_kept_but_marked():
    page = (FIX / "seat_page.html").read_text().replace(r"\"showtimeId\":2001,", "")
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
    snap = parse_seat_page(page, s)
    assert snap.extra["page_id"] == "unknown" and snap.seats_total == 10


def test_matching_page_is_marked_match():
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
    assert parse_seat_page((FIX / "seat_page.html").read_text(), s).extra["page_id"] == "match"


@pytest.mark.parametrize("seats", [0, 3, 2001])
def test_implausible_seat_count_is_rejected_not_stored(seats):
    s = Showing("amc", TH.theater_id, "avengers-doomsday", "2001", "2026-12-18T20:15", "standard")
    cells = ",".join('{"available":true,"type":"CanReserve","shouldDisplay":true}' for _ in range(seats))
    flight = '{"showtimeId":2001,"seatingLayout":{"seats":[%s]}}' % cells
    chunk = json.dumps(flight)[1:-1]
    page = '<script>self.__next_f.push([1,"%s"])</script>' % chunk
    with pytest.raises(AMCPageError, match="seat map has"):
        parse_seat_page(page, s)


def test_private_theatre_rentals_are_not_showings():
    page = (FIX / "theater_page.html").read_text().replace("imax70mm", "prvtrntall")
    shows = parse_theater_page(page, TH, date(2026, 12, 18))
    assert "1001" not in {x.showing_id for x in shows}               # the rental listing is skipped
    assert {"1002", "2001", "2002"} <= {x.showing_id for x in shows}
