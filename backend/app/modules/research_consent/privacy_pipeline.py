"""Privacy-first research contribution pipeline (consent -> redaction -> PII gate -> queue)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infra.ocr.privacy import redact_pii_text
from app.modules.purchases.models import Purchase
from app.modules.research_consent.models import (
    HouseholdResearchConsent,
    ReceiptResearchContribution,
)

logger = logging.getLogger(__name__)

CONSENT_PURPOSE = "structured_ocr_research"
LEGACY_CONSENT_PURPOSE = "ocr_receipt_improvement"
IMAGE_CONSENT_PURPOSE = "sanitized_receipt_images"
CURRENT_CONSENT_VERSION = "2026-12-v2"
DATASET_VERSION = "1.0.0"

# Post-redaction fail-closed leak detectors
_RESIDUAL_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RESIDUAL_PHONE_RE = re.compile(r"(?:\+?91[\s.-]?)?[6-9]\d{9}\b")
_RESIDUAL_UPI_RE = re.compile(r"\b[a-zA-Z0-9.\-_]{3,}@(?:ok\w+|ybl|upi|ibl|axl|paytm)\b", re.I)
_DIRECT_IDENTIFIER_KEYS = frozenset(
    {"user_id", "household_id", "purchase_id", "email", "phone", "mobile", "customer_name"}
)


def _salted_hash(raw: str) -> str:
    salt = get_settings().RESEARCH_CONSENT_SALT or "grocery-research-default-salt"
    return hashlib.sha256(f"{salt}:{raw}".encode()).hexdigest()


async def get_latest_consent(
    db: AsyncSession,
    household_id: UUID,
    *,
    user_id: UUID | None = None,
    purpose: str = CONSENT_PURPOSE,
) -> HouseholdResearchConsent | None:
    purposes = (
        [CONSENT_PURPOSE, LEGACY_CONSENT_PURPOSE]
        if purpose in (CONSENT_PURPOSE, LEGACY_CONSENT_PURPOSE)
        else [purpose]
    )
    stmt = select(HouseholdResearchConsent).where(
        HouseholdResearchConsent.household_id == household_id,
        HouseholdResearchConsent.purpose.in_(purposes),
    )
    if user_id is not None:
        stmt = stmt.where(HouseholdResearchConsent.user_id == user_id)
    stmt = stmt.order_by(HouseholdResearchConsent.created_at.desc()).limit(1)
    return (await db.execute(stmt)).scalar_one_or_none()


async def is_user_consented(
    db: AsyncSession,
    household_id: UUID,
    user_id: UUID | None,
    *,
    purpose: str = CONSENT_PURPOSE,
) -> bool:
    """Fail-closed per-user + household consent check."""
    if user_id is None:
        return False
    if purpose == IMAGE_CONSENT_PURPOSE and not get_settings().RESEARCH_IMAGE_CONTRIBUTION_ENABLED:
        # Image research contribution is disabled by default unless explicitly enabled.
        return False
    latest = await get_latest_consent(db, household_id, user_id=user_id, purpose=purpose)
    return bool(latest is not None and latest.consented and latest.withdrawn_at is None)


async def is_household_consented(
    db: AsyncSession,
    household_id: UUID,
    *,
    user_id: UUID | None = None,
    purpose: str = CONSENT_PURPOSE,
) -> bool:
    if user_id is not None:
        return await is_user_consented(db, household_id, user_id, purpose=purpose)
    latest = await get_latest_consent(db, household_id, purpose=purpose)
    return bool(latest is not None and latest.consented and latest.withdrawn_at is None)


def _iter_dict_keys(obj: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.append(str(k))
            keys.extend(_iter_dict_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.extend(_iter_dict_keys(item))
    return keys


def validate_no_pii_leak(payload: dict[str, Any]) -> tuple[bool, str | None]:
    """Fail-closed post-redaction privacy validation."""
    for key in _iter_dict_keys(payload):
        if key in _DIRECT_IDENTIFIER_KEYS:
            return False, f"direct_identifier_key_present:{key}"
    serialized = json.dumps(payload, sort_keys=True)
    if _RESIDUAL_EMAIL_RE.search(serialized):
        return False, "residual_email_detected"
    if _RESIDUAL_PHONE_RE.search(serialized):
        return False, "residual_phone_detected"
    if _RESIDUAL_UPI_RE.search(serialized):
        return False, "residual_upi_detected"
    return True, None


def screen_and_redact_receipt_image(
    image_bytes: bytes,
    boxes: list[dict[str, Any]],
) -> tuple[bytes | None, str | None]:
    """Screen and pixel-mask PII bounding boxes on a receipt image (fail-closed).

    Rejects the image if:
    - Image cannot be decoded.
    - Any PII-containing box lacks valid normalized coordinates (x, y, w, h).
    - QR/barcode indicators are detected (reliable masking not guaranteed).
    """
    try:
        from PIL import Image, ImageDraw  # type: ignore[import-untyped]
    except Exception:
        return None, "image_redaction_backend_unavailable"

    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return None, "image_decode_failed"

    width, height = img.size
    draw = ImageDraw.Draw(img)

    for box in boxes:
        raw_txt = str(box.get("text") or "")
        redacted_txt, cats = redact_pii_text(raw_txt)
        if "qr_or_barcode" in cats:
            return None, "qr_or_barcode_detected_image_rejected"
        if cats or redacted_txt != raw_txt:
            x = box.get("x")
            y = box.get("y")
            w = box.get("w")
            h = box.get("h")
            if not all(isinstance(v, (int, float)) for v in (x, y, w, h)):
                return None, "pii_box_missing_coordinates_image_rejected"
            x0 = max(0, int(float(x) * width) - 2)
            y0 = max(0, int(float(y) * height) - 2)
            x1 = min(width, int((float(x) + float(w)) * width) + 2)
            y1 = min(height, int((float(y) + float(h)) * height) + 2)
            draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue(), None


def sanitize_receipt_for_research(
    *,
    raw_text: str,
    boxes: list[dict[str, Any]],
    items: list[dict[str, Any]],
    total_amount_paise: int | None,
    ocr_provider: str,
    ocr_model_version: str,
    dataset_example_id: str,
    user_corrections: list[dict[str, Any]] | None = None,
    image_bytes: bytes | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Redact PII from text, boxes, and optional image, then run fail-closed leak check."""
    image_status = "not_included"
    if image_bytes is not None:
        masked_img, img_err = screen_and_redact_receipt_image(image_bytes, boxes)
        if img_err is not None or masked_img is None:
            return None, img_err or "image_redaction_failed"
        image_status = "masked_png_verified"

    redacted_text, redacted_cats = redact_pii_text(raw_text)

    sanitized_boxes: list[dict[str, Any]] = []
    for box in boxes:
        txt = str(box.get("text") or "")
        red_box_txt, _ = redact_pii_text(txt)
        sanitized_boxes.append(
            {
                "text": red_box_txt,
                "confidence": box.get("confidence"),
                "x": box.get("x"),
                "y": box.get("y"),
                "w": box.get("w"),
                "h": box.get("h"),
                "page": box.get("page", 1),
            }
        )

    sanitized_items = [
        {
            "display_name": redact_pii_text(str(it.get("display_name") or ""))[0],
            "purchase_qty": it.get("purchase_qty"),
            "purchase_unit": it.get("purchase_unit"),
            "normalized_qty": it.get("normalized_qty"),
            "base_unit": it.get("base_unit"),
            "unit_price_paise": it.get("unit_price_paise"),
            "line_total_paise": it.get("line_total_paise"),
            "field_provenance": it.get("field_provenance", "inferred_unverified"),
        }
        for it in items
    ]

    sanitized_corrections = [
        {
            "field": str(c.get("field") or ""),
            "ocr_predicted": redact_pii_text(str(c.get("ocr_predicted") or ""))[0],
            "user_final": redact_pii_text(str(c.get("user_final") or ""))[0],
            "provenance": str(c.get("provenance") or "explicit_user_edit"),
        }
        for c in (user_corrections or [])
    ]

    payload: dict[str, Any] = {
        "schema_version": "1.1.0",
        "dataset_version": DATASET_VERSION,
        "dataset_example_id": dataset_example_id,
        "ocr_provider": ocr_provider,
        "ocr_model_version": ocr_model_version,
        "anonymization_level": (
            "text_and_image_masked"
            if image_status == "masked_png_verified"
            else "text_redacted_only"
        ),
        "image_contribution_status": image_status,
        "redacted_categories": redacted_cats,
        "redacted_raw_text": redacted_text,
        "boxes": sanitized_boxes,
        "items": sanitized_items,
        "user_corrections": sanitized_corrections,
        "total_amount_paise": total_amount_paise,
        "validation_status": "user_confirmed",
        "contribution_provenance": {
            "consent_purpose": CONSENT_PURPOSE,
            "consent_version": CURRENT_CONSENT_VERSION,
            "staged_at": datetime.now(UTC).isoformat(),
        },
    }

    ok, reason = validate_no_pii_leak(payload)
    if not ok:
        return None, reason
    return payload, None


