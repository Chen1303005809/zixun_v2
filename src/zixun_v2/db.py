from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from zixun_v2.models import Base
from zixun_v2.settings import Settings, get_settings


@lru_cache
def get_engine(database_url: str | None = None) -> Engine:
    settings = get_settings()
    url = database_url or settings.resolved_database_url()
    connect_args = {"check_same_thread": False, "timeout": 5} if url.startswith("sqlite") else {}
    engine = create_engine(url, future=True, connect_args=connect_args)

    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def configure_sqlite(connection, _record) -> None:  # type: ignore[no-untyped-def]
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.close()

    return engine


def get_session_factory(database_url: str | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(database_url), expire_on_commit=False)


@contextmanager
def session_scope(database_url: str | None = None) -> Generator[Session, None, None]:
    session = get_session_factory(database_url)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ensure_fts(engine: Engine) -> None:
    """Create content-synchronised Chinese trigram full-text search tables."""

    statements = (
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
          title, summary, body_text,
          content='articles', content_rowid='id', tokenize='trigram'
        )
        """,
        """
        CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
          INSERT INTO articles_fts(rowid, title, summary, body_text)
          VALUES (new.id, new.title, coalesce(new.summary, ''), new.body_text);
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
          INSERT INTO articles_fts(articles_fts, rowid, title, summary, body_text)
          VALUES ('delete', old.id, old.title, coalesce(old.summary, ''), old.body_text);
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE OF title, summary, body_text ON articles BEGIN
          INSERT INTO articles_fts(articles_fts, rowid, title, summary, body_text)
          VALUES ('delete', old.id, old.title, coalesce(old.summary, ''), old.body_text);
          INSERT INTO articles_fts(rowid, title, summary, body_text)
          VALUES (new.id, new.title, coalesce(new.summary, ''), new.body_text);
        END
        """,
    )
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def create_schema(settings: Settings | None = None) -> None:
    """Development/test bootstrap. Production users should run `db upgrade`."""

    settings = settings or get_settings()
    settings.ensure_directories()
    engine = get_engine(settings.resolved_database_url())
    Base.metadata.create_all(engine)
    ensure_fts(engine)
