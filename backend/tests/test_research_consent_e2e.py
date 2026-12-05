"""End-to-end tests for Phase 2 receipt research consent, confirm_purchase staging,
image/text PII screening, private HF NDJSON upload, and removal reconciliation."""

from __future__ import annotations

import io
from uuid import UUID

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select

from app.core.config import get_settings
from app.modules.purchases.models import Purchase
from app.modules.research_consent.models import ReceiptResearchContribution
from app.modules.research_consent.privacy_pipeline import (
    reconcile_removal_requests_with_private_hf,
    sanitize_receipt_for_research,
    upload_contribution_to_private_hf,
)
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


def _make_synthetic_png() -> bytes:
    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def _create_ocr_draft_with_raw_payload(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    raw_text: str,
    item_name: str = "Whole Milk 1L",
    edited_name: str | None = None,
) -> UUID:
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Synthetic Mart",
            "items": [
                {
                    "display_name": edited_name or item_name,
                    "raw_text": item_name,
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

    # Attach synthetic raw_ocr_payload to simulate an OCR-sourced draft
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        purchase = await db.get(Purchase, purchase_id)
        assert purchase is not None
        purchase.raw_ocr_payload = {
            "provider": "remote_rapidocr_hf",
            "model_version": "ppocrv6_tiny_small",
            "raw_text": raw_text,
            "boxes": [
                {
                    "text": raw_text.splitlines()[0],
                    "confidence": 0.98,
                    "x": 0.1,
                    "y": 0.1,
                    "w": 0.6,
                    "h": 0.05,
                }
            ],
        }
        await db.commit()
    return purchase_id


@pytest.mark.asyncio
async def test_e2e_confirm_purchase_lifecycle_consent_withdraw_exclude_and_corrections(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_e2e_lifecycle")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    # 1. No consent -> normal confirm succeeds, NO contribution staged
    p1 = await _create_ocr_draft_with_raw_payload(
        client, headers, raw_text="SYNTHETIC MART\nMilk 1L 60.00"
    )
    c1 = await client.post(f"/api/v1/purchases/{p1}/confirm", headers=headers, json={})
    assert c1.status_code == 200
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        rows = (
            (
                await db.execute(
                    select(ReceiptResearchContribution).where(
                        ReceiptResearchContribution.household_id == hh_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 0

    # 2. Opt in -> consent saved
    opt_in = await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    assert opt_in.status_code == 200
    assert opt_in.json()["consented"] is True

    # 3. Opt-in + eligible OCR receipt + explicit user edit -> staged automatically on confirm
    p2 = await _create_ocr_draft_with_raw_payload(
        client,
        headers,
        raw_text="SYNTHETIC MART\nCustomer: Test User\nUPI: user@okhdfcbank\nMilk 1L 60.00",
        item_name="M1lk 1L",
        edited_name="Whole Milk 1L",
    )
    c2 = await client.post(f"/api/v1/purchases/{p2}/confirm", headers=headers, json={})
    assert c2.status_code == 200

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        contrib = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p2
                )
            )
        ).scalar_one()
        assert contrib.status == "ready_for_upload"
        payload = contrib.redacted_payload_json
        assert payload is not None
        assert "user@okhdfcbank" not in payload["redacted_raw_text"]
        assert "Test User" not in payload["redacted_raw_text"]
        assert payload["anonymization_level"] == "text_redacted_only"
        assert payload["items"][0]["field_provenance"] == "explicit_user_edit"
        assert payload["user_corrections"][0]["ocr_predicted"] == "M1lk 1L"
        assert payload["user_corrections"][0]["user_final"] == "Whole Milk 1L"

    # 4. Individual exclusion before confirmation -> NOT staged
    p3 = await _create_ocr_draft_with_raw_payload(
        client, headers, raw_text="SYNTHETIC MART\nEggs 12pk 90.00", item_name="Eggs 12pk"
    )
    ex_res = await client.post(f"/api/v1/research-consent/purchases/{p3}/exclude", headers=headers)
    assert ex_res.status_code == 200
    c3 = await client.post(f"/api/v1/purchases/{p3}/confirm", headers=headers, json={})
    assert c3.status_code == 200
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        excl = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p3
                )
            )
        ).scalar_one()
        assert excl.status == "excluded_by_user"
        assert excl.redacted_payload_json is None

    # 5. Withdraw consent -> no future contribution staged
    w_res = await client.put("/api/v1/research-consent", headers=headers, json={"consented": False})
    assert w_res.status_code == 200
    assert w_res.json()["consented"] is False
    p4 = await _create_ocr_draft_with_raw_payload(
        client, headers, raw_text="SYNTHETIC MART\nBread 45.00", item_name="Bread"
    )
    c4 = await client.post(f"/api/v1/purchases/{p4}/confirm", headers=headers, json={})
    assert c4.status_code == 200
    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        row4 = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p4
                )
            )
        ).scalar_one_or_none()
        assert row4 is None


