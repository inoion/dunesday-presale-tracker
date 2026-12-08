"""A deliberately polite, read-only HTTP client.

Two rules are enforced in code, not just in the README:

1. GET only. Seat maps are read, never written. Any other method raises,
   so a chain adapter can't accidentally select, hold or reserve a seat.
2. One request per target site every `min_interval` seconds (default 3s),
   plus jitter, with exponential backoff on 429/5xx. This holds across
   threads: several workers can wait on slow proxy responses at once, but
   request *starts* to any one site are still spaced `min_interval` apart.

If the proxy rejects the key (401 from ScrapeOps, 407 from an HTTP proxy),
every worker pauses together and tries again: 1, 2, 4, 8, then every 10
minutes. A passing problem on the proxy's side doesn't cost seat maps. If it
lasts `auth_give_up` seconds (default 2 hours), requests raise ProxyAuthError
so the run stops instead of failing every remaining seat map.

Two ways to route traffic (see .env.example):

* SCRAPEOPS_API_KEY set: each request goes through the ScrapeOps proxy API
  (https://proxy.scrapeops.io/v1/), with the country chosen per request.
* otherwise SCRAPER_PROXY_URL, any HTTP(S) proxy; or direct if neither is set.
"""
from __future__ import annotations

import logging
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

import httpx

log = logging.getLogger("presale_tracker")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SCRAPEOPS_ENDPOINT = "https://proxy.scrapeops.io/v1/"

# Words in a URL path that indicate a checkout / seat-hold flow. Requests to
# these are refused even as GETs, because some chains create a hold on load.
# Matched as whole words of the path (split on / - _ . etc.), so "seat-hold"
# and "/checkout/" are refused but a cinema called "Block 37" or a town
# called "Cartersville" is not.
BLOCKED_PATH_HINTS = ("hold", "reserve", "reservation", "lock", "checkout", "cart", "basket", "order")
_WORD_ENDINGS = ("", "s", "ed", "ing")

RETRY_STATUSES = (429, 500, 502, 503, 504)
AUTH_PAUSE_MAX = 600.0          # longest single pause after a rejected key, seconds


def _path_words(path: str) -> set[str]:
    return set(re.split(r"[^a-z0-9]+", path.lower())) - {""}


class WriteAttempted(RuntimeError):
    pass


class ProxyAuthError(RuntimeError):
    """The proxy kept rejecting the API key or credentials."""


