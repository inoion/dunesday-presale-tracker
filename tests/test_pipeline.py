import json
import time
from pathlib import Path

import pytest

from presale_tracker import analysis as A
from presale_tracker import cli, db
from presale_tracker.fetch import PoliteClient, WriteAttempted
from presale_tracker.models import SeatSnapshot, Showing

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture()
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_DIR", str(FIX))
    dbp = tmp_path / "t.sqlite"
    base = ["--db", str(dbp), "--interval", "0"]
    assert cli.main(base + ["discover", "--theaters", str(FIX / "theaters.csv")]) == 0
    assert cli.main(base + ["snapshot"]) == 0
    return dbp, base, tmp_path


def test_discover_keeps_only_opening_weekend(run):
    dbp, _, _ = run
    ids = {s.showing_id for s in db.load_showings(db.connect(dbp))}
    assert ids == {"T1-AD-1", "T1-AD-2", "T1-DU-1", "T2-AD-1"}  # 25 Dec show dropped


def test_matched_theaters_excludes_single_film_sites(run):
    dbp, _, _ = run
    df = A.latest(A.load_frame(db.connect(dbp)))
    m = A.matched_theaters(df)
    assert set(m["theater_id"]) == {"T1"}


def test_head_to_head_numbers(run):
    dbp, _, _ = run
    m = A.matched_theaters(A.latest(A.load_frame(db.connect(dbp))))
    h = A.head_to_head(m).iloc[0]
    assert h["seats_sold__avengers-doomsday"] == 340
    assert h["seats_sold__dune-part-three"] == 200
    assert h["seats_sold_ratio"] == 1.7
    assert h["sell_through_pct__avengers-doomsday"] == 68.0
    assert h["sell_through_pct__dune-part-three"] == 50.0
    assert h["sell_through_gap_pts"] == 18.0


def test_report_writes_files(run):
    _, base, tmp = run
    out = tmp / "rep"
    assert cli.main(base + ["report", "--out", str(out)]) == 0
    assert (out / "daily_gap.csv").exists()
    assert (out / "sell_through_by_day.png").exists()
    assert json.loads((out / "summary.json").read_text())["matched_theaters"] == 1


def test_client_refuses_writes_and_hold_urls():
    c = PoliteClient(proxy_url="", min_interval=0)
    with pytest.raises(WriteAttempted):
        c.request("POST", "https://example.com/seats")
    with pytest.raises(WriteAttempted):
        c.get("https://example.com/api/seat-hold/123")
    with pytest.raises(WriteAttempted):
        c.get("https://example.com/checkout/seats")


def test_snapshot_validation():
    s = Showing("x", "t", "dune-part-three", "1", "2026-12-18T19:00", "imax")
    with pytest.raises(ValueError):
        SeatSnapshot(s, "2026-12-01T00:00:00+00:00", seats_total=10, seats_sold=11)


def test_plan_runs(run, capsys):
    _, base, _ = run
    assert cli.main(base + ["plan"]) == 0
    assert "seat-map requests per snapshot run: 4" in capsys.readouterr().out


def test_site_spacing_holds_across_threads():
    """Many workers waiting on slow responses still start requests to one site
    at least `min_interval` apart; a different site isn't held up."""
    import threading
    import time

    starts = {"a.example": [], "b.example": []}
    lock = threading.Lock()

    class Slow:
        status_code = 200

    def fake_get(url, params=None, **kw):
        with lock:
            starts[url.split("/")[2]].append(time.monotonic())
        time.sleep(0.3)                     # slow proxy response
        return Slow()

    c = PoliteClient(proxy_url="", min_interval=0.1, scrapeops_api_key="")
    c._client.get = fake_get
    urls = ["https://a.example/x"] * 6 + ["https://b.example/x"] * 2
    t0 = time.monotonic()
    threads = [threading.Thread(target=c.get, args=(u,)) for u in urls]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - t0
    a = sorted(starts["a.example"])
    assert len(a) == 6 and min(y - x for x, y in zip(a, a[1:])) >= 0.1 - 1e-3
    assert min(starts["b.example"]) - t0 < 0.1     # other site not queued behind a.example
    assert elapsed < 6 * 0.3                        # overlapped, not one after another
    assert c.requests_made == 8 and c.seconds_per_request == pytest.approx(0.3, abs=0.1)


def test_hold_guard_matches_words_not_parts_of_names():
    c = PoliteClient(proxy_url="", min_interval=0, scrapeops_api_key="")
    for url in ("https://x.com/api/seat-hold/1", "https://x.com/Checkout/seats", "https://x.com/cart",
                "https://x.com/reservations/new", "https://x.com/orders/5", "https://x.com/seats/locked"):
        with pytest.raises(WriteAttempted):
            c.get(url)
    allowed = []
    c._throttle = lambda host: None
    c._client.get = lambda url, **kw: allowed.append(url) or type("R", (), {"status_code": 200})()
    for url in ("https://www.amctheatres.com/movie-theatres/chicago/amc-dine-in-block-37/showtimes/all",
                "https://x.com/movie-theatres/atlanta/amc-cartersville-12/showtimes",
                "https://x.com/showtimes/148289311/seats"):
        c.get(url)
    assert len(allowed) == 3


class _Resp:
    def __init__(self, code):
        self.status_code = code


def _scripted(client, codes):
    """Make the client's HTTP layer answer with these status codes in turn (last one repeats)."""
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(time.monotonic())
        return _Resp(codes[min(len(seen) - 1, len(codes) - 1)])

    client._client.get = fake_get
    return seen


def test_rejected_key_pauses_then_carries_on():
    c = PoliteClient(min_interval=0, scrapeops_api_key="k", auth_pause=0.1)
    seen = _scripted(c, [401, 401, 200])
    assert c.get("https://a.example/x").status_code == 200
    assert c.auth_pauses == 2                     # 0.1s, then 0.2s
    assert seen[1] - seen[0] >= 0.1 - 1e-3 and seen[2] - seen[1] >= 0.2 - 1e-3
    assert c._auth_down_since is None and c._auth_streak == 0   # reset after success


def test_rejected_key_for_too_long_stops_everything():
    from presale_tracker.fetch import ProxyAuthError
    c = PoliteClient(min_interval=0, scrapeops_api_key="k", auth_pause=0.05, auth_give_up=0.2)
    _scripted(c, [401])
    with pytest.raises(ProxyAuthError, match="kept rejecting the API key"):
        c.get("https://a.example/x")
    with pytest.raises(ProxyAuthError):           # later calls fail at once, no request made
        n = c.requests_made
        c.get("https://a.example/y")
    assert c.requests_made == n


def test_401_without_a_proxy_key_is_just_a_response():
    c = PoliteClient(proxy_url="", min_interval=0, scrapeops_api_key="")
    _scripted(c, [401])
    assert c.get("https://a.example/x").status_code == 401 and c.auth_pauses == 0
