"""FastAPI endpoints for household research consent, receipt exclusion, and removal requests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.tenancy import HouseholdContext, get_household_context
from app.modules.research_consent.models import (
    HouseholdResearchConsent,
    ReceiptResearchContribution,
)
from app.modules.research_consent.privacy_pipeline import (
    CONSENT_PURPOSE,
    CURRENT_CONSENT_VERSION,
    IMAGE_CONSENT_PURPOSE,
    get_latest_consent,
)

router = APIRouter(prefix="/research-consent", tags=["research-consent"])


class ResearchConsentOut(BaseModel):
    purpose: str = CONSENT_PURPOSE
    consent_version: str = CURRENT_CONSENT_VERSION
    consented: bool = False
    image_consented: bool = False
    image_consent_state: Literal["not_asked", "accepted", "declined"] = "not_asked"
    image_answered: bool = False
    answered: bool = False
    consented_at: datetime | None = None
    withdrawn_at: datetime | None = None
    pending_removals: int = 0
    failed_removals: int = 0


def _derive_image_consent_state(
    latest_img: HouseholdResearchConsent | None,
) -> tuple[bool, Literal["not_asked", "accepted", "declined"], bool]:
    if latest_img is None:
        return False, "not_asked", False
    if latest_img.consented and latest_img.withdrawn_at is None:
        return True, "accepted", True
    return False, "declined", True


class ResearchConsentUpdateIn(BaseModel):
    consented: bool
    purpose: str = CONSENT_PURPOSE
    consent_version: str = CURRENT_CONSENT_VERSION


class RemovalRequestOut(BaseModel):
    marked_for_removal: int
    note: str


@router.get("", response_model=ResearchConsentOut)
async def get_research_consent(
    ctx: HouseholdContext = Depends(get_household_context),
    db: AsyncSession = Depends(get_db),
) -> ResearchConsentOut:
    latest = await get_latest_consent(db, ctx.household.id, user_id=ctx.user.id)
    latest_img = await get_latest_consent(
        db, ctx.household.id, user_id=ctx.user.id, purpose=IMAGE_CONSENT_PURPOSE
    )
    img_consented, img_state, img_answered = _derive_image_consent_state(latest_img)
    rem_rows = (
        (
            await db.execute(
                select(ReceiptResearchContribution.deletion_state).where(
                    ReceiptResearchContribution.household_id == ctx.household.id,
                    ReceiptResearchContribution.status == "removal_requested",
                )
            )
        )
        .scalars()
        .all()
    )
    pending_removals = len(rem_rows)
    failed_removals = sum(1 for st in rem_rows if st == "removal_failed")
    if latest is None:
        return ResearchConsentOut(
            consented=False,
            image_consented=img_consented,
            image_consent_state=img_state,
            image_answered=img_answered,
            answered=False,
            pending_removals=pending_removals,
            failed_removals=failed_removals,
        )
    return ResearchConsentOut(
        purpose=latest.purpose,
        consent_version=latest.consent_version,
        consented=bool(latest.consented and latest.withdrawn_at is None),
        image_consented=img_consented,
        image_consent_state=img_state,
        image_answered=img_answered,
        answered=True,
        consented_at=latest.consented_at,
        withdrawn_at=latest.withdrawn_at,
        pending_removals=pending_removals,
        failed_removals=failed_removals,
    )


@router.put("", response_model=ResearchConsentOut)
async def update_research_consent(
    payload: ResearchConsentUpdateIn,
    ctx: HouseholdContext = Depends(get_household_context),
    db: AsyncSession = Depends(get_db),
) -> ResearchConsentOut:
    now = datetime.now(UTC)
    target_purpose = (
        IMAGE_CONSENT_PURPOSE if payload.purpose == IMAGE_CONSENT_PURPOSE else CONSENT_PURPOSE
    )
    prev = await get_latest_consent(
        db, ctx.household.id, user_id=ctx.user.id, purpose=target_purpose
    )
    record = HouseholdResearchConsent(
        household_id=ctx.household.id,
        user_id=ctx.user.id,
        purpose=target_purpose,
        consent_version=payload.consent_version,
        consented=payload.consented,
        consented_at=now if payload.consented else (prev.consented_at if prev else None),
        withdrawn_at=None if payload.consented else now,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    latest_struct = await get_latest_consent(db, ctx.household.id, user_id=ctx.user.id)
    latest_img = await get_latest_consent(
        db, ctx.household.id, user_id=ctx.user.id, purpose=IMAGE_CONSENT_PURPOSE
    )
    img_consented, img_state, img_answered = _derive_image_consent_state(latest_img)
    return ResearchConsentOut(
        purpose=record.purpose,
        consent_version=record.consent_version,
        consented=bool(
            latest_struct is not None
            and latest_struct.consented
            and latest_struct.withdrawn_at is None
        ),
        image_consented=img_consented,
        image_consent_state=img_state,
        image_answered=img_answered,
        answered=latest_struct is not None,
        consented_at=record.consented_at,
        withdrawn_at=record.withdrawn_at,
    )


@router.post("/purchases/{purchase_id}/exclude")
async def exclude_purchase_from_research(
    purchase_id: UUID,
    ctx: HouseholdContext = Depends(get_household_context),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    stmt = select(ReceiptResearchContribution).where(
        ReceiptResearchContribution.household_id == ctx.household.id,
        ReceiptResearchContribution.purchase_id == purchase_id,
    )
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        existing.status = "excluded_by_user"
        existing.redacted_payload_json = None
    else:
        db.add(
            ReceiptResearchContribution(
                household_id=ctx.household.id,
                purchase_id=purchase_id,
                dataset_example_id=f"excl_{purchase_id.hex[:20]}",
                dedup_hash=f"excl_{purchase_id.hex}",
                status="excluded_by_user",
                redacted_payload_json=None,
            )
        )
    await db.commit()
    return {"status": "excluded_by_user", "purchase_id": str(purchase_id)}


@router.post("/removal-request", response_model=RemovalRequestOut)
async def request_research_data_removal(
    ctx: HouseholdContext = Depends(get_household_context),
    db: AsyncSession = Depends(get_db),
) -> RemovalRequestOut:
    stmt = select(ReceiptResearchContribution).where(
        ReceiptResearchContribution.household_id == ctx.household.id,
        ReceiptResearchContribution.status.in_(["ready_for_upload", "uploaded"]),
    )
    rows = list((await db.execute(stmt)).scalars().all())
    for row in rows:
        row.status = "removal_requested"
        row.deletion_state = "removal_requested"
        row.redacted_payload_json = None
    await db.commit()
    return RemovalRequestOut(
        marked_for_removal=len(rows),
        note=(
            "Eligible contributed examples have been marked for removal from the active dataset "
            "HEAD and future dataset versions. Prior Git history revisions, cached copies, "
            "exported snapshots, and previously trained aggregate model weights cannot be "
            "guaranteed retroactively purged."
        ),
    )
