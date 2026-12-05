"""Add household_research_consents and receipt_research_contributions tables with RLS."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0024_research_consent"
down_revision = "0023_preferences_onboarding_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "household_research_consents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "household_id",
            sa.Uuid(),
            sa.ForeignKey("households.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "purpose", sa.String(64), nullable=False, server_default="ocr_receipt_improvement"
        ),
        sa.Column("consent_version", sa.String(32), nullable=False, server_default="2026-12-v1"),
        sa.Column("consented", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_research_consent_household_purpose",
        "household_research_consents",
        ["household_id", "purpose", "created_at"],
    )

    op.create_table(
        "receipt_research_contributions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "household_id",
            sa.Uuid(),
            sa.ForeignKey("households.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "purchase_id",
            sa.Uuid(),
            sa.ForeignKey("purchases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("dataset_example_id", sa.String(64), nullable=False),
        sa.Column("dedup_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending_redaction"),
        sa.Column("redacted_payload_json", sa.JSON(), nullable=True),
        sa.Column("rejection_reason", sa.String(256), nullable=True),
        sa.Column("hf_dataset_repo", sa.String(128), nullable=True),
        sa.Column("hf_commit_sha", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "household_id", "dedup_hash", name="uq_research_contrib_household_dedup"
        ),
    )
    op.create_index(
        "ix_research_contrib_household_status",
        "receipt_research_contributions",
        ["household_id", "status"],
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for table_name in ("household_research_consents", "receipt_research_contributions"):
            op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;")
            op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY;")
            op.execute(
                f"""
                CREATE POLICY tenant_isolation_{table_name} ON {table_name}
                USING (
                    household_id = NULLIF(
                        current_setting('app.current_household_id', true), ''
                    )::uuid
                )
                WITH CHECK (
                    household_id = NULLIF(
                        current_setting('app.current_household_id', true), ''
                    )::uuid
                );
                """
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for table_name in ("receipt_research_contributions", "household_research_consents"):
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{table_name} ON {table_name};")
            op.execute(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY;")

    op.drop_index(
        "ix_research_contrib_household_status", table_name="receipt_research_contributions"
    )
    op.drop_table("receipt_research_contributions")
    op.drop_index("ix_research_consent_household_purpose", table_name="household_research_consents")
    op.drop_table("household_research_consents")
