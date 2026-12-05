"""SQLAlchemy models for household research consent and anonymized receipt contributions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class HouseholdResearchConsent(Base):
    """Explicit opt-in consent audit record scoped to household + user + purpose."""

    __tablename__ = "household_research_consents"
    __table_args__ = (
        Index("ix_research_consent_household_purpose", "household_id", "purpose", "created_at"),
        Index(
            "ix_research_consent_hh_user_purpose",
            "household_id",
            "user_id",
            "purpose",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    household_id: Mapped[UUID] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    purpose: Mapped[str] = mapped_column(
        String(64), nullable=False, default="structured_ocr_research"
    )
    consent_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2026-12-v2")
    consented: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReceiptResearchContribution(Base):
    """Durable outbox, lease tracking, and provenance for privacy-validated contributions."""

    __tablename__ = "receipt_research_contributions"
    __table_args__ = (
        UniqueConstraint("household_id", "dedup_hash", name="uq_research_contrib_household_dedup"),
        Index("ix_research_contrib_household_status", "household_id", "status"),
        Index("ix_research_contrib_outbox", "status", "next_retry_at", "locked_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    household_id: Mapped[UUID] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    consent_purpose: Mapped[str] = mapped_column(
        String(64), nullable=False, default="structured_ocr_research"
    )
    dataset_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0.0")
    dataset_example_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    dedup_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending_redaction")
    redacted_payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    hf_dataset_repo: Mapped[str | None] = mapped_column(String(128), nullable=True)
    hf_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    deletion_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    removed_from_head_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    has_sanitized_image: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    image_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    hf_image_path: Mapped[str | None] = mapped_column(String(256), nullable=True)
    hf_metadata_path: Mapped[str | None] = mapped_column(String(256), nullable=True)
    privacy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    field_provenance_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ResearchStagedImage(Base):
    """Short-lived staged receipt image metadata for privacy-screened research contributions."""

    __tablename__ = "research_staged_images"
    __table_args__ = (
        Index("ix_research_staged_img_hh_purchase", "household_id", "purchase_id"),
        Index("ix_research_staged_img_expires", "expires_at", "deleted_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    household_id: Mapped[UUID] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    purchase_id: Mapped[UUID] = mapped_column(
        ForeignKey("purchases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    contribution_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("receipt_research_contributions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    consent_purpose: Mapped[str] = mapped_column(
        String(64), nullable=False, default="sanitized_receipt_images"
    )
    consent_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2026-12-v1")
    storage_key: Mapped[str] = mapped_column(String(256), nullable=False)
    image_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    original_ocr_snapshot_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    redaction_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    redaction_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detected_categories_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    redaction_status: Mapped[str] = mapped_column(String(32), nullable=False, default="staged")
    privacy_validation_result: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
