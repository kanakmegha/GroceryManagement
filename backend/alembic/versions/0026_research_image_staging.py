"""Add research_staged_images table with RLS and image metadata columns on contributions.

Revision ID: 0026_research_image_staging
Revises: 0025_research_consent_outbox
Create Date: 2026-12-05
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0026_research_image_staging"
down_revision = "0025_research_consent_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "receipt_research_contributions",
        sa.Column(
            "has_sanitized_image",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("image_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("hf_image_path", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("hf_metadata_path", sa.String(length=256), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("privacy_version", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "receipt_research_contributions",
        sa.Column("field_provenance_json", sa.JSON(), nullable=True),
    )

    op.create_table(
        "research_staged_images",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column(
            "household_id",
            sa.Uuid(),
            sa.ForeignKey("households.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "purchase_id",
            sa.Uuid(),
            sa.ForeignKey("purchases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "contribution_id",
            sa.Uuid(),
            sa.ForeignKey("receipt_research_contributions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "consent_purpose",
            sa.String(length=64),
            nullable=False,
            server_default="sanitized_receipt_images",
        ),
        sa.Column(
            "consent_version",
            sa.String(length=32),
            nullable=False,
            server_default="2026-12-v1",
        ),
        sa.Column("storage_key", sa.String(length=256), nullable=False),
        sa.Column("image_sha256", sa.String(length=64), nullable=False),
        sa.Column("original_ocr_snapshot_json", sa.JSON(), nullable=True),
        sa.Column("redaction_method", sa.String(length=64), nullable=True),
        sa.Column("redaction_version", sa.String(length=32), nullable=True),
        sa.Column("detected_categories_json", sa.JSON(), nullable=True),
        sa.Column(
            "redaction_status", sa.String(length=32), nullable=False, server_default="staged"
        ),
        sa.Column("privacy_validation_result", sa.String(length=32), nullable=True),
        sa.Column("rejection_reason", sa.String(length=256), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_research_staged_img_hh_purchase",
        "research_staged_images",
        ["household_id", "purchase_id"],
    )
    op.create_index(
        "ix_research_staged_img_expires",
        "research_staged_images",
        ["expires_at", "deleted_at"],
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE research_staged_images ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE research_staged_images FORCE ROW LEVEL SECURITY")
        op.execute(
            """
            CREATE POLICY research_staged_images_household_isolation
            ON research_staged_images
            USING (
                household_id = NULLIF(current_setting('app.current_household_id', true), '')::uuid
            )
            WITH CHECK (
                household_id = NULLIF(current_setting('app.current_household_id', true), '')::uuid
            )
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP POLICY IF EXISTS research_staged_images_household_isolation "
            "ON research_staged_images"
        )
    op.drop_index("ix_research_staged_img_expires", table_name="research_staged_images")
    op.drop_index("ix_research_staged_img_hh_purchase", table_name="research_staged_images")
    op.drop_table("research_staged_images")
    for col in (
        "field_provenance_json",
        "privacy_version",
        "hf_metadata_path",
        "hf_image_path",
        "image_sha256",
        "has_sanitized_image",
    ):
        op.drop_column("receipt_research_contributions", col)
