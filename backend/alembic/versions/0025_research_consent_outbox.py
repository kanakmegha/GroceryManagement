"""Add durable outbox lease, retry, ownership, and deletion state columns to research contributions.

Revision ID: 0025_research_consent_outbox
Revises: 0024_research_consent
Create Date: 2026-12-05
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0025_research_consent_outbox"
down_revision = "0024_research_consent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_research_consent_hh_user_purpose",
        "household_research_consents",
        ["household_id", "user_id", "purpose", "created_at"],
    )

    op.add_column(
        "receipt_research_contributions",
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column(
            "consent_purpose",
            sa.String(length=64),
            nullable=False,
            server_default="structured_ocr_research",
        ),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column(
            "dataset_version",
            sa.String(length=32),
            nullable=False,
            server_default="1.0.0",
        ),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("lease_token", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("last_error", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("deletion_state", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("removed_from_head_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_index(
        "ix_research_contrib_owner_user_id",
        "receipt_research_contributions",
        ["owner_user_id"],
    )
    op.create_index(
        "ix_research_contrib_outbox",
        "receipt_research_contributions",
        ["status", "next_retry_at", "locked_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_research_contrib_outbox", table_name="receipt_research_contributions")
    op.drop_index("ix_research_contrib_owner_user_id", table_name="receipt_research_contributions")
    for col in (
        "removed_from_head_at",
        "deletion_state",
        "last_error",
        "lease_token",
        "locked_at",
        "next_retry_at",
        "max_attempts",
        "attempt_count",
        "dataset_version",
        "consent_purpose",
        "owner_user_id",
    ):
        op.drop_column("receipt_research_contributions", col)
    op.drop_index(
        "ix_research_consent_hh_user_purpose",
        table_name="household_research_consents",
    )
