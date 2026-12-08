"""The HTML report page and its PNG screenshot."""
import io
import re
import time
from pathlib import Path

import pytest

from presale_tracker import analysis as A
from presale_tracker import cli, db, htmlreport, pipeline

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_DIR", str(FIX))
    dbp = tmp_path / "t.sqlite"
    base = ["--db", str(dbp), "--interval", "0"]
    assert cli.main(base + ["discover", "--theaters", str(FIX / "theaters.csv")]) == 0
    assert cli.main(base + ["snapshot", "--no-verify"]) == 0
    return db.connect(dbp)


# --- the page -------------------------------------------------------------------------

def test_page_is_self_contained_and_shows_the_numbers(conn, tmp_path):
    out = tmp_path / "rep"
    files, summary = pipeline.build_report(conn, out)
    page = (out / "report.html").read_text(encoding="utf-8")
    assert out / "report.html" in files
    assert "Avengers: Doomsday" in page and "Dune: Part Three" in page
    assert "data:image/png;base64," in page                                  # the charts are inside the file
    assert not re.search(r"""(?:src|href)\s*=\s*["']https?:""", page)       # nothing is fetched from the network
    assert summary["verdict"] in page                                        # the day's integrity badge
    assert not (out / "report.png").exists()                                 # tests never start a browser


def test_names_in_the_integrity_table_are_escaped(conn, tmp_path):
    day = str(A.load_frame(conn)["capture_date"].max())
    chain, sid = conn.execute("SELECT chain, showing_id FROM showings WHERE theater_id = 'T1' LIMIT 1").fetchone()
    conn.execute("UPDATE theaters SET name = ? WHERE theater_id = 'T1'", ('<script>alert(1)</script> & "Co"',))
    rid = f"{day}T00:00:00+00:00"
    conn.execute("INSERT INTO runs (run_id, started_at, planned, ok, requests, target_rounds, rounds) "
                 "VALUES (?, ?, 4, 4, 5, 1, 1)", (rid, rid))
    db.insert_verification(
        conn, run_id=rid, round=1, checked_at=f"{day}T01:00:00+00:00", kind="recent", chain=chain, showing_id=sid,
        stored_at=f"{day}T00:30:00+00:00", stored_total=100, stored_sold=50, stored_sold_out=0, live_total=100,
        live_sold=90, live_sold_out=0, gap_seconds=60.0, verdict="fail", reason="sold seats rose by 40 <b>",
        action="unresolved")
    conn.commit()

    out = tmp_path / "rep"
    _, summary = pipeline.build_report(conn, out)
    page = (out / "report.html").read_text(encoding="utf-8")
    assert "script" in summary["events"][0]["theater"]                       # the raw name did reach the table...
    assert "<script>alert(1)</script>" not in page and "<b>" not in page      # ...but only escaped
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_report_files_are_still_written_if_the_page_fails(conn, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("template bug")

    monkeypatch.setattr(htmlreport, "build", boom)
    files, _ = pipeline.build_report(conn, tmp_path / "rep")
    names = {p.name for p in files}
    assert {"summary.json", "daily_gap.csv", "sell_through_by_day.png"} <= names and "report.html" not in names


# --- the screenshot -------------------------------------------------------------------

def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, "PNG")
    return buf.getvalue()


class FakeBrowser:
    """Stands in for headless Edge. Like the real one, it writes the picture only when the
    --screenshot path is absolute (a relative one is lost, which is what happened on the first
    real run)."""
    cmds: list = []

    def __init__(self, cmd, **kw):
        FakeBrowser.cmds.append(cmd)
        shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
        if Path(shot).is_absolute():
            Path(shot).write_bytes(_png())

    def poll(self):
        return 0                                     # exited


