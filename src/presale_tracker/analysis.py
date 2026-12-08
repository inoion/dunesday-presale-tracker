"""Turning snapshots into comparable numbers.

Raw "seats sold" mostly measures how many screens each film got. So the
headline metrics here are:

* sell-through   = seats sold / seats on sale
* sold per show  = seats sold / number of showings
* matched-theater comparison: only theaters that sell BOTH films, so a
  chain or city that only booked one of them can't skew the gap.

Sold-out showings are counted, not dropped. With a capacity known from an
earlier snapshot they enter the sums at 100%. Without one they can't enter
sell-through % (there's no denominator), so every table also reports
`sold_out_showings` and `unknown_capacity_showings`.
"""
from __future__ import annotations

import sqlite3

import pandas as pd

from .db import JOINED_QUERY
from .models import is_private_rental

DOOMSDAY = "avengers-doomsday"
DUNE = "dune-part-three"


def load_frame(conn: sqlite3.Connection) -> pd.DataFrame:
    df = pd.read_sql_query(JOINED_QUERY, conn)
    if not df.empty:                      # private theatre rentals are rooms booked out, not seats on sale
        df = df[~df["fmt"].map(is_private_rental)].reset_index(drop=True)
    if df.empty:
        return df
    df["captured_at"] = pd.to_datetime(df["captured_at"], utc=True)
    df["capture_date"] = df["captured_at"].dt.date
    df["show_date"] = df["starts_at"].str[:10]
    df["fmt_group"] = df["fmt"].map(lambda f: "standard" if f == "standard" else
                                    ("imax" if f.startswith("imax") else "premium"))
    df["sold_out"] = df["sold_out"].fillna(0).astype(bool)
    return df


def latest_per_day(df: pd.DataFrame) -> pd.DataFrame:
    """Keep the last snapshot of each showing on each capture date."""
    if df.empty:
        return df
    idx = df.sort_values("captured_at").groupby(["chain", "showing_id", "capture_date"]).tail(1).index
    return df.loc[idx]


def latest(df: pd.DataFrame) -> pd.DataFrame:
    """Most recent snapshot of every showing."""
    if df.empty:
        return df
    return df.sort_values("captured_at").groupby(["chain", "showing_id"]).tail(1)


def matched_theaters(df: pd.DataFrame) -> pd.DataFrame:
    """Rows from theaters that list showings of both films."""
    films = df.groupby(["chain", "theater_id"])["film"].nunique()
    both = films[films == 2].index
    return df.set_index(["chain", "theater_id"]).loc[lambda x: x.index.isin(both)].reset_index()


def sell_through(df: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    """Per film (and group): sums over showings with a known capacity, plus
    sold-out counts over all showings. `showings` = showings with known capacity."""
    keys = by + ["film"]
    known = df[df["seats_total"].notna()]
    g = known.groupby(keys).agg(
        showings=("showing_id", "nunique"),
        seats_total=("seats_total", "sum"),
        seats_sold=("seats_sold", "sum"),
        avg_price=("price_min", "mean"),
    )
    so = df.assign(_unknown=df["seats_total"].isna()).groupby(keys).agg(
        sold_out_showings=("sold_out", "sum"),
        unknown_capacity_showings=("_unknown", "sum"),
    )
    g = g.join(so, how="outer")
    for c in ("showings", "seats_total", "seats_sold", "sold_out_showings", "unknown_capacity_showings"):
        g[c] = g[c].fillna(0).astype(int)
    g["sell_through_pct"] = (g["seats_sold"] / g["seats_total"].where(g["seats_total"] > 0) * 100).round(2)
    g["sold_per_show"] = (g["seats_sold"] / g["showings"].where(g["showings"] > 0)).round(1)
    return g.reset_index()


def head_to_head(df: pd.DataFrame, by: list[str] | None = None) -> pd.DataFrame:
    """One row per group with both films side by side and the gap between them."""
    by = by or []
    st = sell_through(df, by)
    cols = ["showings", "seats_total", "seats_sold", "sell_through_pct", "sold_per_show",
            "sold_out_showings", "unknown_capacity_showings"]
    if by:
        wide = st.pivot_table(index=by, columns="film", values=cols)
        # pivot_table drops all-NaN columns (e.g. sell-through % when every
        # showing is sold out with unknown capacity). Put them back, without
        # dropna=False, which would add every country x city combination.
        wide = wide.reindex(columns=pd.MultiIndex.from_product([cols, sorted(st["film"].unique())]))
    else:
        wide = st.set_index("film")[cols].stack().to_frame().T
        wide.columns = wide.columns.swaplevel(0, 1)
    wide.columns = [f"{m}__{f}" for m, f in wide.columns]
    wide = wide.reset_index(drop=not by)

    def col(metric, film):
        return wide.get(f"{metric}__{film}")

    if col("seats_sold", DOOMSDAY) is not None and col("seats_sold", DUNE) is not None:
        wide["seats_sold_ratio"] = (col("seats_sold", DOOMSDAY) / col("seats_sold", DUNE)).round(2)
        wide["sell_through_gap_pts"] = (
            col("sell_through_pct", DOOMSDAY) - col("sell_through_pct", DUNE)
        ).round(2)
        wide["sold_per_show_ratio"] = (
            col("sold_per_show", DOOMSDAY) / col("sold_per_show", DUNE)
        ).round(2)
    return wide


def daily_gap(df: pd.DataFrame, matched_only: bool = True) -> pd.DataFrame:
    """Time series: the gap between the films on each capture date."""
    base = latest_per_day(df)
    if matched_only:
        base = matched_theaters(base)
    out = head_to_head(base, by=["capture_date"])
    return out.sort_values("capture_date")


def summary(df: pd.DataFrame) -> dict:
    cur = latest(df)
    m = matched_theaters(cur)
    return {
        "theaters": int(cur[["chain", "theater_id"]].drop_duplicates().shape[0]),
        "matched_theaters": int(m[["chain", "theater_id"]].drop_duplicates().shape[0]),
        "showings": int(cur["showing_id"].nunique()),
        "sold_out_showings": int(cur["sold_out"].sum()),
        "unknown_capacity_showings": int(cur["seats_total"].isna().sum()),
        "snapshots": int(len(df)),
        "first_capture": str(df["capture_date"].min()),
        "last_capture": str(df["capture_date"].max()),
    }
