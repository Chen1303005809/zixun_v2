"""initial zixun_v2 schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-08-25
"""

from alembic import op

from zixun_v2.models import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    bind.exec_driver_sql(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
          title, summary, body_text,
          content='articles', content_rowid='id', tokenize='trigram'
        )
        """
    )
    bind.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
          INSERT INTO articles_fts(rowid, title, summary, body_text)
          VALUES (new.id, new.title, coalesce(new.summary, ''), new.body_text);
        END
        """
    )
    bind.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
          INSERT INTO articles_fts(articles_fts, rowid, title, summary, body_text)
          VALUES ('delete', old.id, old.title, coalesce(old.summary, ''), old.body_text);
        END
        """
    )
    bind.exec_driver_sql(
        """
        CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE OF title, summary, body_text ON articles BEGIN
          INSERT INTO articles_fts(articles_fts, rowid, title, summary, body_text)
          VALUES ('delete', old.id, old.title, coalesce(old.summary, ''), old.body_text);
          INSERT INTO articles_fts(rowid, title, summary, body_text)
          VALUES (new.id, new.title, coalesce(new.summary, ''), new.body_text);
        END
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS articles_au")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS articles_ad")
    bind.exec_driver_sql("DROP TRIGGER IF EXISTS articles_ai")
    bind.exec_driver_sql("DROP TABLE IF EXISTS articles_fts")
    Base.metadata.drop_all(bind=bind)
