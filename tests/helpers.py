"""Shared by the AMC tests."""
import re


class Resp:
    """Just enough of an httpx.Response for the adapter."""

    def __init__(self, text):
        self.text, self.status_code = text, 200

    def raise_for_status(self):
        pass


def for_showing(page: str, url: str) -> str:
    """The synthetic seat-page fixtures are for showtime 2001. Give the page served for
    each URL its own showtime id, as the real site does, so the "is this the right page?"
    check passes while one fixture still stands in for every showing."""
    m = re.search(r"/showtimes/(\d+)/seats", url)
    return page.replace("2001", m.group(1)) if m else page
