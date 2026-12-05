"""Tests for consent-based receipt contribution, privacy pipeline, and HF upload safety."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.modules.research_consent.privacy_pipeline import (
    enqueue_receipt_contribution,
    sanitize_receipt_for_research,
    upload_contribution_to_private_hf,
    validate_no_pii_leak,
)
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name="Consent User")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_consent_default_false_opt_in_withdraw_exclusion_and_cross_household_isolation(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers_a = _auth_headers(jwks_provider, "clk_consent_a")
    me_a = await client.get("/api/v1/auth/me", headers=headers_a)
    assert me_a.status_code == 200
    hh_a = me_a.json()["active_household"]["id"]
    headers_a["X-Household-Id"] = hh_a

    headers_b = _auth_headers(jwks_provider, "clk_consent_b")
    me_b = await client.get("/api/v1/auth/me", headers=headers_b)
    assert me_b.status_code == 200
    hh_b = me_b.json()["active_household"]["id"]
    headers_b["X-Household-Id"] = hh_b

    # 1. Default consent is false and unanswered
    r0 = await client.get("/api/v1/research-consent", headers=headers_a)
    assert r0.status_code == 200
    assert r0.json()["consented"] is False
    assert r0.json()["answered"] is False

    # 2. Explicit opt-in for Household A does NOT grant consent for Household B
    r1 = await client.put(
        "/api/v1/research-consent",
        headers=headers_a,
        json={"consented": True},
    )
    assert r1.status_code == 200
    assert r1.json()["consented"] is True
    assert r1.json()["answered"] is True
    assert r1.json()["consented_at"] is not None

    rb = await client.get("/api/v1/research-consent", headers=headers_b)
    assert rb.status_code == 200
    assert rb.json()["consented"] is False

    # 3. Withdraw consent for Household A
    r2 = await client.put(
        "/api/v1/research-consent",
        headers=headers_a,
        json={"consented": False},
    )
    assert r2.status_code == 200
    assert r2.json()["consented"] is False
    assert r2.json()["withdrawn_at"] is not None

    # 4. Removal request succeeds cleanly
    rem = await client.post("/api/v1/research-consent/removal-request", headers=headers_a)
    assert rem.status_code == 200
    assert "marked_for_removal" in rem.json()


def test_privacy_redaction_and_fail_closed_leak_gate() -> None:
    payload, reason = sanitize_receipt_for_research(
        raw_text="FRESH MART\nCustomer: Rahul\nEmail: test@example.com\nMilk 1L 60.00",
        boxes=[
            {
                "text": "Email: test@example.com",
                "confidence": 0.99,
                "x": 0.1,
                "y": 0.1,
                "w": 0.5,
                "h": 0.03,
            }
        ],
        items=[
            {
                "display_name": "Milk 1L",
                "purchase_qty": 1,
                "purchase_unit": "l",
                "line_total_paise": 6000,
            }
        ],
        total_amount_paise=6000,
        ocr_provider="remote_rapidocr_hf",
        ocr_model_version="ppocrv6_tiny_small",
        dataset_example_id="ex_abc123",
    )
    assert reason is None
    assert payload is not None
    assert "test@example.com" not in payload["redacted_raw_text"]
    assert "user_id" not in payload
    assert "household_id" not in payload
    assert "purchase_id" not in payload

    # Direct identifier or residual phone must fail closed
    ok, fail_reason = validate_no_pii_leak({"redacted_raw_text": "Call 9876543210 now"})
    assert ok is False
    assert fail_reason == "residual_phone_detected"

    ok2, fail_reason2 = validate_no_pii_leak({"household_id": "1234", "text": "ok"})
    assert ok2 is False
    assert fail_reason2 == "direct_identifier_key_present:household_id"


@pytest.mark.asyncio
async def test_enqueue_dedup_exclusion_and_hf_upload_failure_isolation(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    # Create a real household + purchase draft via API
    headers = _auth_headers(jwks_provider, "clk_contrib_pipe")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    # Without consent, enqueue returns None
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        res_no_consent = await enqueue_receipt_contribution(
            db,
            household_id=hh_id,
            purchase_id=uuid4(),
            raw_text="FRESH MART\nMilk 60.00",
            boxes=[],
            items=[{"display_name": "Milk", "line_total_paise": 6000}],
            total_amount_paise=6000,
            ocr_provider="remote_rapidocr_hf",
        )
        assert res_no_consent is None

    # Grant consent
    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})

    # Create a manual draft purchase to get a valid purchase_id FK
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Fresh Mart",
            "items": [
                {
                    "display_name": "Whole Milk",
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
    purchase_id = UUID(draft_res.json()["id"])

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        c1 = await enqueue_receipt_contribution(
            db,
            household_id=hh_id,
            purchase_id=purchase_id,
            raw_text="FRESH MART\nWhole Milk 60.00",
            boxes=[],
            items=[{"display_name": "Whole Milk", "line_total_paise": 6000}],
            total_amount_paise=6000,
            ocr_provider="remote_rapidocr_hf",
        )
        await db.commit()
        assert c1 is not None
        assert c1.status == "ready_for_upload"

        # Duplicate receipt deduplicates cleanly
        c2 = await enqueue_receipt_contribution(
            db,
            household_id=hh_id,
            purchase_id=purchase_id,
            raw_text="FRESH MART\nWhole Milk 60.00",
            boxes=[],
            items=[{"display_name": "Whole Milk", "line_total_paise": 6000}],
            total_amount_paise=6000,
            ocr_provider="remote_rapidocr_hf",
        )
        assert c2 is not None
        assert c2.id == c1.id

        # HF upload failure (503) is caught safely and does not raise
        monkeypatch.setenv("HF_RESEARCH_UPLOAD_ENABLED", "true")
        monkeypatch.setenv("HF_RESEARCH_DATASET_REPO", "Meg89/private-ocr-test")
        monkeypatch.setenv("HF_RESEARCH_WRITE_TOKEN", "hf_test_token")
        get_settings.cache_clear()

        failing_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="down"))
        )
        uploaded = await upload_contribution_to_private_hf(db, c1, http_client=failing_client)
        await failing_client.aclose()
        assert uploaded is False
        assert c1.status == "ready_for_upload"
        get_settings.cache_clear()

    # Individual receipt exclusion clears payload and sets excluded_by_user
    excl = await client.post(
        f"/api/v1/research-consent/purchases/{purchase_id}/exclude",
        headers=headers,
    )
    assert excl.status_code == 200
    assert excl.json()["status"] == "excluded_by_user"
