"""Persistent short links.

    links = ShortLinks("links.sqlite", "https://example.org/l/")
    short = links.shorten(url)                   # "https://example.org/l/2s"
    url = links.resolve(short.rsplit("/", 1)[1])

The caller serves the redirect from base_url + link_id to resolve(link_id).
Instances may be shared between threads and processes. The calls block
while another process writes to the database.
"""

import re
import sqlite3
from contextlib import closing

DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
LINK_ID = re.compile(r"[0-9a-z]{1,12}")


def base36(number: int) -> str:
    text = ""
    while number:
        number, digit = divmod(number, 36)
        text = DIGITS[digit] + text
    return text or "0"


class ShortLinks:
    def __init__(self, database_path: str, base_url: str) -> None:
        self.database_path = database_path
        self.base_url = base_url
        with closing(self._connect()) as database, database:
            database.execute("CREATE TABLE IF NOT EXISTS link (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path, timeout=5)

    def shorten(self, url: str) -> str:
        """Returns the short link of url, or url itself where that is not longer."""
        with closing(self._connect()) as database, database:
            database.execute("INSERT OR IGNORE INTO link (url) VALUES (?)", (url,))
            (link_id,) = database.execute("SELECT id FROM link WHERE url = ?", (url,)).fetchone()
        short = self.base_url + base36(link_id)
        return short if len(short) < len(url) else url

    def resolve(self, link_id: str) -> str | None:
        """Returns the URL shorten() gave link_id for, None if there is none."""
        if not LINK_ID.fullmatch(link_id):
            return None
        with closing(self._connect()) as database:
            row = database.execute("SELECT url FROM link WHERE id = ?", (int(link_id, 36),)).fetchone()
        return row[0] if row else None
