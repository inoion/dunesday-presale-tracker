"""Command line entry point.

Most people only need one command, once a day:

  presale-tracker run                # discover (when due) + snapshot + report
  presale-tracker run --trial        # same, on one cinema and 3 seat maps

The single steps are still there:

  presale-tracker discover  [--theaters config/theaters.amc.csv]
  presale-tracker plan
  presale-tracker snapshot  [--chain amc] [--limit N] [--resume]
  presale-tracker verify                       # one live check of recent snapshots, now
  presale-tracker report    [--out reports/latest] [--public] [--day YYYY-MM-DD]   # --public: safe to publish

`run` and `snapshot` also reread public pages while they go and compare them with
what was stored (at least 6 rounds per run); turn that off with --no-verify.
"""
from __future__ import annotations

import argparse
import sys

from . import db, integrity, pipeline
from .config import DEFAULT_DB, DEFAULT_INTERVAL, DEFAULT_MIN_ROUNDS, DEFAULT_REPORTS, DEFAULT_THEATERS, \
    DEFAULT_VERIFY_HOURS, DEFAULT_WORKERS, Settings, default_db, load_dotenv, read_theaters, trial_settings
from .fetch import ProxyAuthError
from .runguard import RunLocked, keep_awake, single_run
from .logs import RedactSecrets, setup_logging  # noqa: F401  (re-exported)
from .pipeline import fill_sold_out_capacity  # noqa: F401  (re-exported)

log = pipeline.log


def _settings(args, **kw) -> Settings:
    return Settings(db=args.db or default_db(), interval=args.interval, workers=args.workers,
                    verify=not args.no_verify, verify_hours=args.verify_hours,
                    min_rounds=args.min_rounds, evidence=args.evidence, **kw)


def cmd_run(args) -> int:
    cfg = _settings(args, theaters=args.theaters, reports=args.reports, chain=args.chain, limit=args.limit)
    if args.trial:
        cfg = trial_settings(cfg)
        if args.db:
            cfg.db = args.db
        if args.limit:
            cfg.limit = args.limit
    res = pipeline.run(cfg, fresh=args.fresh, rediscover=args.rediscover)
    print()
    print(f"seat maps: {res.stats}")
    if res.report_dir:
        print(f"report:    {res.report_dir}")
    if res.integrity:
        print(integrity.render_text(res.integrity))
    for film in ("avengers-doomsday", "dune-part-three"):
        pct = res.headline.get(f"sell_through_pct__{film}")
        so = res.headline.get(f"sold_out_showings__{film}")
        if pct is not None or so is not None:
            pct_s = "n/a" if pct is None else f"{pct:.1f}%"
            print(f"  {film:20s} sell-through {pct_s:>7s}   sold-out showings {int(so or 0)}")
    return 0 if res.ok else 1


def cmd_discover(args) -> int:
    conn = db.connect(args.db or default_db())
    pipeline.discover(conn, read_theaters(args.theaters, args.chain), args.interval, args.workers)
    return 0


def cmd_snapshot(args) -> int:
    conn = db.connect(args.db or default_db())
    st = pipeline.snapshot(conn, args.interval, args.chain, args.limit, skip_done_today=args.resume,
                           workers=args.workers, verify=pipeline.verify_config(_settings(args)))
    return 0 if (st.ok or not st.attempted) and not st.stopped else 1


def cmd_verify(args) -> int:
    """One live verification round now: reread a few recent snapshots' public pages and compare."""
    conn = db.connect(args.db or default_db())
    rows = pipeline.verify_now(conn, args.interval, pipeline.verify_config(_settings(args)), args.chain)
    if not rows:
        print("nothing to verify: no snapshots from the last 36 hours")
        return 1
    for r in rows:
        print(f"{r['verdict']:5s} {r['kind']:8s} {r['showing_id']:>10s}  stored {r['stored']:>9s}  "
              f"live {r['live']:>9s}  {r['reason'] or ''}" + (f"  [{r['action']}]" if r["action"] != "none" else ""))
    bad = sum(r["verdict"] == "fail" for r in rows)
    print(f"{len(rows)} check(s): {sum(r['verdict'] == 'ok' for r in rows)} agree, {bad} fail")
    return 1 if bad else 0


def cmd_plan(args) -> int:
    text = pipeline.plan(db.connect(args.db or default_db()), args.chain, args.interval, args.workers)
    if text is None:
        print("no showings yet: run `discover` first")
        return 1
    print(text)
    return 0


def cmd_report(args) -> int:
    dbp = args.db or default_db()
    files, _ = pipeline.build_report(db.connect(dbp), args.out, public=args.public, day=args.day)
    if not files:
        log.error("no snapshots in %s yet", dbp)
        return 1
    for p in files:
        print(p)
    return 0


