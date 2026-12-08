"""`presale-tracker run`: the one-command daily job, on the offline fixture chain."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from presale_tracker import Settings, cli, db, pipeline
from presale_tracker import run as run_pipeline

FIX = Path(__file__).parent / "fixtures"
THEATERS = str(FIX / "theaters.csv")


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_DIR", str(FIX))
    monkeypatch.chdir(tmp_path)          # default data/ and reports/ land in tmp


def _run(*extra):
    return cli.main(["run", "--theaters", THEATERS, "--interval", "0", *extra])


def test_one_command_does_everything(tmp_path, capsys):
    assert _run() == 0
    out = tmp_path / "reports" / pipeline._today()
    assert (out / "summary.json").exists() and (out / "sell_through_by_day.png").exists()
    assert json.loads((out / "summary.json").read_text())["showings"] == 4
    printed = capsys.readouterr().out
    assert "4 ok" in printed and "avengers-doomsday" in printed and "68.0%" in printed


def test_rerun_same_day_resumes_instead_of_repeating(tmp_path):
    assert _run() == 0
    conn = db.connect(tmp_path / "data" / "presales.sqlite")
    res = pipeline.run(Settings(theaters=THEATERS, interval=0))
    assert res.discovered is None                      # discover not due again
    assert (res.stats.attempted, res.stats.skipped) == (0, 4)
    assert res.ok and res.report_dir is not None       # report still rebuilt
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 4


def test_fresh_retakes_and_rediscover_forces_discover():
    assert _run() == 0
    res = pipeline.run(Settings(theaters=THEATERS, interval=0), fresh=True, rediscover=True)
    assert res.discovered == 4 and res.stats.attempted == 4


def test_interrupted_run_picks_up_the_rest(tmp_path):
    assert _run("--limit", "1") == 0                   # as if stopped after one seat map
    res = pipeline.run(Settings(theaters=THEATERS, interval=0))
    assert (res.stats.attempted, res.stats.skipped) == (3, 1)


def test_discover_due_when_stale_or_theater_added(tmp_path):
    conn = db.connect(tmp_path / "x.sqlite")
    ths = cli.read_theaters(THEATERS)
    assert pipeline.needs_discover(conn, ths, 3)        # empty database
    pipeline.discover(conn, ths[:1], 0)
    assert pipeline.needs_discover(conn, ths, 3)        # T2 is new in the list
    pipeline.discover(conn, ths, 0)
    assert not pipeline.needs_discover(conn, ths, 3)
    old = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat(timespec="seconds")
    db.set_meta(conn, "last_discover", old)
    assert pipeline.needs_discover(conn, ths, 3)


def test_trial_uses_one_cinema_and_its_own_files(tmp_path):
    assert _run("--trial") == 0
    conn = db.connect(tmp_path / "data" / "trial.sqlite")
    assert {r[0] for r in conn.execute("SELECT theater_id FROM theaters")} == {"T1"}
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 3
    assert (tmp_path / "reports" / "trial" / pipeline._today() / "summary.json").exists()
    assert not (tmp_path / "data" / "presales.sqlite").exists()


def test_options_work_after_the_command(tmp_path):
    dbp = str(tmp_path / "o.sqlite")
    assert cli.main(["discover", "--theaters", THEATERS, "--db", dbp, "--interval", "0"]) == 0
    assert cli.main(["--db", dbp, "--interval", "0", "snapshot"]) == 0
    assert db.connect(dbp).execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 4


def test_plan_uses_measured_speed(tmp_path, capsys):
    assert _run() == 0
    conn = db.connect(tmp_path / "data" / "presales.sqlite")
    db.set_meta(conn, "seconds_per_request", "9.00")
    assert cli.main(["plan"]) == 0
    assert "with 24 workers, 9.0s per response (measured on the last run)" in capsys.readouterr().out


def test_estimate_takes_the_slower_of_workers_and_site_spacing(tmp_path):
    conn = db.connect(tmp_path / "e.sqlite")
    db.set_meta(conn, "seconds_per_request", "31")
    # 12 workers could do one every 2.6 s, but a site gets one start every ~3.75 s
    assert pipeline.estimate(conn, 5000, 3.0, 12)[0] == pytest.approx(5000 * 3.75 + 31)
    # one worker: limited by the 31 s wait instead
    assert pipeline.estimate(conn, 100, 3.0, 1)[0] == pytest.approx(3100 + 31)


def test_parallel_keeps_going_after_errors():
    def work(x):
        if x == 2:
            raise ValueError("boom")
        return x * 10
    got = {it: (res, type(err).__name__ if err else None) for it, res, err in pipeline.parallel(work, [1, 2, 3], 3)}
    assert got == {1: (10, None), 2: (None, "ValueError"), 3: (30, None)}


def test_parallel_and_sequential_give_the_same_snapshots(tmp_path):
    ths = cli.read_theaters(THEATERS)
    rows = []
    for w in (1, 4):
        conn = db.connect(tmp_path / f"w{w}.sqlite")
        pipeline.discover(conn, ths, 0, workers=w)
        assert pipeline.snapshot(conn, 0, workers=w).ok == 4
        rows.append(sorted(conn.execute("SELECT showing_id, seats_total, seats_sold FROM snapshots")))
    assert rows[0] == rows[1]


def test_missing_proxy_warns_for_real_chains(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("SCRAPEOPS_API_KEY", raising=False)
    monkeypatch.delenv("SCRAPER_PROXY_URL", raising=False)
    csv = tmp_path / "t.csv"
    csv.write_text("chain,theater_id,name,city,country\nregal,x,X,Y,US\n")
    res = pipeline.run(Settings(theaters=str(csv), interval=0))
    assert not res.ok
    assert "no SCRAPEOPS_API_KEY" in caplog.text


def test_limit_covers_both_films():
    from presale_tracker.models import Showing
    shows = [Showing("x", "t", f, f + str(i), "2026-12-18T19:00", "standard")
             for f, n in (("avengers-doomsday", 3), ("dune-part-three", 2)) for i in range(n)]
    assert [s.showing_id for s in pipeline.spread_by_film(shows)][:3] == \
        ["avengers-doomsday0", "dune-part-three0", "avengers-doomsday1"]


def test_failed_seat_map_is_retried_once_at_the_end(tmp_path, monkeypatch):
    from presale_tracker.chains.fixture import FixtureAdapter as Fixture
    calls = {}
    real = Fixture.seat_snapshot

    def flaky(self, s):
        calls[s.showing_id] = calls.get(s.showing_id, 0) + 1
        if s.showing_id == "T1-AD-1" and calls[s.showing_id] == 1:
            raise TimeoutError("proxy timed out")
        if s.showing_id == "T2-AD-1":
            raise TimeoutError("always down")
        return real(self, s)

    monkeypatch.setattr(Fixture, "seat_snapshot", flaky)
    conn = db.connect(tmp_path / "r.sqlite")
    pipeline.discover(conn, cli.read_theaters(THEATERS), 0)
    st = pipeline.snapshot(conn, 0)
    assert (st.ok, st.failed, st.retried) == (3, 1, 2)
    assert calls["T1-AD-1"] == 2 and calls["T2-AD-1"] == 2 and calls["T1-DU-1"] == 1
    assert "(2 retried)" in str(st)


def test_second_run_is_refused_while_one_is_going(tmp_path, caplog):
    from presale_tracker.runguard import single_run
    with single_run():
        assert _run() == 2
    assert "another presale-tracker run is in progress" in caplog.text
    assert _run() == 0                                  # lock released


def test_presale_db_env_sets_the_default_database(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "p.sqlite"
    monkeypatch.setenv("PRESALE_DB", str(target))
    assert _run() == 0
    assert target.exists() and not (tmp_path / "data" / "presales.sqlite").exists()


def test_run_stops_cleanly_when_proxy_keeps_rejecting_the_key(tmp_path, monkeypatch, capsys):
    from presale_tracker.chains.fixture import FixtureAdapter as Fixture
    from presale_tracker.fetch import ProxyAuthError
    real = Fixture.seat_snapshot
    calls = []

    def dead_after_two(self, s):
        calls.append(s.showing_id)
        if len(calls) > 2:
            raise ProxyAuthError("proxy kept rejecting the API key")
        return real(self, s)

    monkeypatch.setattr(Fixture, "seat_snapshot", dead_after_two)
    assert cli.main(["run", "--theaters", THEATERS, "--interval", "0", "--workers", "1"]) == 1
    out = capsys.readouterr().out
    assert "2 ok" in out and "STOPPED EARLY, 2 not tried" in out
    assert len(calls) == 3                           # no retry pass, nothing after the stop
    monkeypatch.setattr(Fixture, "seat_snapshot", real)
    res = pipeline.run(Settings(theaters=THEATERS, interval=0))   # next run picks up the rest
    assert (res.stats.ok, res.stats.skipped) == (2, 2) and res.ok


def test_stop_on_rejected_key_also_works_with_parallel_workers(monkeypatch, capsys):
    from presale_tracker.chains.fixture import FixtureAdapter as Fixture
    from presale_tracker.fetch import ProxyAuthError

    def dead(self, s):
        raise ProxyAuthError("proxy kept rejecting the API key")

    monkeypatch.setattr(Fixture, "seat_snapshot", dead)
    assert cli.main(["run", "--theaters", THEATERS, "--interval", "0", "--workers", "4"]) == 1
    assert "0 ok" in capsys.readouterr().out
