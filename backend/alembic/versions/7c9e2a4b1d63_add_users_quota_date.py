"""add users.quota_date for the daily quota period (WP-9)

users.quota_date records which server-local date users.quota_used belongs
to. The atomic quota deduction (jobs.py) lazily resets quota_used when
quota_date IS DISTINCT FROM today. Nullable: legacy rows carry NULL, which
the deduction treats as "no period yet" and resets on first use.

SQLite-safe via batch mode (the alembic env renders batch for SQLite);
on PostgreSQL this is a plain ALTER TABLE ADD COLUMN.

Revision ID: 7c9e2a4b1d63
Revises: f54137732390
Create Date: 2026-12-31 20:40:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '7c9e2a4b1d63'
down_revision: str | None = 'f54137732390'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('quota_date', sa.Date(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('quota_date')
