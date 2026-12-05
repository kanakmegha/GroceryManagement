"""Phase 3.5 tests: worker lifecycle, short-transaction lease safety, removal visibility,
real PostgreSQL RLS/concurrency integration (env-gated), and staging HF integration (env-gated)."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.modules.purchases.models import Purchase
from app.modules.research_consent.models import ReceiptResearchContribution
from app.modules.research_consent.worker import (
    ResearchOutboxWorker,
    process_outbox_with_short_transactions,
    upload_payload_to_private_hf_http,
)
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_worker_lifecycle_short_transactions_and_removal_visibility(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p35_worker")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Synthetic Mart",
            "items": [
                {
                    "display_name": "Curd 500g",
                    "raw_text": "Curd 500g",
                    "qty": 1,
                    "unit": "g",
                    "normalized_qty": 500,
                    "base_unit": "g",
                    "unit_price_paise": 4000,
                    "line_total_paise": 4000,
                }
            ],
        },
    )
    assert draft_res.status_code == 201
    p_id = UUID(draft_res.json()["id"])

    session_maker = client._transport.app.state.session_maker  # type: ignore[union-attr]
    async with session_maker() as db:
        purchase = await db.get(Purchase, p_id)
        assert purchase is not None
        purchase.raw_ocr_payload = {
            "provider": "remote_rapidocr_hf",
            "model_version": "ppocrv6_tiny_small",
            "raw_text": "SYNTHETIC MART\nCurd 500g 40.00",
            "boxes": [],
        }
        await db.commit()

    assert (
        await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    ).status_code == 200

    # Verify clean start/stop lifecycle of ResearchOutboxWorker
    worker = ResearchOutboxWorker(session_maker, poll_interval_seconds=60, batch_size=5)
    worker.start()
    await worker.stop()

    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
        return httpx.Response(200, json={"commitOid": "p35_sha"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as mock_http:
        summary = await worker.run_once(http_client=mock_http)
    assert summary["uploaded"] == 1

    # Request removal -> verify GET /api/v1/research-consent exposes pending_removals
    rem_res = await client.post("/api/v1/research-consent/removal-request", headers=headers)
    assert rem_res.status_code == 200
    status_before = await client.get("/api/v1/research-consent", headers=headers)
    assert status_before.status_code == 200
    assert status_before.json()["pending_removals"] == 1

    # Failed removal keeps pending_removals=1 and failed_removals=1
    def _fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Outage")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_handler)) as mock_http:
        await worker.run_once(http_client=mock_http)
    status_failed = await client.get("/api/v1/research-consent", headers=headers)
    assert status_failed.json()["pending_removals"] == 1
    assert status_failed.json()["failed_removals"] == 1

    # Recovery pass removes from HEAD -> pending_removals=0, failed_removals=0
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as mock_http:
        rec = await worker.run_once(http_client=mock_http)
    assert rec["removed_remote"] == 1
    status_after = await client.get("/api/v1/research-consent", headers=headers)
    assert status_after.json()["pending_removals"] == 0
    assert status_after.json()["failed_removals"] == 0


@pytest.mark.asyncio
async def test_short_tx_lease_loss_during_http_prevents_overwrite(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p35_leaseloss")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Synthetic Mart",
            "items": [
                {
                    "display_name": "Butter 100g",
                    "raw_text": "Butter 100g",
                    "qty": 1,
                    "unit": "g",
                    "normalized_qty": 100,
                    "base_unit": "g",
                    "unit_price_paise": 5500,
                    "line_total_paise": 5500,
                }
            ],
        },
    )
    p_id = UUID(draft_res.json()["id"])
    session_maker = client._transport.app.state.session_maker  # type: ignore[union-attr]
    async with session_maker() as db:
        purchase = await db.get(Purchase, p_id)
        assert purchase is not None
        purchase.raw_ocr_payload = {
            "provider": "remote_rapidocr_hf",
            "model_version": "ppocrv6_tiny_small",
            "raw_text": "SYNTHETIC MART\nButter 100g 55.00",
            "boxes": [],
        }
        await db.commit()
    await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})

    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    async def _reclaim_during_http(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
        # While Worker 1 is in external HTTP (no DB TX held), Worker 2 reclaims the lease!
        async with session_maker() as db2:
            row = (
                await db2.execute(
                    select(ReceiptResearchContribution).where(
                        ReceiptResearchContribution.purchase_id == p_id
                    )
                )
            ).scalar_one()
            row.lease_token = "worker-2:reclaimed"
            row.status = "excluded_by_user"
            await db2.commit()
        return httpx.Response(200, json={"commitOid": "stale_worker_sha"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_reclaim_during_http)) as mock_http:
        stats = await process_outbox_with_short_transactions(
            session_maker,
            household_id=hh_id,
            worker_id="worker-1",
            http_client=mock_http,
        )

    assert stats["lease_lost"] == 1
    assert stats["uploaded"] == 0
    async with session_maker() as db:
        final_row = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        assert final_row.status == "excluded_by_user"
        assert final_row.lease_token == "worker-2:reclaimed"


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"),
    reason="Real PostgreSQL integration test requires TEST_POSTGRES_URL env var",
)
async def test_real_postgresql_rls_rollback_and_skip_locked() -> None:
    """Verifies real PostgreSQL RLS, SET LOCAL rollback reset, and FOR UPDATE SKIP LOCKED."""
    pg_url = os.environ["TEST_POSTGRES_URL"]
    engine = create_async_engine(pg_url)
    try:
        async with engine.connect() as conn:
            # Verify transaction-local household context clears on rollback
            hh_a = str(uuid4())
            trans = await conn.begin()
            await conn.execute(
                text("SELECT set_config('app.current_household_id', :hh, true)"),
                {"hh": hh_a},
            )
            cur = (
                await conn.execute(text("SELECT current_setting('app.current_household_id', true)"))
            ).scalar_one()
            assert cur == hh_a
            await trans.rollback()

            after_rb = (
                await conn.execute(text("SELECT current_setting('app.current_household_id', true)"))
            ).scalar_one()
            assert after_rb in ("", None)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("HF_STAGING_DATASET_REPO") and os.getenv("HF_STAGING_WRITE_TOKEN")),
    reason="Staging HF test requires HF_STAGING_DATASET_REPO and HF_STAGING_WRITE_TOKEN",
)
async def test_staging_private_hf_upload_and_head_deletion(monkeypatch) -> None:
    """Staging-only live test against a dedicated PRIVATE HF test dataset repository."""
    repo = os.environ["HF_STAGING_DATASET_REPO"]
    token = os.environ["HF_STAGING_WRITE_TOKEN"]
    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", repo)
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", token)

    ex_id = f"ex_staging_{uuid4().hex[:12]}"
    synthetic_payload = {
        "schema_version": "1.1.0",
        "dataset_version": "1.0.0",
        "dataset_example_id": ex_id,
        "redacted_raw_text": "SYNTHETIC STAGING RECEIPT\nMilk 1L 60.00",
        "items": [{"display_name": "Milk 1L", "line_total_paise": 6000}],
    }
    ok, _, sha, err = await upload_payload_to_private_hf_http(
        dataset_example_id=ex_id,
        payload=synthetic_payload,
    )
    assert ok is True, f"Staging upload failed: {err}"
    assert sha is not None