def test_screenshot_gets_absolute_paths_even_when_the_report_folder_is_relative(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("reports/2026-12-04").mkdir(parents=True)
    page = Path("reports/2026-12-04/report.html")
    page.write_text("<html></html>", encoding="utf-8")
    FakeBrowser.cmds.clear()
    monkeypatch.setattr(htmlreport, "find_browser", lambda: "fake-edge")
    monkeypatch.setattr(htmlreport.subprocess, "Popen", FakeBrowser)

    assert htmlreport.take_screenshot(page, Path("reports/2026-12-04/report.png")) is True
    cmd = FakeBrowser.cmds[0]
    assert f"--screenshot={tmp_path.resolve() / 'reports' / '2026-12-04' / 'report.png'}" in cmd
    assert cmd[-1] == page.resolve().as_uri()
    assert (tmp_path / "reports/2026-12-04/report.png").stat().st_size > 0


def test_no_browser_means_no_screenshot_and_no_error(tmp_path, monkeypatch):
    monkeypatch.setattr(htmlreport, "find_browser", lambda: None)
    assert htmlreport.take_screenshot(tmp_path / "a.html", tmp_path / "a.png") is False
    assert not (tmp_path / "a.png").exists()


def test_a_browser_that_fails_to_start_or_to_write_is_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(htmlreport, "find_browser", lambda: "fake-edge")
    (tmp_path / "a.html").write_text("<html></html>", encoding="utf-8")

    def cannot_start(*a, **k):
        raise OSError("no such program")

    monkeypatch.setattr(htmlreport.subprocess, "Popen", cannot_start)
    assert htmlreport.take_screenshot(tmp_path / "a.html", tmp_path / "a.png") is False

    class Silent:                                    # starts fine, exits, writes nothing
        starts = 0

        def __init__(self, *a, **k):
            Silent.starts += 1

        def poll(self):
            return 0

    monkeypatch.setattr(htmlreport.subprocess, "Popen", Silent)
    assert htmlreport.take_screenshot(tmp_path / "a.html", tmp_path / "a.png") is False
    assert Silent.starts == 2                        # it tried twice before giving up


class Stuck:
    """A browser that never exits. `writes` says whether it wrote the picture first."""
    starts = 0
    killed = 0
    writes = False

    def __init__(self, cmd, **kw):
        Stuck.starts += 1
        self.pid = 0
        if Stuck.writes:
            shot = next(a for a in cmd if a.startswith("--screenshot="))[len("--screenshot="):]
            Path(shot).write_bytes(_png())

    def poll(self):
        return None


@pytest.fixture()
def stuck(monkeypatch):
    Stuck.starts = Stuck.killed = 0
    Stuck.writes = False
    monkeypatch.setattr(htmlreport, "find_browser", lambda: "fake-edge")
    monkeypatch.setattr(htmlreport.subprocess, "Popen", Stuck)
    monkeypatch.setattr(htmlreport, "_kill_tree", lambda proc: setattr(Stuck, "killed", Stuck.killed + 1))
    monkeypatch.setattr(htmlreport, "EXIT_GRACE_S", 0.2)
    return Stuck


def test_a_picture_that_is_written_counts_even_if_the_browser_will_not_exit(tmp_path, stuck):
    stuck.writes = True
    (tmp_path / "a.html").write_text("<html></html>", encoding="utf-8")
    t0 = time.monotonic()
    assert htmlreport.take_screenshot(tmp_path / "a.html", tmp_path / "a.png", timeout=30) is True
    assert time.monotonic() - t0 < 5                 # it did not sit out the whole timeout
    assert stuck.starts == 1 and stuck.killed == 1 and (tmp_path / "a.png").stat().st_size > 0


def test_a_browser_that_hangs_without_a_picture_is_killed_and_tried_once_more(tmp_path, stuck):
    (tmp_path / "a.html").write_text("<html></html>", encoding="utf-8")
    assert htmlreport.take_screenshot(tmp_path / "a.html", tmp_path / "a.png", timeout=0.3) is False
    assert stuck.starts == 2 and stuck.killed == 2


@pytest.mark.skipif(htmlreport.find_browser() is None, reason="no Edge or Chrome installed")
def test_a_real_browser_writes_the_screenshot_for_a_relative_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("rep").mkdir()
    Path("rep/report.html").write_text("<!DOCTYPE html><html><body><h1>hello</h1></body></html>", encoding="utf-8")
    assert htmlreport.take_screenshot(Path("rep/report.html"), Path("rep/report.png"), width=400, max_height=300,
                                      timeout=30)
    assert (tmp_path / "rep" / "report.png").stat().st_size > 0
