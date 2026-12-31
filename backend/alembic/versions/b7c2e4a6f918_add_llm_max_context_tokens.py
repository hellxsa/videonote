"""add llm_gateway_config.max_context_tokens (128k context, 2026-12-31)

Revision ID: b7c2e4a6f918
Revises: a3f8c1d9e204
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "b7c2e4a6f918"
down_revision = "a3f8c1d9e204"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "llm_gateway_config",
        sa.Column(
            "max_context_tokens",
            sa.Integer(),
            nullable=False,
            server_default="131072",
        ),
    )


def downgrade() -> None:
    op.drop_column("llm_gateway_config", "max_context_tokens")
