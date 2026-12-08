"""Settings: defaults, .env loading and the theater list."""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .models import Theater

OPENING_WEEKEND = [date(2026, 12, 17) + timedelta(days=i) for i in range(4)]  # Thu 17 - Sun 20 Dec

DEFAULT_DB = "data/presales.sqlite"     # override with PRESALE_DB in .env
DEFAULT_THEATERS = "config/theaters.amc.csv"
DEFAULT_REPORTS = "reports"
DEFAULT_INTERVAL = 3.0   # min seconds between requests to one site; don't lower it
REDISCOVER_DAYS = 3      # chains add showtimes as demand builds
DEFAULT_WORKERS = 24     # requests in flight at once; the per-site spacing above still applies.
                         # 24 covers responses up to ~90 s at a 3.75 s average gap; more only queue.
DEFAULT_VERIFY_HOURS = 2.0   # live verification round at least this often during a run
DEFAULT_MIN_ROUNDS = 6       # verification rounds every run completes, however short


def default_db() -> str:
    return os.getenv("PRESALE_DB") or DEFAULT_DB


@dataclass
class Settings:
    """Everything one run needs. Every field has a working default."""
    db: str = field(default_factory=default_db)
    theaters: str = DEFAULT_THEATERS
    reports: str = DEFAULT_REPORTS
    interval: float = DEFAULT_INTERVAL
    workers: int = DEFAULT_WORKERS
    chain: str | None = None
    limit: int | None = None              # cap on seat maps per run (for trying it out)
    max_theaters: int | None = None       # use only the first N theaters in the list
    rediscover_days: int = REDISCOVER_DAYS
    verify: bool = True                   # reread public pages during the run and compare (integrity.py)
    verify_hours: float = DEFAULT_VERIFY_HOURS
    min_rounds: int = DEFAULT_MIN_ROUNDS
    evidence: str | None = None           # private folder for the live pages; default: next to the database


def evidence_dir(db_path: str | Path, evidence: str | None = None) -> Path:
    """Where live verification pages are kept: outside the repository, next to the database."""
    return Path(evidence) if evidence else Path(db_path).resolve().parent / "evidence"


def trial_settings(base: Settings | None = None) -> Settings:
    """One cinema, three seat maps, separate database and report folder."""
    base = base or Settings()
    return Settings(db="data/trial.sqlite", theaters=base.theaters, reports="reports/trial",
                    interval=base.interval, workers=base.workers, chain=base.chain, limit=3, max_theaters=1,
                    rediscover_days=base.rediscover_days, verify=base.verify,
                    verify_hours=base.verify_hours, min_rounds=base.min_rounds, evidence=base.evidence)


def read_theaters(path: str | Path, chain: str | None = None, max_theaters: int | None = None) -> list[Theater]:
    with open(path, newline="") as f:
        rows = [Theater(r["chain"], r["theater_id"], r["name"], r["city"], r["country"])
                for r in csv.DictReader(f) if not r["chain"].startswith("#")]
    if chain:
        rows = [t for t in rows if t.chain == chain]
    return rows[:max_theaters] if max_theaters else rows


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines, existing env vars win."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def proxy_configured() -> bool:
    return bool(os.getenv("SCRAPEOPS_API_KEY") or os.getenv("SCRAPER_PROXY_URL"))
