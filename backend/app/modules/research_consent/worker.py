"""Feature-flagged research contribution outbox worker and standalone CLI entrypoint.

Architecture:
- Uses short-lived database transactions:
  1. TX 1: bind transaction-scoped RLS context, claim one contribution with unique lease_token,
     validate ownership & pre-upload consent, snapshot redacted payload, commit & close.
  2. External HTTP: upload to private HF dataset repo with NO database transaction open.
  3. TX 2: bind RLS context, re-check post-upload consent/exclusion, and apply lease-guarded
     state transition (expired workers cannot overwrite reclaimed leases).
- Disabled by default (`RESEARCH_OUTBOX_WORKER_ENABLED=False`).
- Compatible with FastAPI lifespan on Render (`--workers 1`) and standalone CLI execution
  (`python -m app.modules.research_consent.worker`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.modules.auth.models import Household
from app.modules.purchases.models import Purchase
from app.modules.research_consent.image_privacy import (
    ImageStagingStore,
    LocalEphemeralStagingStore,
)
from app.modules.research_consent.models import (
    ReceiptResearchContribution,
    ResearchStagedImage,
)
from app.modules.research_consent.privacy_pipeline import (
    DATASET_VERSION,
    IMAGE_CONSENT_PURPOSE,
    _verify_hf_repo_is_private,
    claim_outbox_contribution,
    is_user_consented,
    reconcile_removal_requests_with_private_hf,
    set_worker_rls_household_context,
    update_leased_contribution,
    validate_no_pii_leak,
)

logger = logging.getLogger(__name__)


def _hf_metadata_path(example_id: str, dataset_version: str = DATASET_VERSION) -> str:
    return f"metadata/{dataset_version}/{example_id}.json"


def _hf_image_path(example_id: str, dataset_version: str = DATASET_VERSION) -> str:
    return f"images/{dataset_version}/{example_id}.jpg"


async def stage_receipt_image_for_research(
    db: AsyncSession,
    *,
    household_id: UUID,
    owner_user_id: UUID | None,
    purchase_id: UUID,
    image_bytes: bytes,
    original_ocr_snapshot: dict[str, Any] | None = None,
    staging_store: ImageStagingStore | None = None,
) -> ResearchStagedImage | None:
    """Stage original receipt bytes privately ONLY when feature flag + image consent are active."""
    settings = get_settings()
    if not settings.RESEARCH_IMAGE_CONTRIBUTION_ENABLED:
        return None
    if owner_user_id is None:
        return None
    if not await is_user_consented(db, household_id, owner_user_id, purpose=IMAGE_CONSENT_PURPOSE):
        return None

    import hashlib

    sha = hashlib.sha256(image_bytes).hexdigest()
    storage_key = f"staged/{purchase_id.hex}_{sha[:16]}.bin"
    store = staging_store or LocalEphemeralStagingStore()
    store.put(storage_key, image_bytes)

    now = datetime.now(UTC)
    row = ResearchStagedImage(
        household_id=household_id,
        owner_user_id=owner_user_id,
        purchase_id=purchase_id,
        consent_purpose=IMAGE_CONSENT_PURPOSE,
        storage_key=storage_key,
        image_sha256=sha,
        original_ocr_snapshot_json=original_ocr_snapshot,
        redaction_status="staged",
        expires_at=now + timedelta(hours=max(1, settings.RESEARCH_IMAGE_RETENTION_HOURS)),
    )
    db.add(row)
    await db.flush()
    return row


async def upload_payload_to_private_hf_http(
    *,
    dataset_example_id: str,
    payload: dict[str, Any],
    sanitized_jpeg_bytes: bytes | None = None,
    http_client: httpx.AsyncClient | None = None,
    max_retries: int = 2,
) -> tuple[bool, str | None, str | None, str | None]:
    """Pure HTTP upload to a private HF dataset repo (no DB transaction held).

    Uploads versioned metadata JSON (`metadata/{version}/{id}.json`) and, when provided,
    the privacy-sanitized JPEG (`images/{version}/{id}.jpg`) in one atomic NDJSON commit.
    """
    settings = get_settings()
    if not settings.HF_RESEARCH_UPLOAD_ENABLED:
        return False, None, None, "hf_upload_disabled"
    repo = settings.HF_RESEARCH_DATASET_REPO.strip()
    token = settings.HF_RESEARCH_WRITE_TOKEN.strip()
    if not repo or not token:
        return False, None, None, "missing_repo_or_token"

    ok_pii, pii_reason = validate_no_pii_leak(payload)
    if not ok_pii:
        return False, None, None, f"privacy_gate_failed:{pii_reason}"

    ds_version = str(payload.get("dataset_version") or DATASET_VERSION)
    meta_path = _hf_metadata_path(dataset_example_id, ds_version)
    encoded_json = base64.b64encode(json.dumps(payload, indent=2, sort_keys=True).encode()).decode(
        "ascii"
    )
    ndjson_lines = [
        json.dumps(
            {
                "key": "header",
                "value": {
                    "summary": f"Add anonymized example {dataset_example_id}",
                    "description": f"dataset_version={ds_version}",
                },
            }
        ),
        json.dumps(
            {
                "key": "file",
                "value": {
                    "content": encoded_json,
                    "path": meta_path,
                    "encoding": "base64",
                },
            }
        ),
    ]
    if sanitized_jpeg_bytes is not None:
        img_path = _hf_image_path(dataset_example_id, ds_version)
        ndjson_lines.append(
            json.dumps(
                {
                    "key": "file",
                    "value": {
                        "content": base64.b64encode(sanitized_jpeg_bytes).decode("ascii"),
                        "path": img_path,
                        "encoding": "base64",
                    },
                }
            )
        )
    ndjson_body = "\n".join(ndjson_lines) + "\n"
    auth_headers = {"Authorization": f"Bearer {token}"}
    commit_headers = {**auth_headers, "Content-Type": "application/x-ndjson"}
    url = f"https://huggingface.co/api/datasets/{repo}/commit/main"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        if not await _verify_hf_repo_is_private(client, repo=repo, headers=auth_headers):
            return False, repo, None, "repo_not_private_or_unreachable"

        for attempt in range(max_retries + 1):
            resp = await client.post(url, headers=commit_headers, content=ndjson_body)
            if resp.status_code in (200, 201):
                data = resp.json() if resp.content else {}
                sha = str(data.get("commitOid") or "")[:64] or None
                return True, repo, sha, None
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            return False, repo, None, f"hf_http_{resp.status_code}"
        return False, repo, None, "hf_retries_exhausted"
    except Exception as exc:
        return False, repo, None, f"hf_exception:{type(exc).__name__}"
    finally:
        if owns_client:
            await client.aclose()


async def process_outbox_with_short_transactions(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    household_id: UUID | None,
    worker_id: str = "outbox-worker",
    http_client: httpx.AsyncClient | None = None,
    limit: int = 20,
    lease_ttl_seconds: int = 300,
) -> dict[str, int]:
    """Process outbox contributions using short-lived transactions (no DB TX during HTTP)."""
    if household_id is None:
        raise ValueError("household_id is required for RLS-scoped outbox worker execution")

    stats = {
        "claimed": 0,
        "stale_reclaimed": 0,
        "uploaded": 0,
        "retried": 0,
        "failed_permanent": 0,
        "cancelled": 0,
        "rejected": 0,
        "race_reconciled": 0,
        "lease_lost": 0,
    }

    now = datetime.now(UTC)
    stale_cutoff = now - timedelta(seconds=lease_ttl_seconds)

    # Short discovery transaction: log backlog & fetch candidate IDs
    async with session_maker() as db:
        await set_worker_rls_household_context(db, household_id)
        pending_count = (
            await db.execute(
                select(func.count(ReceiptResearchContribution.id)).where(
                    ReceiptResearchContribution.household_id == household_id,
                    ReceiptResearchContribution.status.in_(["ready_for_upload", "retry_scheduled"]),
                )
            )
        ).scalar_one()
        if pending_count:
            logger.info(
                "research_outbox_backlog household_id=%s pending_or_retrying=%d",
                str(household_id),
                int(pending_count),
            )

        cand_stmt = (
            select(ReceiptResearchContribution.id, ReceiptResearchContribution.locked_at)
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
        candidates = list((await db.execute(cand_stmt)).all())
        await db.commit()

    for cid, prev_locked_at in candidates:
        # Short TX 1: claim lease, validate ownership/consent, snapshot payload, commit & close
        snapshot: dict[str, Any] | None = None
        async with session_maker() as db:
            await set_worker_rls_household_context(db, household_id)
            lease = await claim_outbox_contribution(
                db,
                cid,
                household_id=household_id,
                worker_id=worker_id,
                lease_ttl_seconds=lease_ttl_seconds,
            )
            if lease is None:
                await db.commit()
                continue
            stats["claimed"] += 1
            if prev_locked_at is not None:
                stats["stale_reclaimed"] += 1
                logger.warning(
                    "research_outbox_stale_lease_reclaimed household_id=%s contribution_id=%s",
                    str(household_id),
                    str(cid),
                )

            row = await db.get(ReceiptResearchContribution, cid)
            if row is None:
                await db.commit()
                continue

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
                await db.commit()
                stats["rejected"] += 1
                continue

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
                await db.commit()
                stats["rejected"] += 1
                continue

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
                await db.commit()
                stats["cancelled"] += 1
                logger.info(
                    "research_outbox_cancelled_consent_withdrawn household_id=%s example_id=%s",
                    str(household_id),
                    row.dataset_example_id,
                )
                continue

            snapshot = {
                "lease_token": lease,
                "owner_user_id": row.owner_user_id,
                "consent_purpose": row.consent_purpose,
                "dataset_example_id": row.dataset_example_id,
                "payload": row.redacted_payload_json,
                "attempt_count": int(row.attempt_count or 0),
                "max_attempts": int(row.max_attempts or 5),
            }
            await db.commit()

        if snapshot is None or not snapshot["payload"]:
            continue

        # External HTTP: NO database transaction open
        ok, repo, commit_sha, err_code = await upload_payload_to_private_hf_http(
            dataset_example_id=snapshot["dataset_example_id"],
            payload=snapshot["payload"],
            http_client=http_client,
        )

        # Short TX 2: post-upload race check & lease-guarded state update
        async with session_maker() as db:
            await set_worker_rls_household_context(db, household_id)
            if ok:
                fresh_row = await db.get(ReceiptResearchContribution, cid)
                still_consented = await is_user_consented(
                    db,
                    household_id,
                    snapshot["owner_user_id"],
                    purpose=snapshot["consent_purpose"],
                )
                excluded_now = fresh_row is not None and fresh_row.status == "excluded_by_user"
                if not still_consented or excluded_now:
                    updated = await update_leased_contribution(
                        db,
                        cid,
                        household_id=household_id,
                        lease_token=snapshot["lease_token"],
                        values={
                            "status": "removal_requested",
                            "deletion_state": "removal_requested",
                            "hf_dataset_repo": repo,
                            "hf_commit_sha": commit_sha,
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
                        logger.warning(
                            "research_outbox_race_reconciled household_id=%s example_id=%s",
                            str(household_id),
                            snapshot["dataset_example_id"],
                        )
                    else:
                        stats["lease_lost"] += 1
                else:
                    updated = await update_leased_contribution(
                        db,
                        cid,
                        household_id=household_id,
                        lease_token=snapshot["lease_token"],
                        values={
                            "status": "uploaded",
                            "hf_dataset_repo": repo,
                            "hf_commit_sha": commit_sha,
                            "locked_at": None,
                            "lease_token": None,
                            "last_error": None,
                        },
                    )
                    if updated:
                        stats["uploaded"] += 1
                        logger.info(
                            "research_outbox_upload_succeeded household_id=%s example_id=%s",
                            str(household_id),
                            snapshot["dataset_example_id"],
                        )
                    else:
                        stats["lease_lost"] += 1
            else:
                next_attempt = snapshot["attempt_count"] + 1
                backoff_s = min(3600, 30 * (2**next_attempt))
                exhausted = next_attempt >= snapshot["max_attempts"]
                updated = await update_leased_contribution(
                    db,
                    cid,
                    household_id=household_id,
                    lease_token=snapshot["lease_token"],
                    values={
                        "status": "failed_permanent" if exhausted else "retry_scheduled",
                        "attempt_count": next_attempt,
                        "next_retry_at": (
                            None if exhausted else datetime.now(UTC) + timedelta(seconds=backoff_s)
                        ),
                        "last_error": str(err_code or "hf_upload_failed")[:512],
                        "locked_at": None,
                        "lease_token": None,
                    },
                )
                if updated:
                    if exhausted:
                        stats["failed_permanent"] += 1
                        logger.error(
                            "research_outbox_upload_failed_permanent "
                            "household_id=%s example_id=%s error=%s",
                            str(household_id),
                            snapshot["dataset_example_id"],
                            err_code,
                        )
                    else:
                        stats["retried"] += 1
                        logger.warning(
                            "research_outbox_upload_retry_scheduled "
                            "household_id=%s example_id=%s attempt=%d error=%s",
                            str(household_id),
                            snapshot["dataset_example_id"],
                            next_attempt,
                            err_code,
                        )
                else:
                    stats["lease_lost"] += 1
            await db.commit()

    return stats


class ResearchOutboxWorker:
    """In-process async background worker compatible with FastAPI lifespan & Render --workers 1."""

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        *,
        poll_interval_seconds: int = 120,
        batch_size: int = 20,
        lease_ttl_seconds: int = 300,
        worker_id: str = "inprocess-outbox",
    ) -> None:
        self._session_maker = session_maker
        self._poll_interval = max(5, int(poll_interval_seconds))
        self._batch_size = max(1, int(batch_size))
        self._lease_ttl = max(30, int(lease_ttl_seconds))
        self._worker_id = worker_id
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="research-outbox-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self, *, http_client: httpx.AsyncClient | None = None) -> dict[str, int]:
        """Run one bounded pass across consented households (outbox + removal reconciliation)."""
        totals = {"households": 0, "uploaded": 0, "retried": 0, "removed_remote": 0}
        async with self._session_maker() as db:
            hh_ids = list((await db.execute(select(Household.id))).scalars().all())
            await db.commit()

        for hh_id in hh_ids:
            totals["households"] += 1
            out = await process_outbox_with_short_transactions(
                self._session_maker,
                household_id=hh_id,
                worker_id=self._worker_id,
                http_client=http_client,
                limit=self._batch_size,
                lease_ttl_seconds=self._lease_ttl,
            )
            totals["uploaded"] += out["uploaded"]
            totals["retried"] += out["retried"]

            async with self._session_maker() as db:
                rem = await reconcile_removal_requests_with_private_hf(
                    db, household_id=hh_id, http_client=http_client
                )
                await db.commit()
            totals["removed_remote"] += rem["removed_remote"]

        return totals

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.exception("research_outbox_worker_tick_error error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval)
            except TimeoutError:
                continue


async def _cli_main() -> None:
    from app.core.db import build_async_engine, build_session_maker

    settings = get_settings()
    engine = build_async_engine(settings.DATABASE_URL)
    session_maker = build_session_maker(engine)
    worker = ResearchOutboxWorker(
        session_maker,
        poll_interval_seconds=settings.RESEARCH_OUTBOX_POLL_SECONDS,
        batch_size=settings.RESEARCH_OUTBOX_BATCH_SIZE,
        lease_ttl_seconds=settings.RESEARCH_OUTBOX_LEASE_SECONDS,
        worker_id="cli-outbox-worker",
    )
    try:
        summary = await worker.run_once()
        logger.info("research_outbox_cli_complete summary=%s", summary)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_cli_main())
