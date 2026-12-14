"""Persistent short links.

    links = ShortLinks("links.sqlite", "https://example.org/l/")
    short = links.shorten(url)                   # "https://example.org/l/2s"
    url = links.resolve(short.rsplit("/", 1)[1])

The database is the path of a sqlite file or a SQLAlchemy URL like
mariadb+pymysql://user:password@host/name, whose driver has to be installed.

The caller serves the redirect from base_url + link_id to resolve(link_id).
Instances may be shared between threads, the database between processes.
"""

import hashlib
import re

from sqlalchemy import BigInteger, Column, Integer, MetaData, String, Table, Text, create_engine, insert, select
from sqlalchemy.exc import IntegrityError

DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
LINK_ID = re.compile(r"[0-9a-z]{1,12}")

METADATA = MetaData()
# sha256 is the unique key, not every database can index a text of any length
LINK = Table("link", METADATA,
             Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True),
             Column("sha256", String(64), unique=True, nullable=False),
             Column("url", Text, nullable=False))


def base36(number: int) -> str:
    text = ""
    while number:
        number, digit = divmod(number, 36)
        text = DIGITS[digit] + text
    return text or "0"


class ShortLinks:
    def __init__(self, database: str, base_url: str) -> None:
        if "://" not in database:
            database = "sqlite:///" + database
        self.engine = create_engine(database, pool_pre_ping=True)
        self.base_url = base_url
        METADATA.create_all(self.engine)

    def shorten(self, url: str) -> str:
        """Returns the short link of url, or url itself where that is not longer."""
        sha256 = hashlib.sha256(url.encode()).hexdigest()
        find = select(LINK.c.id).where(LINK.c.sha256 == sha256)
        try:
            with self.engine.begin() as connection:
                link_id = connection.scalar(find)
                if link_id is None:
                    link_id = connection.execute(insert(LINK).values(sha256=sha256, url=url)).inserted_primary_key[0]
        except IntegrityError:
            # another process inserted it first
            with self.engine.connect() as connection:
                link_id = connection.scalar(find)
        short = self.base_url + base36(link_id)
        return short if len(short) < len(url) else url

    def resolve(self, link_id: str) -> str | None:
        """Returns the URL shorten() gave link_id for, None if there is none."""
        if not LINK_ID.fullmatch(link_id):
            return None
        with self.engine.connect() as connection:
            return connection.scalar(select(LINK.c.url).where(LINK.c.id == int(link_id, 36)))