def build_parser() -> argparse.ArgumentParser:
    # Shared options work before or after the command name:
    #   presale-tracker --db x.sqlite snapshot   ==   presale-tracker snapshot --db x.sqlite
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS,
                        help=f"SQLite file (default: PRESALE_DB from .env, else {DEFAULT_DB})")
    common.add_argument("--interval", type=float, default=argparse.SUPPRESS,
                        help=f"min seconds between requests per site (default {DEFAULT_INTERVAL:g})")
    common.add_argument("--workers", type=int, default=argparse.SUPPRESS,
                        help=f"requests in flight at once (default {DEFAULT_WORKERS}); "
                             "per-site spacing still applies")
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)

    # Live verification options, for the commands that read the site.
    ver = argparse.ArgumentParser(add_help=False)
    ver.add_argument("--no-verify", action="store_true", default=argparse.SUPPRESS,
                     help="don't reread public pages during the run to check the stored data")
    ver.add_argument("--verify-hours", type=float, default=argparse.SUPPRESS,
                     help=f"a verification round at least this often (default {DEFAULT_VERIFY_HOURS:g})")
    ver.add_argument("--min-rounds", type=int, default=argparse.SUPPRESS,
                     help=f"verification rounds per run, however short (default {DEFAULT_MIN_ROUNDS})")
    ver.add_argument("--evidence", default=argparse.SUPPRESS,
                     help="private folder for the live pages (default: 'evidence' next to the database)")

    ap = argparse.ArgumentParser(prog="presale-tracker", parents=[common],
                                 description="Daily public seat-map snapshots: Doomsday vs Dune.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", parents=[common, ver],
                       help="discover (when due) + snapshot + verify + report, in one go")
    r.add_argument("--trial", action="store_true",
                   help="try it on the first cinema only, 3 seat maps, in data/trial.sqlite")
    r.add_argument("--theaters", default=DEFAULT_THEATERS)
    r.add_argument("--reports", default=DEFAULT_REPORTS, help="report folder; a dated subfolder is added")
    r.add_argument("--chain")
    r.add_argument("--limit", type=int, help="at most N seat maps this run")
    r.add_argument("--fresh", action="store_true", help="retake showings already captured today")
    r.add_argument("--rediscover", action="store_true", help="look for new showtimes even if not due")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("discover", parents=[common], help="find opening-weekend showings at each theater")
    d.add_argument("--theaters", default=DEFAULT_THEATERS)
    d.add_argument("--chain")
    d.set_defaults(func=cmd_discover)

    s = sub.add_parser("snapshot", parents=[common, ver], help="read the seat map of every known showing once")
    s.add_argument("--chain")
    s.add_argument("--limit", type=int)
    s.add_argument("--resume", action="store_true", help="skip showings already captured today")
    s.set_defaults(func=cmd_snapshot)

    v = sub.add_parser("verify", parents=[common, ver], help="check recent snapshots against the live pages, now")
    v.add_argument("--chain")
    v.set_defaults(func=cmd_verify)

    p = sub.add_parser("plan", parents=[common], help="estimate requests and run time for one snapshot")
    p.add_argument("--chain")
    p.set_defaults(func=cmd_plan)

    rep = sub.add_parser("report", parents=[common], help="write aggregate CSVs and charts")
    rep.add_argument("--out", default="reports/latest")
    rep.add_argument("--public", action="store_true",
                     help="the version that is safe to publish: no theater names or showing ids, plus a "
                          "'How to read this' section")
    rep.add_argument("--day", help="build the report as of this UTC day (YYYY-MM-DD) instead of the latest")
    rep.set_defaults(func=cmd_report)
    return ap


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    args.db = getattr(args, "db", None)
    args.interval = getattr(args, "interval", DEFAULT_INTERVAL)
    args.workers = max(1, getattr(args, "workers", DEFAULT_WORKERS))
    args.no_verify = getattr(args, "no_verify", False)
    args.verify_hours = getattr(args, "verify_hours", DEFAULT_VERIFY_HOURS)
    args.min_rounds = getattr(args, "min_rounds", DEFAULT_MIN_ROUNDS)
    args.evidence = getattr(args, "evidence", None)
    setup_logging(getattr(args, "verbose", False))
    if args.cmd not in NETWORK_COMMANDS:
        return args.func(args)
    try:
        with single_run(), keep_awake():
            return args.func(args)
    except RunLocked as e:
        log.error("%s", e)
        return 2
    except ProxyAuthError:                  # already logged where it happened (discover)
        return 1


NETWORK_COMMANDS = {"run", "discover", "snapshot", "verify"}


if __name__ == "__main__":
    sys.exit(main())
