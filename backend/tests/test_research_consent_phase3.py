"""Phase 3 tests: durable outbox lease safety, concurrent claims, withdrawal-during-upload race,
legacy null-owner fail-closed, structured-data-only scope, and RLS household context."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.modules.purchases.models import Purchase
from app.modules.research_consent.models import (
    HouseholdResearchConsent,
    ReceiptResearchContribution,
)
from app.modules.research_consent.privacy_pipeline import (
    CONSENT_PURPOSE,
    IMAGE_CONSENT_PURPOSE,
    claim_outbox_contribution,
    enqueue_receipt_contribution,
    is_user_consented,
    process_contribution_outbox_batch,
    update_leased_contribution,
)
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


async def _create_confirmed_ocr_purchase(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    raw_text: str,
) -> UUID:
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Synthetic Mart",
            "items": [
                {
                    "display_name": "Whole Milk 1L",
                    "raw_text": "Whole Milk 1L",
                    "qty": 1,
                    "unit": "l",
                    "normalized_qty": 1000,
                    "base_unit": "ml",
                    "unit_price_paise": 6000,
                    "line_total_paise": 6000,
                }
            ],
        },
    )
    assert draft_res.status_code == 201
    p_id = UUID(draft_res.json()["id"])
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        purchase = await db.get(Purchase, p_id)
        assert purchase is not None
        purchase.raw_ocr_payload = {
            "provider": "remote_rapidocr_hf",
            "model_version": "ppocrv6_tiny_small",
            "raw_text": raw_text,
            "boxes": [],
        }
        await db.commit()
    conf = await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    assert conf.status_code == 200
    return p_id


@pytest.mark.asyncio
async def test_outbox_concurrent_claims_stale_recovery_and_lease_token_guard(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p3_lease")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    p_id = await _create_confirmed_ocr_purchase(
        client, headers, raw_text="SYNTHETIC MART\nMilk 60.00"
    )

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        row = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()

        # Worker A claims the contribution
        token_a = await claim_outbox_contribution(
            db, row.id, household_id=hh_id, worker_id="worker-a"
        )
        assert token_a is not None

        # Concurrent Worker B cannot claim while lease is fresh
        token_b_blocked = await claim_outbox_contribution(
            db, row.id, household_id=hh_id, worker_id="worker-b"
        )
        assert token_b_blocked is None

        # Simulate backend restart / stale lease (> 5 min old)
        row.locked_at = datetime.now(UTC) - timedelta(minutes=10)
        await db.flush()

        # Worker B reclaims the stale lease with a new token
        token_b = await claim_outbox_contribution(
            db, row.id, household_id=hh_id, worker_id="worker-b"
        )
        assert token_b is not None
        assert token_b != token_a

        # Expired Worker A attempts to overwrite state using stale token_a -> MUST FAIL
        stale_write = await update_leased_contribution(
            db,
            row.id,
            household_id=hh_id,
            lease_token=token_a,
            values={"status": "uploaded"},
        )
        assert stale_write is False

        # Active Worker B succeeds with its current token_b
        valid_write = await update_leased_contribution(
            db,
            row.id,
            household_id=hh_id,
            lease_token=token_b,
            values={"status": "uploaded", "locked_at": None, "lease_token": None},
        )
        assert valid_write is True


@pytest.mark.asyncio
async def test_withdrawal_during_inflight_upload_triggers_removal_reconciliation(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p3_race")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    user_id = UUID(me.json()["user"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    p_id = await _create_confirmed_ocr_purchase(
        client, headers, raw_text="SYNTHETIC MART\nRice 2kg 180.00"
    )

    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    seen_ops: list[str] = []
    withdrawn_during_upload = False

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        # Intercept HF POST: withdraw consent right when the upload commit is in flight
        async def _racing_handler(request: httpx.Request) -> httpx.Response:
            nonlocal withdrawn_during_upload
            if request.method == "GET":
                return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
            body = request.content.decode()
            seen_ops.append(body)
            if '"key": "file"' in body and not withdrawn_during_upload:
                withdrawn_during_upload = True
                # Simulate consent withdrawal occurring while the HF upload is in flight
                db.add(
                    HouseholdResearchConsent(
                        household_id=hh_id,
                        user_id=user_id,
                        purpose=CONSENT_PURPOSE,
                        consented=False,
                        withdrawn_at=datetime.now(UTC),
                        created_at=datetime.now(UTC) + timedelta(seconds=2),
                    )
                )
                await db.flush()
            return httpx.Response(200, json={"commitOid": "race_commit_1"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_racing_handler)) as mock_http:
            stats = await process_contribution_outbox_batch(
                db, household_id=hh_id, worker_id="w-race", http_client=mock_http
            )
            await db.commit()

        assert stats["race_reconciled"] == 1
        assert any('"key": "deletedFile"' in op for op in seen_ops)

        row = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        assert row.status == "removed"
        assert row.deletion_state == "removed_from_head"
        assert row.removed_from_head_at is not None
        assert row.redacted_payload_json is None


@pytest.mark.asyncio
async def test_legacy_null_owner_structured_only_rls_missing_context_and_backoff(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p3_safety")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    user_id = UUID(me.json()["user"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    p_id = await _create_confirmed_ocr_purchase(
        client, headers, raw_text="SYNTHETIC MART\nSugar 1kg 50.00"
    )

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        # 1. Missing household context fails closed
        with pytest.raises(ValueError, match="household_id is required"):
            await process_contribution_outbox_batch(db, household_id=None)

        # 2. Structured-data-only: image consent always False, image_bytes rejected
        assert await is_user_consented(db, hh_id, user_id, purpose=IMAGE_CONSENT_PURPOSE) is False
        img_res = await enqueue_receipt_contribution(
            db,
            household_id=hh_id,
            purchase_id=p_id,
            owner_user_id=user_id,
            raw_text="SYNTHETIC MART\nSalt 20.00",
            boxes=[],
            items=[],
            total_amount_paise=2000,
            ocr_provider="remote_rapidocr_hf",
            image_bytes=b"fake-png",
        )
        assert img_res is None

        # 3. Legacy null-owner row fails closed and is never uploaded
        legacy_row = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        legacy_row.owner_user_id = None
        await db.commit()

        stats = await process_contribution_outbox_batch(db, household_id=hh_id, worker_id="w-leg")
        await db.commit()
        assert stats["rejected"] == 1
        await db.refresh(legacy_row)
        assert legacy_row.status == "rejected_unknown_owner"
        assert legacy_row.redacted_payload_json is None

    # 4. HF outage -> bounded exponential backoff retry, then succeeds on recovery
    p2 = await _create_confirmed_ocr_purchase(
        client, headers, raw_text="SYNTHETIC MART\nTea 250g 140.00"
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    def _outage_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        async with httpx.AsyncClient(transport=httpx.MockTransport(_outage_handler)) as mock_http:
            s1 = await process_contribution_outbox_batch(
                db, household_id=hh_id, worker_id="w-outage", http_client=mock_http
            )
            await db.commit()
        assert s1["retried"] == 1

        r2 = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p2
                )
            )
        ).scalar_one()
        assert r2.status == "retry_scheduled"
        assert r2.attempt_count == 1
        assert r2.next_retry_at is not None

        # Fast-forward retry window and recover HF
        r2.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()

        def _ok_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
            return httpx.Response(200, json={"commitOid": "recovered_sha"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as mock_http:
            s2 = await process_contribution_outbox_batch(
                db, household_id=hh_id, worker_id="w-recover", http_client=mock_http
            )
            await db.commit()
        assert s2["uploaded"] == 1
        await db.refresh(r2)
        assert r2.status == "uploaded"
        assert r2.hf_commit_sha == "recovered_sha"
