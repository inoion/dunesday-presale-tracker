import pytest


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """Tests never read the real .env, never touch the real database, and use
    their own run lock (so they pass even while a real run is going)."""
    monkeypatch.setattr("presale_tracker.cli.load_dotenv", lambda *a, **k: None)
    for k in ("PRESALE_DB", "SCRAPEOPS_API_KEY", "SCRAPEOPS_PARAMS", "SCRAPER_PROXY_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PRESALE_LOCK_FILE", str(tmp_path / "run.lock"))
    monkeypatch.setenv("PRESALE_NO_SCREENSHOT", "1")     # no browser launched by every report built in a test
