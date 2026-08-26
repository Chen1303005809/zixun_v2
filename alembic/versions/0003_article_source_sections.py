"""preserve observed source sections on articles

Revision ID: 0003_article_source_sections
Revises: 0002_forecast_jobs
Create Date: 2026-08-26
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_article_source_sections"
down_revision = "0002_forecast_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("articles")}
    if "source_sections" not in columns:
        op.add_column(
            "articles",
            sa.Column(
                "source_sections",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
        )


def downgrade() -> None:
    # SQLite cannot drop a column without rebuilding the table. This local
    # application keeps migrations forward-only for schema additions.
    return None
