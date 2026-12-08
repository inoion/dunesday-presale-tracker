"""Logging setup. Proxy-API URLs carry the API key, so it is masked everywhere."""
from __future__ import annotations

import logging
import re

_SECRET_RE = re.compile(r"(api_key=)[^&\s'\"]+")


class RedactSecrets(logging.Filter):
    """Mask `api_key=...` in log lines. Proxy-API URLs carry the key as a query
    parameter, and both httpx request logs and error messages include URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = _SECRET_RE.sub(r"\1***", msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    # httpx logs every request URL at INFO; only show those with -v.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.DEBUG if verbose else logging.WARNING)
    redact = RedactSecrets()
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, RedactSecrets) for f in h.filters):
            h.addFilter(redact)