class PoliteClient:
    def __init__(
        self,
        proxy_url: str | None = None,
        min_interval: float = 3.0,
        max_retries: int = 4,
        timeout: float = 90.0,
        blocked_path_hints: tuple[str, ...] = BLOCKED_PATH_HINTS,
        scrapeops_api_key: str | None = None,
        scrapeops_params: dict | None = None,
        auth_pause: float = 60.0,
        auth_give_up: float = 7200.0,
    ) -> None:
        if proxy_url is None:
            proxy_url = os.getenv("SCRAPER_PROXY_URL")
        proxy_url = proxy_url or None  # empty string means "no proxy"
        if scrapeops_api_key is None:
            scrapeops_api_key = os.getenv("SCRAPEOPS_API_KEY") or None
        self.scrapeops_api_key = scrapeops_api_key
        self.scrapeops_params = scrapeops_params or _env_params(os.getenv("SCRAPEOPS_PARAMS", ""))
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.blocked_path_hints = blocked_path_hints
        self.requests_made = 0
        self.http_seconds = 0.0     # time spent waiting on responses, summed over threads
        self._last_hit: dict[str, float] = {}
        self._lock = threading.Lock()
        # proxy-rejected-the-key state, shared by all threads
        self.auth_pause = auth_pause
        self.auth_give_up = auth_give_up
        self.auth_pauses = 0
        self._auth_down_since: float | None = None
        self._auth_resume_at = 0.0
        self._auth_streak = 0
        self._auth_dead = False
        self._client = httpx.Client(
            proxy=None if scrapeops_api_key else proxy_url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_UA, "Accept-Language": "en-US,en;q=0.9"},
        )

    def request(self, method: str, url: str, country: str | None = None, **kwargs) -> httpx.Response:
        if method.upper() != "GET":
            raise WriteAttempted(f"refusing {method} {url}: this tracker is read-only")
        words = _path_words(urlparse(url).path)
        if any(h + end in words for h in self.blocked_path_hints for end in _WORD_ENDINGS):
            raise WriteAttempted(f"refusing {url}: looks like a checkout/hold endpoint")
        return self._get(url, country=country, **kwargs)

    def get(self, url: str, country: str | None = None, **kwargs) -> httpx.Response:
        return self.request("GET", url, country=country, **kwargs)

    def get_json(self, url: str, **kwargs):
        resp = self.get(url, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def _throttle(self, host: str) -> None:
        """Reserve the next free start time for this host, then sleep until it.
        The reservation is made under a lock, so concurrent callers queue up
        `min_interval` (+ jitter) apart instead of all firing at once."""
        with self._lock:
            now = time.monotonic()
            earliest = self._last_hit.get(host, float("-inf")) + self.min_interval
            slot = now if earliest <= now else earliest + random.uniform(0, self.min_interval * 0.5)
            self._last_hit[host] = slot
            self.requests_made += 1
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def _build(self, url: str, country: str | None) -> tuple[str, dict]:
        if not self.scrapeops_api_key:
            return url, {}
        params = {"api_key": self.scrapeops_api_key, "url": url, **self.scrapeops_params}
        if country:
            params["country"] = country.lower()
        return SCRAPEOPS_ENDPOINT, params

    def _get(self, url: str, country: str | None = None, **kwargs) -> httpx.Response:
        host = urlparse(url).netloc
        target, params = self._build(url, country)
        attempt = 0
        while True:
            self._wait_for_proxy()
            self._throttle(host)
            t0 = time.monotonic()
            try:
                resp = self._client.get(target, params=params or None, **kwargs)
            except httpx.TransportError:
                self._add_time(t0)
                if attempt == self.max_retries:
                    raise
            else:
                self._add_time(t0)
                if self._proxy_rejected(resp):
                    self._proxy_auth_failed(resp.status_code)
                    continue                    # pauses don't use up retries
                self._proxy_auth_ok()
                if resp.status_code not in RETRY_STATUSES or attempt == self.max_retries:
                    return resp
            time.sleep(min(60, 2 ** attempt * 2) + random.uniform(0, 1))
            attempt += 1

    # --- proxy rejected the key -------------------------------------------

    def _proxy_rejected(self, resp) -> bool:
        if resp.status_code == 407:
            return True
        return resp.status_code == 401 and bool(self.scrapeops_api_key)

    def _wait_for_proxy(self) -> None:
        if self._auth_dead:
            raise ProxyAuthError(self._auth_message())
        delay = self._auth_resume_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if self._auth_dead:
            raise ProxyAuthError(self._auth_message())

    def _proxy_auth_failed(self, status: int) -> None:
        with self._lock:
            now = time.monotonic()
            if self._auth_down_since is None:
                self._auth_down_since = now
            if now - self._auth_down_since >= self.auth_give_up:
                if not self._auth_dead:
                    self._auth_dead = True
                    log.error("%s", self._auth_message())
            elif now >= self._auth_resume_at:   # first thread to see it; others just wait
                pause = min(self.auth_pause * 2 ** self._auth_streak, max(AUTH_PAUSE_MAX, self.auth_pause))
                self._auth_streak += 1
                self.auth_pauses += 1
                self._auth_resume_at = now + pause
                log.warning("proxy rejected the API key (HTTP %d): pausing all requests for %s, "
                            "then trying again", status, _secs(pause))
            dead = self._auth_dead
        if dead:
            raise ProxyAuthError(self._auth_message())

    def _proxy_auth_ok(self) -> None:
        if self._auth_down_since is None:
            return
        with self._lock:
            if self._auth_down_since is not None:
                log.info("proxy accepts the API key again after %s",
                         _secs(time.monotonic() - self._auth_down_since))
            self._auth_down_since = None
            self._auth_streak = 0
            self._auth_resume_at = 0.0

    def _auth_message(self) -> str:
        return (f"proxy kept rejecting the API key for {_secs(self.auth_give_up)}: stopping. "
                "Check the key and credits, then run again; finished seat maps are kept.")

    def _add_time(self, t0: float) -> None:
        with self._lock:
            self.http_seconds += time.monotonic() - t0

    @property
    def seconds_per_request(self) -> float | None:
        return self.http_seconds / self.requests_made if self.requests_made else None

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _secs(s: float) -> str:
    return f"{s / 60:.0f} min" if s >= 60 else f"{s:.0f}s"


def _env_params(s: str) -> dict:
    """Parse "residential=true&render_js=false" style extra proxy-API params."""
    out = {}
    for part in filter(None, s.split("&")):
        k, _, v = part.partition("=")
        out[k.strip()] = v.strip()
    return out