async def enqueue_receipt_contribution(
    db: AsyncSession,
    *,
    household_id: UUID,
    purchase_id: UUID,
    raw_text: str,
    boxes: list[dict[str, Any]],
    items: list[dict[str, Any]],
    total_amount_paise: int | None,
    ocr_provider: str,
    ocr_model_version: str = "rapidocr_ppocrv6_tiny_det_small_rec",
    user_corrections: list[dict[str, Any]] | None = None,
    image_bytes: bytes | None = None,
    owner_user_id: UUID | None = None,
) -> ReceiptResearchContribution | None:
    """Consent-gated, deduplicated, privacy-validated contribution enqueue (durable outbox).

    Phase 3 enforces structured-data-only scope: `image_bytes` is rejected fail-closed.
    When `owner_user_id` is supplied, consent is verified strictly for that user.
    """
    if image_bytes is not None:
        logger.info("research_contribution_rejected reason=image_contributions_disabled_in_phase3")
        return None

    if owner_user_id is not None:
        if not await is_user_consented(db, household_id, owner_user_id):
            return None
    elif not await is_household_consented(db, household_id):
        return None

    # Check if user explicitly excluded this purchase
    excl_stmt = select(ReceiptResearchContribution).where(
        ReceiptResearchContribution.household_id == household_id,
        ReceiptResearchContribution.purchase_id == purchase_id,
        ReceiptResearchContribution.status == "excluded_by_user",
    )
    if (await db.execute(excl_stmt)).scalar_one_or_none() is not None:
        return None

    dedup_hash = hashlib.sha256(
        f"{raw_text.strip()}|{total_amount_paise}|{len(items)}".encode()
    ).hexdigest()
    dup_stmt = select(ReceiptResearchContribution).where(
        ReceiptResearchContribution.household_id == household_id,
        ReceiptResearchContribution.dedup_hash == dedup_hash,
    )
    existing = (await db.execute(dup_stmt)).scalar_one_or_none()
    if existing is not None:
        logger.info(
            "research_contribution_duplicate_skipped household_id=%s example_id=%s",
            str(household_id),
            existing.dataset_example_id,
        )
        return existing

    dataset_example_id = f"ex_{_salted_hash(str(purchase_id))[:24]}"
    sanitized, rejection_reason = sanitize_receipt_for_research(
        raw_text=raw_text,
        boxes=boxes,
        items=items,
        total_amount_paise=total_amount_paise,
        ocr_provider=ocr_provider,
        ocr_model_version=ocr_model_version,
        dataset_example_id=dataset_example_id,
        user_corrections=user_corrections,
        image_bytes=None,
    )

    now = datetime.now(UTC)
    record = ReceiptResearchContribution(
        household_id=household_id,
        owner_user_id=owner_user_id,
        purchase_id=purchase_id,
        consent_purpose=CONSENT_PURPOSE,
        dataset_version=DATASET_VERSION,
        dataset_example_id=dataset_example_id,
        dedup_hash=dedup_hash,
        status="ready_for_upload" if sanitized is not None else "rejected_privacy",
        redacted_payload_json=sanitized,
        rejection_reason=rejection_reason,
        next_retry_at=now if sanitized is not None else None,
    )
    db.add(record)
    await db.flush()
    return record


