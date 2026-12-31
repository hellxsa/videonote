"""add llm_gateway_config (UI-editable LLM gateway settings)

Revision ID: a3f8c1d9e204
Revises: 7c9e2a4b1d63
Create Date: 2026-12-31
"""
import sqlalchemy as sa
from alembic import op

revision = "a3f8c1d9e204"
down_revision = "7c9e2a4b1d63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_gateway_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("base_url", sa.String(512), nullable=False, server_default=""),
        sa.Column("api_key", sa.String(256), nullable=False, server_default=""),
        sa.Column("model", sa.String(256), nullable=False, server_default=""),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table("llm_gateway_config")
