"""The daily report as one self-contained HTML page, plus a PNG screenshot of it.

`report.html` holds the headline, the charts (embedded), the aggregate tables and the
data-integrity section, so one file shows both what the numbers are and how far they can
be trusted. `report.png` is a picture of that page, a record of what the day's report
looked like. The screenshot uses headless Edge or Chrome if one is installed and is skipped
quietly if not; nothing else depends on it.

Only aggregates appear here, never a raw seat map. The private page's integrity table names
showings by id and theater so a flagged number can be traced, so keep that report folder
private. The public variant (`public=True`, `presale-tracker report --public`) leaves that
table out, keeps only counts, and adds a plain-language "How to read this" section.
"""
from __future__ import annotations

import base64
import html
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import analysis as A

log = logging.getLogger("presale_tracker")

D, U = A.DOOMSDAY, A.DUNE
NAMES = {D: "Avengers: Doomsday", U: "Dune: Part Three"}
COLORS = {D: "#7a3db8", U: "#c8892b"}
VERDICT_COLORS = {"PASS": "#1a7f37", "WARN": "#9a6700", "FAIL": "#cf222e"}

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f4f5f7;color:#1f2328;font:15px/1.5 "Segoe UI",system-ui,-apple-system,Roboto,Helvetica,Arial,sans-serif}
main{max-width:1000px;margin:0 auto;padding:28px 24px 40px}
h1{font-size:24px;margin:0 0 2px}
h2{font-size:17px;margin:30px 0 10px;padding-bottom:6px;border-bottom:1px solid #d8dde3}
.sub{color:#59636e;margin:0 0 18px;font-size:14px}
.cards{display:flex;gap:12px;flex-wrap:wrap}
.card{background:#fff;border:1px solid #d8dde3;border-radius:8px;padding:12px 16px;min-width:150px;flex:1}
.card .k{font-size:12px;color:#59636e;text-transform:uppercase;letter-spacing:.04em}
.card .v{font-size:26px;font-weight:600;line-height:1.2}
.card .n{font-size:12px;color:#59636e}
.badge{display:inline-block;color:#fff;font-weight:700;border-radius:6px;padding:3px 12px;font-size:15px;letter-spacing:.03em}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #d8dde3;font-size:13.5px}
th,td{padding:6px 10px;border-bottom:1px solid #eaeef2;text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{background:#f0f2f5;font-weight:600}
.charts{display:flex;gap:12px;flex-wrap:wrap}
.charts img{max-width:100%;border:1px solid #d8dde3;border-radius:8px;background:#fff}
ul{margin:6px 0 6px 20px;padding:0}
li{margin:2px 0}
.warn{color:#9a6700}.bad{color:#cf222e}.muted{color:#59636e}
td.l{text-align:left;white-space:normal}
.foot{margin-top:28px;font-size:12.5px;color:#59636e}
"""


def _e(x) -> str:
    return html.escape(str(x))


def _num(x, digits: int = 0, suffix: str = "") -> str:
    if x is None or (isinstance(x, float) and x != x):
        return "–"
    return f"{x:,.{digits}f}{suffix}"


def _table(headers: list[str], rows: list[list[str]], wrap_last: bool = False) -> str:
    """Cells are already-escaped strings. `wrap_last` left-aligns and wraps the last column (free text)."""
    th = "".join(f"<th>{_e(h)}</th>" for h in headers)
    trs = []
    for r in rows:
        cells = "".join(f'<td class="l">{c}</td>' if wrap_last and i == len(r) - 1 else f"<td>{c}</td>"
                        for i, c in enumerate(r))
        trs.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(trs)}</tbody></table>"


def _col(df: pd.DataFrame, metric: str, film: str):
    return df.get(f"{metric}__{film}")


def _film_rows(wide: pd.DataFrame, key: str, limit: int | None = None) -> list[list[str]]:
    rows = []
    for _, r in wide.iterrows():
        def g(m, f):
            v = r.get(f"{m}__{f}")
            return None if v is None else v
        rows.append([
            _e(r[key]),
            _num(g("showings", D)), _num(g("sell_through_pct", D), 1, "%"), _num(g("sold_out_showings", D)),
            _num(g("showings", U)), _num(g("sell_through_pct", U), 1, "%"), _num(g("sold_out_showings", U)),
            _num(r.get("sell_through_gap_pts"), 1),
        ])
    return rows[:limit] if limit else rows


FILM_COLS = ["Doomsday showings", "sell-through", "sold out", "Dune showings", "sell-through", "sold out",
             "gap (pts)"]


def _charts_html(charts: list[Path]) -> str:
    imgs = []
    for p in charts:
        try:
            b64 = base64.b64encode(Path(p).read_bytes()).decode("ascii")
        except OSError:
            continue
        imgs.append(f'<img alt="{_e(Path(p).stem)}" src="data:image/png;base64,{b64}" width="466">')
    return f'<div class="charts">{"".join(imgs)}</div>' if imgs else ""


def _integrity_html(s: dict | None) -> str:
    if not s:
        return ""
    v, c, snaps = s["verification"], s["corrections"], s["snapshots"]
    color = VERDICT_COLORS.get(s["verdict"], "#59636e")
    requests = sum(r["requests"] for r in s["runs"])
    cards = [
        ("Live checks", _num(v["checks"]), f'{_num(v["rounds"])} round(s), {_num(v["rechecks"])} recheck(s)'),
        ("Agree with live page", _num(v["agree_pct"], 1, "%") if v["agree_pct"] is not None else "–",
         f'{v["ok"]} ok, {v["warn"]} warn, {v["fail"]} fail, {v["error"]} unread'),
        ("Fresh read vs live", "–" if v["recent_max_abs_sold_diff"] is None
         else f'{v["recent_median_abs_sold_diff"]:g} seat(s)', "median gap; max "
         + ("–" if v["recent_max_abs_sold_diff"] is None else f'{v["recent_max_abs_sold_diff"]:g}')),
        ("Flagged on capture", _num(snaps["flagged"]), f'of {_num(snaps["total"])} snapshots'),
        ("Corrected", _num(c["quarantined_by_verification"] + c["quarantined_by_audit"]),
         "reads a second read contradicted, left out of the numbers"),
    ]
    cards_html = "".join(f'<div class="card"><div class="k">{_e(k)}</div><div class="v">{_e(val)}</div>'
                         f'<div class="n">{_e(n)}</div></div>' for k, val, n in cards)
    lis = "".join(f'<li class="warn">{_e(m)}</li>' for m in s["reasons"])
    lis += "".join(f"<li>{_e(m)}</li>" for m in s["notes"])
    events = ""
    if s.get("events_withheld"):                       # the public page: counts only, no theaters or showing ids
        events = (f"<p class='muted' style='font-size:13px;margin-top:14px'>{_num(s['events_withheld'])} check(s) did not "
                  f"simply agree today. The detail of each (theater, showing, both readings) is kept privately and "
                  f"is not published here.</p>")
    elif s["events"]:
        rows = [[_e(e["checked_at"][11:16] + "Z"), _e(e["kind"]), _e(e["theater"] or ""), _e(e["showing_id"]),
                 _e(e["stored"]), _e(e["live"]), _e(e["verdict"]), f'{_e(e["reason"] or "")} ({_e(e["action"])})']
                for e in s["events"]]
        events = ("<h3 style='font-size:14px;margin:16px 0 6px'>Checks that did not simply agree</h3>"
                  + _table(["time", "kind", "theater", "showing", "stored", "live", "verdict", "detail"], rows, wrap_last=True))
    runs = ""
    if s["runs"]:
        rows = [[_e(r["run_id"][11:16] + "Z"), _num(r["planned"]), _num(r["ok"]), _num(r["failed"]),
                 _num(r["requests"]), f'{r["rounds"]} / {r["target_rounds"]}', _e(r["stopped"] or "")]
                for r in s["runs"]]
        runs = ("<h3 style='font-size:14px;margin:16px 0 6px'>Runs</h3>"
                + _table(["started", "seat maps", "read", "failed", "requests", "verification rounds", "stopped"], rows))
    method = (
        "<p class='muted' style='font-size:13px;margin-top:14px'>How this is checked: every run rereads a handful "
        "of public seat pages while it goes (the newest three stored, any flagged as odd, a sold-out one, and a "
        "random few from both films) and compares them with what was stored, at least six times per run. "
        "A mismatch is reread once more; if two live reads agree against the stored value, the stored value is "
        "quarantined (kept, but left out of every number here) and replaced. A &ldquo;sold out&rdquo; that the next "
        "read contradicts is quarantined too. What this cannot catch: both reads come through the same route to "
        "the same site, so an error that repeats identically would pass.</p>")
    return (f'<h2>Data integrity <span class="badge" style="background:{color}">{_e(s["verdict"])}</span></h2>'
            f'<div class="cards">{cards_html}</div>'
            f'{"<ul>" + lis + "</ul>" if lis else ""}{events}{runs}{method}'
            f'<p class="muted" style="font-size:13px">Requests sent today, retries and checks included: '
            f'{_num(requests)}.</p>')


VERDICT_NOTE = {"PASS": "every check agreed", "WARN": "see reasons", "FAIL": "see reasons",
                "NOT VERIFIED": "stored before live checking existed", "NO DATA": "nothing stored"}


def _by_day_html(rows: list[dict] | None) -> str:
    """The record of every day's checking, oldest first."""
    if not rows:
        return ""
    body = []
    for r in rows:
        color = VERDICT_COLORS.get(r["verdict"], "#59636e")
        note = "; ".join(r.get("reasons") or []) or VERDICT_NOTE.get(r["verdict"], "")
        if r.get("stored_before_checks"):
            note = (note + "; " if note else "") + f'{_num(r["stored_before_checks"])} stored before checking began that day'
        body.append([_e(r["day"]),
                     f'<span class="badge" style="background:{color};font-size:12px;padding:1px 8px">{_e(r["verdict"])}</span>',
                     _num(r["snapshots"]), _num(r["live_checks"]),
                     _num(r["agree_pct"], 1, "%") if r["agree_pct"] is not None else "–",
                     _num(r["rounds"]), _num(r["flagged"]), _num(r["left_out"]), _e(note)])
    return ("<h2>Every day so far</h2>"
            + _table(["day (UTC)", "verdict", "seat maps stored", "live checks", "agree", "rounds", "flagged",
                      "left out", "note"], body, wrap_last=True)
            + "<p class='muted' style='font-size:13px'>A day with live checks, none of which disagreed, is PASS. A day "
              "captured before the live checks existed is NOT VERIFIED rather than assumed fine. &ldquo;Left "
              "out&rdquo; counts reads taken that day that a later read contradicted: they stay in the database "
              "but are excluded from every number here, including the ones found out days afterwards.</p>")


def _reading_html() -> str:
    """The public page's plain-language caveats: what the numbers are and are not."""
    items = [
        "<b>Sell-through</b> is seats the public seat map shows as taken, divided by seats on sale for the showings "
        "tracked. A seat held in someone's cart shows as taken until it is released, so it is not the same as a "
        "ticket sold.",
        "<b>A dip is not always cancellations.</b> When a cinema adds showtimes, the seats on sale grow, so "
        "sell-through can fall while seats sold keep rising. Compare days with that in mind.",
        "<b>The first day is partial.</b> The 1 December capture was one run that crossed midnight, so it covers fewer "
        "showings than later days.",
        "<b>One chain, one sample.</b> AMC cinemas only, for 17&ndash;20 December showings. Not every screen, and "
        "not a box office forecast.",
        "<b>Earlier sales are in the totals.</b> Doomsday has been on sale for months; this curve starts on 1 "
        "December, so the totals include sales before it.",
        "<b>Private rentals are left out.</b> A cinema booked out by one group is not seats on sale.",
    ]
    return "<h2>How to read this</h2><ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>"


def render(df: pd.DataFrame, tables: dict[str, pd.DataFrame], charts: list[Path], integrity: dict | None,
           by_day: list[dict] | None = None, public: bool = False) -> str:
    overall = tables["overall_matched.csv"]
    top = overall.iloc[0] if not overall.empty else pd.Series(dtype=float)

    def t(metric, film):
        return top.get(f"{metric}__{film}")

    gap = top.get("sell_through_gap_pts")
    cur = A.latest(df)
    cards = [
        (NAMES[D], _num(t("sell_through_pct", D), 1, "%"),
         f'{_num(t("seats_sold", D))} seats sold, {_num(t("sold_out_showings", D))} showings sold out'),
        (NAMES[U], _num(t("sell_through_pct", U), 1, "%"),
         f'{_num(t("seats_sold", U))} seats sold, {_num(t("sold_out_showings", U))} showings sold out'),
        ("Gap", _num(gap, 1, " pts") if gap == gap else "–", "Doomsday minus Dune, matched theaters"),
        ("Coverage", _num(cur[["chain", "theater_id"]].drop_duplicates().shape[0]),
         f'theaters, {_num(cur["showing_id"].nunique())} showings'),
    ]
    cards_html = "".join(f'<div class="card"><div class="k">{_e(k)}</div><div class="v">{_e(v)}</div>'
                         f'<div class="n">{_e(n)}</div></div>' for k, v, n in cards)

    fmt = tables["by_format.csv"]
    fmt_rows = []
    if not fmt.empty:
        for g, sub in fmt.groupby("fmt_group"):
            by_film = {r["film"]: r for _, r in sub.iterrows()}

            def cell(f, k, d=1, s=""):
                r = by_film.get(f)
                return _num(None if r is None else r[k], d, s)
            fmt_rows.append([_e(g), cell(D, "showings", 0), cell(D, "sell_through_pct", 1, "%"),
                             cell(U, "showings", 0), cell(U, "sell_through_pct", 1, "%")])
    daily = tables["daily_gap.csv"].tail(14)
    daily_rows = []
    for _, r in daily.iterrows():
        daily_rows.append([_e(r["capture_date"]), _num(r.get(f"sell_through_pct__{D}"), 1, "%"),
                           _num(r.get(f"sell_through_pct__{U}"), 1, "%"), _num(r.get("sell_through_gap_pts"), 1)])

    day = str(df["capture_date"].max())
    gen = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Presale tracker {_e(day)}</title>
<style>{CSS}</style></head><body><main>
<h1>Avengers: Doomsday vs Dune: Part Three</h1>
<p class="sub">AMC opening-weekend presale seat maps, snapshot of {_e(day)} (UTC). Generated {_e(gen)}.
Matched theaters: only cinemas that show both films.</p>
<div class="cards">{cards_html}</div>
{_reading_html() if public else ""}
{_integrity_html(integrity)}
{_by_day_html(by_day)}
<h2>Sell-through over time</h2>
{_charts_html(charts)}
{_table(["capture date", "Doomsday", "Dune", "gap (pts)"], daily_rows) if daily_rows else ""}
<h2>By country</h2>{_table(["country"] + FILM_COLS, _film_rows(tables["by_country.csv"], "country"))}
<h2>By format</h2>{_table(["format", "Doomsday showings", "sell-through", "Dune showings", "sell-through"], fmt_rows) if fmt_rows else ""}
<h2>By show date</h2>{_table(["show date"] + FILM_COLS, _film_rows(tables["by_show_date.csv"], "show_date"))}
<h2>Top cities by showings</h2>{_table(["city"] + FILM_COLS, _film_rows(_top_cities(tables["by_city.csv"]), "city", 12))}
<p class="foot">Public seat maps only, read with plain GET requests: no sign-in, no seat is ever selected or held,
at most one request every 3 seconds to the site. Aggregates only; raw seat maps are never published.
Seat counts are what the public map shows as taken, so seats held in someone's cart count as taken
until they are released.</p>
</main></body></html>"""


def _top_cities(by_city: pd.DataFrame) -> pd.DataFrame:
    if by_city.empty:
        return by_city
    zero = pd.Series(0.0, index=by_city.index)
    n = sum(by_city.get(f"showings__{f}", zero).fillna(0) for f in (D, U))
    return by_city.assign(_n=n).sort_values("_n", ascending=False).drop(columns="_n")


# --- screenshot ---------------------------------------------------------------------

def find_browser() -> str | None:
    names = ("msedge", "msedge.exe", "chrome", "chrome.exe", "google-chrome", "chromium", "chromium-browser")
    fixed = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
             "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    for c in [shutil.which(n) for n in names] + fixed:
        if c and Path(c).exists():
            return c
    return None


EXIT_GRACE_S = 10.0     # once the picture is written, the browser gets this long to exit before it is killed


def take_screenshot(html_path: Path, png_path: Path, width: int = 1040, max_height: int = 7000,
                    timeout: float = 60.0, attempts: int = 2) -> bool:
    """Render the page with a headless browser and crop the picture to the content.
    Tries `attempts` times (a headless browser now and then stalls). Returns False (and
    logs why) if there is no browser or it never produces a picture; never raises."""
    exe = find_browser()
    if exe is None:
        log.info("no Edge or Chrome found: report screenshot skipped (report.html is still written)")
        return False
    # Absolute paths: Edge does not write a relative --screenshot path, and the daily run's
    # reports/ folder is relative.
    png_path = Path(png_path).resolve()
    uri = Path(html_path).resolve().as_uri()
    produced = False
    for n in range(1, max(1, attempts) + 1):
        png_path.unlink(missing_ok=True)
        try:
            # own profile folder: the screenshot never joins (or disturbs) a browser that is already open
            with tempfile.TemporaryDirectory(prefix="presale-shot-", ignore_cleanup_errors=True) as profile:
                cmd = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                       "--no-default-browser-check", f"--user-data-dir={profile}",
                       f"--window-size={width},{max_height}", f"--screenshot={png_path}", uri]
                produced = _run_browser(cmd, png_path, timeout)
        except OSError as e:                                   # cannot start it at all: trying again will not help
            log.warning("report screenshot failed: %s", e)
            return False
        if produced:
            break
        log.warning("report screenshot attempt %d of %d produced no picture", n, attempts)
    if not produced:
        return False
    try:
        _crop_to_content(png_path)
    except Exception as e:                                     # an uncropped picture is still a picture
        log.warning("could not crop the screenshot: %s", e)
    return True


def _run_browser(cmd: list[str], png_path: Path, timeout: float) -> bool:
    """Start the browser and wait for the picture. True once it exists, even if the browser
    is slow to exit afterwards (it is killed after EXIT_GRACE_S); False after `timeout`."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    start = time.monotonic()
    seen: float | None = None                                  # when the picture first showed up
    try:
        while True:
            exited = proc.poll() is not None                   # asked first: a picture written before the exit is seen below
            written = png_path.exists() and png_path.stat().st_size > 0
            if exited:
                return written
            now = time.monotonic()
            if written and seen is None:
                seen = now
            if seen is not None and now - seen > EXIT_GRACE_S:
                return True
            if now - start > timeout:
                log.warning("report screenshot timed out after %ds", timeout)
                return written
            time.sleep(0.1)
    finally:
        if proc.poll() is None:
            _kill_tree(proc)


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=20)
        else:
            proc.kill()
    except Exception:
        pass


def _crop_to_content(png_path: Path, margin: int = 28) -> None:
    from PIL import Image, ImageChops
    im = Image.open(png_path).convert("RGB")
    bg = Image.new("RGB", im.size, im.getpixel((im.width - 1, im.height - 1)))
    box = ImageChops.difference(im, bg).getbbox()
    if box:
        im.crop((0, 0, im.width, min(im.height, box[3] + margin))).save(png_path)


# --- entry point ----------------------------------------------------------------------

def build(out: Path, df: pd.DataFrame, tables: dict[str, pd.DataFrame], charts: list[Path],
          integrity: dict | None, screenshot: bool = True, by_day: list[dict] | None = None,
          public: bool = False) -> list[Path]:
    page = Path(out) / "report.html"
    page.write_text(render(df, tables, charts, integrity, by_day=by_day, public=public), encoding="utf-8")
    written = [page]
    if os.getenv("PRESALE_NO_SCREENSHOT"):                     # set by the tests
        screenshot = False
    if screenshot and take_screenshot(page, Path(out) / "report.png"):
        written.append(Path(out) / "report.png")
    return written