def _hf_contribution_path(example_id: str, dataset_version: str = DATASET_VERSION) -> str:
    return f"data/contributions/v{dataset_version}/{example_id}.json"


async def _verify_hf_repo_is_private(
    client: httpx.AsyncClient,
    *,
    repo: str,
    headers: dict[str, str],
) -> bool:
    """Refuse to upload unless Hugging Face confirms the dataset repo is private."""
    meta_resp = await client.get(
        f"https://huggingface.co/api/datasets/{repo}",
        headers=headers,
    )
    if meta_resp.status_code != 200:
        logger.warning("hf_research_repo_check_failed status=%d", meta_resp.status_code)
        return False
    meta = meta_resp.json() if meta_resp.content else {}
    if meta.get("private") is not True:
        logger.error("hf_research_upload_blocked reason=repo_not_private repo=%s", repo)
        return False
    return True


async def upload_contribution_to_private_hf(
    db: AsyncSession,
    contribution: ReceiptResearchContribution,
    *,
    http_client: httpx.AsyncClient | None = None,
    max_retries: int = 2,
) -> bool:
    """Upload a privacy-validated contribution to a PRIVATE HF dataset repo via NDJSON commit API.

    Disabled by default (`HF_RESEARCH_UPLOAD_ENABLED=False`). Verifies repo privacy,
    uses idempotent example paths, retries transient 429/5xx responses, and isolates
    all failures so normal OCR or purchase workflows are never interrupted.
    """
    settings = get_settings()
    if not settings.HF_RESEARCH_UPLOAD_ENABLED:
        return False
    if (
        contribution.status not in ("ready_for_upload", "retry_scheduled")
        or not contribution.redacted_payload_json
    ):
        return False
    repo = settings.HF_RESEARCH_DATASET_REPO.strip()
    token = settings.HF_RESEARCH_WRITE_TOKEN.strip()
    if not repo or not token:
        logger.warning("hf_research_upload_skipped reason=missing_repo_or_token")
        return False

    ok, reason = validate_no_pii_leak(contribution.redacted_payload_json)
    if not ok:
        contribution.status = "rejected_privacy"
        contribution.rejection_reason = reason
        await db.flush()
        return False

    ds_version = str(contribution.redacted_payload_json.get("dataset_version") or DATASET_VERSION)
    file_path = _hf_contribution_path(contribution.dataset_example_id, ds_version)
    encoded_json = base64.b64encode(
        json.dumps(contribution.redacted_payload_json, indent=2, sort_keys=True).encode()
    ).decode("ascii")

    ndjson_lines = [
        json.dumps(
            {
                "key": "header",
                "value": {
                    "summary": f"Add anonymized example {contribution.dataset_example_id}",
                    "description": f"dataset_version={ds_version}",
                },
            }
        ),
        json.dumps(
            {
                "key": "file",
                "value": {
                    "content": encoded_json,
                    "path": file_path,
                    "encoding": "base64",
                },
            }
        ),
    ]
    ndjson_body = "\n".join(ndjson_lines) + "\n"
    auth_headers = {"Authorization": f"Bearer {token}"}
    commit_headers = {**auth_headers, "Content-Type": "application/x-ndjson"}
    url = f"https://huggingface.co/api/datasets/{repo}/commit/main"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        if not await _verify_hf_repo_is_private(client, repo=repo, headers=auth_headers):
            return False

        for attempt in range(max_retries + 1):
            resp = await client.post(url, headers=commit_headers, content=ndjson_body)
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                contribution.status = "uploaded"
                contribution.hf_dataset_repo = repo
                contribution.hf_commit_sha = str(data.get("commitOid") or "")[:64] or None
                contribution.updated_at = datetime.now(UTC)
                await db.flush()
                return True
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            logger.warning("hf_research_upload_failed status=%d", resp.status_code)
            return False
        return False
    except Exception as exc:
        logger.warning("hf_research_upload_exception error=%s", type(exc).__name__)
        return False
    finally:
        if owns_client:
            await client.aclose()