def test_e2e_image_screening_and_extended_pii_redaction() -> None:
    png = _make_synthetic_png()

    # Valid PII box with coordinates -> masked PNG verified
    payload, reason = sanitize_receipt_for_research(
        raw_text=(
            "SYNTHETIC MART\nLoyalty ID: LOY-998877\nPhone: 9876543210\nUPI: buyer@ybl\nMilk 60.00"
        ),
        boxes=[
            {
                "text": "Phone: 9876543210",
                "confidence": 0.99,
                "x": 0.1,
                "y": 0.1,
                "w": 0.5,
                "h": 0.1,
            }
        ],
        items=[{"display_name": "Milk", "line_total_paise": 6000}],
        total_amount_paise=6000,
        ocr_provider="remote_rapidocr_hf",
        ocr_model_version="ppocrv6_tiny_small",
        dataset_example_id="ex_img_ok",
        image_bytes=png,
    )
    assert reason is None
    assert payload is not None
    assert payload["anonymization_level"] == "text_and_image_masked"
    assert "LOY-998877" not in payload["redacted_raw_text"]
    assert "9876543210" not in payload["redacted_raw_text"]
    assert "buyer@ybl" not in payload["redacted_raw_text"]

    # QR/barcode in image box -> image rejected fail-closed
    rejected, rej_reason = sanitize_receipt_for_research(
        raw_text="SYNTHETIC MART\nupi://pay?pa=shop@upi",
        boxes=[
            {
                "text": "upi://pay?pa=shop@upi",
                "confidence": 0.95,
                "x": 0.1,
                "y": 0.1,
                "w": 0.3,
                "h": 0.3,
            }
        ],
        items=[{"display_name": "Milk", "line_total_paise": 6000}],
        total_amount_paise=6000,
        ocr_provider="remote_rapidocr_hf",
        ocr_model_version="ppocrv6_tiny_small",
        dataset_example_id="ex_img_qr",
        image_bytes=png,
    )
    assert rejected is None
    assert rej_reason == "qr_or_barcode_detected_image_rejected"


@pytest.mark.asyncio
async def test_e2e_private_hf_ndjson_upload_public_repo_block_and_removal_reconciliation(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_e2e_hf_reconcile")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    await client.put("/api/v1/research-consent", headers=headers, json={"consented": True})
    p_id = await _create_ocr_draft_with_raw_payload(
        client, headers, raw_text="SYNTHETIC MART\nOats 1kg 120.00", item_name="Oats 1kg"
    )
    assert (
        await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    ).status_code == 200

    settings = get_settings()
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    # Public repo must be blocked
    def _public_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": False})

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        contrib = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        async with httpx.AsyncClient(transport=httpx.MockTransport(_public_handler)) as mock_http:
            ok_pub = await upload_contribution_to_private_hf(db, contrib, http_client=mock_http)
            assert ok_pub is False
            assert contrib.status == "ready_for_upload"

    # Private repo upload + removal reconciliation via NDJSON commit
    seen_ops: list[str] = []

    def _private_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
        body_text = request.content.decode()
        seen_ops.append(body_text)
        return httpx.Response(200, json={"commitOid": "abc123commit"})

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        contrib = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        async with httpx.AsyncClient(transport=httpx.MockTransport(_private_handler)) as mock_http:
            ok_priv = await upload_contribution_to_private_hf(db, contrib, http_client=mock_http)
            assert ok_priv is True
            assert contrib.status == "uploaded"
            assert contrib.hf_commit_sha == "abc123commit"
            assert '"key": "file"' in seen_ops[-1]
            await db.commit()

    # Request removal via API, then run reconciliation against private HF repo
    rem_res = await client.post("/api/v1/research-consent/removal-request", headers=headers)
    assert rem_res.status_code == 200
    assert rem_res.json()["marked_for_removal"] == 1

    async with client._transport.app.state.session_maker() as db:  # type: ignore[union-attr]
        async with httpx.AsyncClient(transport=httpx.MockTransport(_private_handler)) as mock_http:
            summary = await reconcile_removal_requests_with_private_hf(
                db, household_id=hh_id, http_client=mock_http
            )
            await db.commit()
            assert summary["removed_remote"] == 1
            assert '"key": "deletedFile"' in seen_ops[-1]

        contrib_after = (
            await db.execute(
                select(ReceiptResearchContribution).where(
                    ReceiptResearchContribution.purchase_id == p_id
                )
            )
        ).scalar_one()
        assert contrib_after.status == "removed"
        assert contrib_after.redacted_payload_json is None
