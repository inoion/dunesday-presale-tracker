"""Write aggregate CSVs and charts. Only aggregates are published, never raw seat maps."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from . import analysis as A  # noqa: E402
from . import htmlreport  # noqa: E402

log = logging.getLogger("presale_tracker")

COLORS = {A.DOOMSDAY: "#7a3db8", A.DUNE: "#c8892b"}
LABELS = {A.DOOMSDAY: "Avengers: Doomsday", A.DUNE: "Dune: Part Three"}


def build(df: pd.DataFrame, out_dir: str | Path, integrity: dict | None = None,
          screenshot: bool = True, by_day: list[dict] | None = None, public: bool = False) -> list[Path]:
    """Write every report file. With `integrity` (integrity.summarize) it also writes
    integrity.json and puts the verdict in summary.json; the HTML page and its PNG
    screenshot are always written (the screenshot only if a browser is installed).
    `by_day` (integrity.by_day) adds the day-by-day record (page + integrity_by_day.csv).
    `public` is for publishing: pass an `integrity` that has had its per-check list taken
    out (integrity.public_view); the page then carries a "How to read this" section."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    cur = A.latest(df)
    matched = A.matched_theaters(cur)
    tables = {
        "overall_matched.csv": A.head_to_head(matched),
        "by_country.csv": A.head_to_head(matched, by=["country"]),
        "by_chain.csv": A.head_to_head(matched, by=["chain"]),
        "by_city.csv": A.head_to_head(matched, by=["country", "city"]),
        "by_format.csv": A.sell_through(cur, by=["fmt_group"]),
        "by_show_date.csv": A.head_to_head(matched, by=["show_date"]),
        "daily_gap.csv": A.daily_gap(df),
    }
    for name, t in tables.items():
        p = out / name
        t.to_csv(p, index=False)
        written.append(p)

    summary = A.summary(df)
    if integrity:
        v = integrity["verification"]
        summary["integrity"] = {"verdict": integrity["verdict"], "live_checks": v["checks"],
                                "rounds": v["rounds"], "agree_pct": v["agree_pct"],
                                "quarantined": (integrity["corrections"]["quarantined_by_verification"]
                                                + integrity["corrections"]["quarantined_by_audit"])}
        p = out / "integrity.json"
        p.write_text(json.dumps(integrity, indent=2))
        written.append(p)
    p = out / "summary.json"
    p.write_text(json.dumps(summary, indent=2))
    written.append(p)
    if by_day:
        p = out / "integrity_by_day.csv"
        pd.DataFrame([{**r, "reasons": "; ".join(r.get("reasons") or [])} for r in by_day]).to_csv(p, index=False)
        written.append(p)

    charts = _charts(df, out)
    written += charts
    try:
        written += htmlreport.build(out, df, tables, charts, integrity, screenshot=screenshot,
                                    by_day=by_day, public=public)
    except Exception:    # the CSVs and charts above are the report; the page is a convenience on top
        log.exception("could not write report.html (the CSV files and charts are fine)")
    return written


def _charts(df: pd.DataFrame, out: Path) -> list[Path]:
    paths = []
    per_day = A.sell_through(A.matched_theaters(A.latest_per_day(df)), by=["capture_date"])

    fig, ax = plt.subplots(figsize=(9, 4.5))
    for film, g in per_day.groupby("film"):
        ax.plot(g["capture_date"], g["sell_through_pct"], marker="o",
                color=COLORS.get(film), label=LABELS.get(film, film))
    ax.set_title("Opening-weekend sell-through by capture date (matched theaters)")
    ax.set_ylabel("% of seats sold")
    ax.grid(alpha=0.3)
    if ax.get_legend_handles_labels()[0]:
        ax.legend(frameon=False)
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, len(per_day["capture_date"].unique()) // 8)))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))     # one tick per day, not every 12 hours
    fig.autofmt_xdate()
    fig.tight_layout()
    p = out / "sell_through_by_day.png"
    fig.savefig(p, dpi=150)
    plt.close(fig)
    paths.append(p)

    fmt = A.sell_through(A.latest(df), by=["fmt_group"])
    if not fmt.empty:
        piv = fmt.pivot(index="fmt_group", columns="film", values="sell_through_pct").fillna(0)
        fig, ax = plt.subplots(figsize=(7, 4))
        width = 0.38
        xs = range(len(piv.index))
        for i, film in enumerate(piv.columns):
            ax.bar([x + (i - 0.5) * width for x in xs], piv[film], width,
                   color=COLORS.get(film), label=LABELS.get(film, film))
        ax.set_xticks(list(xs), piv.index)
        ax.set_ylabel("% of seats sold")
        ax.set_title("Sell-through by format (latest snapshot)")
        ax.legend(frameon=False)
        ax.grid(axis="y", alpha=0.3)
        fig.tight_layout()
        p = out / "sell_through_by_format.png"
        fig.savefig(p, dpi=150)
        plt.close(fig)
        paths.append(p)
    return paths