async def reconcile_removal_requests_with_private_hf(
    db: AsyncSession,
    *,
    household_id: UUID | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """Delete `removal_requested` examples from the private HF dataset repo and update status.

    Sets transaction-scoped PostgreSQL RLS context when `household_id` is provided.
    Examples that were never uploaded (`hf_dataset_repo` is None) are immediately
    transitioned to `removed`. Uploaded examples issue an HF Hub NDJSON `deletedFile`
    commit when `HF_RESEARCH_UPLOAD_ENABLED=True` and credentials are configured,
    marking `deletion_state="removed_from_head"` (never `purged_from_history`).
    """
    if household_id is not None:
        await set_worker_rls_household_context(db, household_id)
    stmt = select(ReceiptResearchContribution).where(
        ReceiptResearchContribution.status == "removal_requested"
    )
    if household_id is not None:
        stmt = stmt.where(ReceiptResearchContribution.household_id == household_id)
    rows = list((await db.execute(stmt)).scalars().all())
    if not rows:
        return {"removed_local": 0, "removed_remote": 0, "pending_remote": 0}

    settings = get_settings()
    token = settings.HF_RESEARCH_WRITE_TOKEN.strip()
    removed_local = 0
    removed_remote = 0
    pending_remote = 0

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        for row in rows:
            if not row.hf_dataset_repo:
                row.status = "removed"
                row.redacted_payload_json = None
                row.updated_at = datetime.now(UTC)
                removed_local += 1
                continue

            if not settings.HF_RESEARCH_UPLOAD_ENABLED or not token:
                pending_remote += 1
                continue

            file_path = _hf_contribution_path(row.dataset_example_id)
            ndjson_body = (
                "\n".join(
                    [
                        json.dumps(
                            {
                                "key": "header",
                                "value": {
                                    "summary": f"Remove example {row.dataset_example_id}",
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "key": "deletedFile",
                                "value": {"path": file_path},
                            }
                        ),
                    ]
                )
                + "\n"
            )
            url = f"https://huggingface.co/api/datasets/{row.hf_dataset_repo}/commit/main"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/x-ndjson",
            }
            try:
                resp = await client.post(url, headers=headers, content=ndjson_body)
                if resp.status_code in (200, 201, 404):
                    now = datetime.now(UTC)
                    data = resp.json() if resp.content and resp.status_code != 404 else {}
                    row.status = "removed"
                    row.deletion_state = "removed_from_head"
                    row.removed_from_head_at = now
                    row.redacted_payload_json = None
                    row.hf_commit_sha = (
                        str(data.get("commitOid") or row.hf_commit_sha or "")[:64] or None
                    )
                    row.updated_at = now
                    removed_remote += 1
                else:
                    row.deletion_state = "removal_failed"
                    pending_remote += 1
            except Exception as exc:
                logger.warning("hf_research_removal_exception error=%s", type(exc).__name__)
                row.deletion_state = "removal_failed"
                pending_remote += 1
        await db.flush()
    finally:
        if owns_client:
            await client.aclose()

    logger.info(
        "research_removal_reconciled household_id=%s removed_local=%d "
        "removed_remote=%d pending_remote=%d",
        str(household_id) if household_id else "all",
        removed_local,
        removed_remote,
        pending_remote,
    )
    return {
        "removed_local": removed_local,
        "removed_remote": removed_remote,
        "pending_remote": pending_remote,
    }


async def set_worker_rls_household_context(db: AsyncSession, household_id: UUID | None) -> None:
    """Bind transaction-scoped PostgreSQL RLS context (`app.current_household_id`).

    Fails closed if `household_id` is None so the worker never silently bypasses RLS.
    On SQLite (unit tests), validates `household_id` and is a no-op for SET LOCAL.
    """
    if household_id is None:
        raise ValueError("household_id is required for RLS-scoped outbox worker execution")
    bind = db.get_bind()
    dialect = bind.dialect.name if bind is not None else ""
    if dialect == "postgresql":
        await db.execute(
            text("SELECT set_config('app.current_household_id', :hh_id, true)"),
            {"hh_id": str(household_id)},
        )


async def claim_outbox_contribution(
    db: AsyncSession,
    contribution_id: UUID,
    *,
    household_id: UUID,
    worker_id: str,
    lease_ttl_seconds: int = 300,
) -> str | None:
    """Atomically claim a pending/stale outbox row and return its unique lease_token."""
    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=lease_ttl_seconds)
    token = f"{worker_id}:{uuid4().hex[:16]}"
    stmt = (
        update(ReceiptResearchContribution)
        .where(
            ReceiptResearchContribution.id == contribution_id,
            ReceiptResearchContribution.household_id == household_id,
            ReceiptResearchContribution.status.in_(["ready_for_upload", "retry_scheduled"]),
            or_(
                ReceiptResearchContribution.locked_at.is_(None),
                ReceiptResearchContribution.locked_at < stale_cutoff,
            ),
        )
        .values(locked_at=now, lease_token=token, updated_at=now)
    )
    res = await db.execute(stmt)
    await db.flush()
    return token if (res.rowcount or 0) == 1 else None


