"""add forecast job kind

Revision ID: 0002_forecast_jobs
Revises: 0001_initial
Create Date: 2026-08-25
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_forecast_jobs"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("jobs")}
    if "kind" not in columns:
        op.add_column(
            "jobs",
            sa.Column("kind", sa.String(length=20), nullable=False, server_default="crawl"),
        )
    bind.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_jobs_kind_status_created ON jobs (kind, status, created_at)"
    )


def downgrade() -> None:
    # SQLite cannot drop a column without rebuilding the table. The migration is
    # intentionally forward-only for this local single-user application.
    bind = op.get_bind()
    bind.exec_driver_sql("DROP INDEX IF EXISTS ix_jobs_kind_status_created")