async def update_leased_contribution(
    db: AsyncSession,
    contribution_id: UUID,
    *,
    household_id: UUID,
    lease_token: str,
    values: dict[str, Any],
) -> bool:
    """Lease-guarded state update: fails (returns False) if another worker reclaimed the lease."""
    stmt = (
        update(ReceiptResearchContribution)
        .where(
            ReceiptResearchContribution.id == contribution_id,
            ReceiptResearchContribution.household_id == household_id,
            ReceiptResearchContribution.lease_token == lease_token,
        )
        .values(**values, updated_at=datetime.now(UTC))
    )
    res = await db.execute(stmt)
    await db.flush()
    return (res.rowcount or 0) == 1


async def process_contribution_outbox_batch(
    db: AsyncSession,
    *,
    household_id: UUID | None,
    worker_id: str = "outbox-worker",
    http_client: httpx.AsyncClient | None = None,
    limit: int = 20,
    lease_ttl_seconds: int = 300,
) -> dict[str, int]:
    """Durable, RLS-scoped, lease-safe outbox worker for structured OCR contributions.

    Enforces:
    - Fail-closed RLS household context (raises ValueError if household_id is None).
    - Unique lease_token per claim + lease-guarded updates (expired worker cannot overwrite).
    - Legacy null-owner / mismatched-household fail-closed rejection.
    - Pre-upload and post-upload consent/exclusion checks (handles withdrawal-during-upload race).
    - Bounded exponential backoff on transient HF failures.
    """
    await set_worker_rls_household_context(db, household_id)
    assert household_id is not None

    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=lease_ttl_seconds)

    cand_stmt = (
        select(ReceiptResearchContribution.id)
        .where(
            ReceiptResearchContribution.household_id == household_id,
            ReceiptResearchContribution.status.in_(["ready_for_upload", "retry_scheduled"]),
            or_(
                ReceiptResearchContribution.next_retry_at.is_(None),
                ReceiptResearchContribution.next_retry_at <= now,
            ),
            or_(
                ReceiptResearchContribution.locked_at.is_(None),
                ReceiptResearchContribution.locked_at < stale_cutoff,
            ),
        )
        .order_by(ReceiptResearchContribution.created_at.asc())
        .limit(limit)
    )
    candidate_ids = list((await db.execute(cand_stmt)).scalars().all())

    stats = {
        "claimed": 0,
        "uploaded": 0,
        "retried": 0,
        "cancelled": 0,
        "rejected": 0,
        "race_reconciled": 0,
        "lease_lost": 0,
    }

    for cid in candidate_ids:
        lease = await claim_outbox_contribution(
            db,
            cid,
            household_id=household_id,
            worker_id=worker_id,
            lease_ttl_seconds=lease_ttl_seconds,
        )
        if lease is None:
            continue
        stats["claimed"] += 1

        row = await db.get(ReceiptResearchContribution, cid)
        if row is None:
            continue

        # 1. Legacy ownership fail-closed: unknown owner_user_id must never be uploaded
        if row.owner_user_id is None:
            await update_leased_contribution(
                db,
                cid,
                household_id=household_id,
                lease_token=lease,
                values={
                    "status": "rejected_unknown_owner",
                    "rejection_reason": "missing_owner_user_id",
                    "redacted_payload_json": None,
                    "locked_at": None,
                    "lease_token": None,
                },
            )
            stats["rejected"] += 1
            continue

        # 2. Verify purchase exists and belongs to the same household and owner
        purchase = await db.get(Purchase, row.purchase_id)
        if (
            purchase is None
            or purchase.household_id != household_id
            or purchase.created_by != row.owner_user_id
        ):
            await update_leased_contribution(
                db,
                cid,
                household_id=household_id,
                lease_token=lease,
                values={
                    "status": "rejected_ownership_mismatch",
                    "rejection_reason": "purchase_household_or_owner_mismatch",
                    "redacted_payload_json": None,
                    "locked_at": None,
                    "lease_token": None,
                },
            )
            stats["rejected"] += 1
            continue

        # 3. Pre-upload consent check (per-user + household)
        if not await is_user_consented(
            db, household_id, row.owner_user_id, purpose=row.consent_purpose
        ):
            await update_leased_contribution(
                db,
                cid,
                household_id=household_id,
                lease_token=lease,
                values={
                    "status": "cancelled_consent_withdrawn",
                    "redacted_payload_json": None,
                    "locked_at": None,
                    "lease_token": None,
                },
            )
            stats["cancelled"] += 1
            continue

        # 4. Attempt private HF upload
        ok = await upload_contribution_to_private_hf(db, row, http_client=http_client)
        if ok:
            # 5. Post-upload race check: did consent withdraw or user exclude during in-flight HTTP?
            fresh_row = await db.get(ReceiptResearchContribution, cid)
            still_consented = await is_user_consented(
                db, household_id, row.owner_user_id, purpose=row.consent_purpose
            )
            excluded_now = fresh_row is not None and fresh_row.status == "excluded_by_user"
            if not still_consented or excluded_now:
                updated = await update_leased_contribution(
                    db,
                    cid,
                    household_id=household_id,
                    lease_token=lease,
                    values={
                        "status": "removal_requested",
                        "deletion_state": "removal_requested",
                        "redacted_payload_json": None,
                        "locked_at": None,
                        "lease_token": None,
                    },
                )
                if updated:
                    await reconcile_removal_requests_with_private_hf(
                        db, household_id=household_id, http_client=http_client
                    )
                    stats["race_reconciled"] += 1
                else:
                    stats["lease_lost"] += 1
            else:
                updated = await update_leased_contribution(
                    db,
                    cid,
                    household_id=household_id,
                    lease_token=lease,
                    values={
                        "status": "uploaded",
                        "hf_dataset_repo": row.hf_dataset_repo,
                        "hf_commit_sha": row.hf_commit_sha,
                        "locked_at": None,
                        "lease_token": None,
                        "last_error": None,
                    },
                )
                if updated:
                    stats["uploaded"] += 1
                else:
                    stats["lease_lost"] += 1
        else:
            next_attempt = int(row.attempt_count or 0) + 1
            backoff_s = min(3600, 30 * (2**next_attempt))
            exhausted = next_attempt >= int(row.max_attempts or 5)
            updated = await update_leased_contribution(
                db,
                cid,
                household_id=household_id,
                lease_token=lease,
                values={
                    "status": "failed_permanent" if exhausted else "retry_scheduled",
                    "attempt_count": next_attempt,
                    "next_retry_at": None if exhausted else now + timedelta(seconds=backoff_s),
                    "last_error": "hf_upload_failed_or_disabled",
                    "locked_at": None,
                    "lease_token": None,
                },
            )
            if updated:
                stats["retried"] += 1
            else:
                stats["lease_lost"] += 1

    return stats
