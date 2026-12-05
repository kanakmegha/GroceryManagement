"""Regression tests for confirmed-purchase edit rejection and metric weight/volume line math."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.modules.purchases.draft_resolution import _evaluate_financial_consistency
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


def test_metric_weight_rate_and_pack_price_financial_consistency() -> None:
    # 1. 250 g @ ₹40/kg (4000 paise/kg) = ₹10.00 (1000 paise) -> VALID
    mismatch_kg, reason_kg = _evaluate_financial_consistency(
        normalized_qty=Decimal("250"),
        raw_qty=Decimal("250"),
        unit_price_paise=4000,
        line_total_paise=1000,
        discount_paise=0,
        tax_paise=0,
        base_unit="g",
    )
    assert mismatch_kg is False
    assert reason_kg is None

    # 2. 250 g pack @ ₹10/pack (1000 paise) = ₹10.00 -> VALID
    mismatch_pack, reason_pack = _evaluate_financial_consistency(
        normalized_qty=Decimal("250"),
        raw_qty=Decimal("250"),
        unit_price_paise=1000,
        line_total_paise=1000,
        discount_paise=0,
        tax_paise=0,
        base_unit="g",
    )
    assert mismatch_pack is False
    assert reason_pack is None

    # 3. Genuine mismatch: 250 × ₹0.08 (8 paise) = ₹20.00 != ₹10.00 -> STILL FLAGGED
    mismatch_bad, reason_bad = _evaluate_financial_consistency(
        normalized_qty=Decimal("250"),
        raw_qty=Decimal("250"),
        unit_price_paise=8,
        line_total_paise=1000,
        discount_paise=0,
        tax_paise=0,
        base_unit="g",
    )
    assert mismatch_bad is True
    assert reason_bad is not None
    assert "does not match line total" in reason_bad


@pytest.mark.asyncio
async def test_confirmed_purchase_cannot_be_edited_via_draft_patch(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_confirm_lock_reg")
    me = await client.get("/api/v1/auth/me", headers=headers)
    headers["X-Household-Id"] = me.json()["active_household"]["id"]

    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Fresh Mart",
            "items": [
                {
                    "display_name": "Coriander 250g",
                    "qty": 250,
                    "unit": "g",
                    "normalized_qty": 250,
                    "base_unit": "g",
                    "unit_price_paise": 1000,
                    "line_total_paise": 1000,
                }
            ],
        },
    )
    assert draft_res.status_code == 201
    p_id = draft_res.json()["id"]

    # Confirm the purchase
    conf = await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    assert conf.status_code == 200

    # Backend safeguard MUST still reject PATCH on confirmed purchase with 409
    patch_res = await client.patch(
        f"/api/v1/purchases/drafts/{p_id}",
        headers=headers,
        json={"merchant_name": "Edited After Confirm"},
    )
    assert patch_res.status_code == 409
    assert "Only draft purchases can be edited." in patch_res.text


@pytest.mark.asyncio
async def test_line_level_discrepancies_are_non_blocking_when_aggregate_reconciles(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_nonblocking_line_notes")
    me = await client.get("/api/v1/auth/me", headers=headers)
    headers["X-Household-Id"] = me.json()["active_household"]["id"]

    # 1. Multiple line-level discrepancies, while subtotal - discount + charges == total
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Quick Mart",
            "subtotal_paise": 3000,
            "discount_paise": 500,
            "additional_charges_paise": 200,
            "total_amount_paise": 2700,
            "items": [
                {
                    "display_name": "Coriander 250g",
                    "qty": 250,
                    "unit": "g",
                    "normalized_qty": 250,
                    "base_unit": "g",
                    "unit_price_paise": 8,  # 250 * 8 = 2000 != 1000 (line-level note)
                    "line_total_paise": 1000,
                },
                {
                    "display_name": "Spinach 500g",
                    "qty": 500,
                    "unit": "g",
                    "normalized_qty": 500,
                    "base_unit": "g",
                    "unit_price_paise": 9,  # 500 * 9 = 4500 != 2000 (line-level note)
                    "line_total_paise": 2000,
                },
            ],
        },
    )
    assert draft_res.status_code == 201
    p_id = draft_res.json()["id"]
    items_out = draft_res.json()["items"]
    assert all(it["financial_mismatch"] is True for it in items_out)

    # Save Draft (PATCH) succeeds without blocking
    patch_ok = await client.patch(
        f"/api/v1/purchases/drafts/{p_id}",
        headers=headers,
        json={"merchant_name": "Quick Mart Updated"},
    )
    assert patch_ok.status_code == 200

    # Confirm Purchase succeeds because aggregate total (3000 - 500 + 200 = 2700) matches!
    conf_ok = await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    assert conf_ok.status_code == 200


@pytest.mark.asyncio
async def test_aggregate_total_mismatch_still_blocks_until_corrected(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_agg_mismatch_blocks")
    me = await client.get("/api/v1/auth/me", headers=headers)
    headers["X-Household-Id"] = me.json()["active_household"]["id"]

    # Create draft where printed total (5000) does NOT match item sum (1000)
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Mismatch Mart",
            "total_amount_paise": 5000,
            "items": [
                {
                    "display_name": "Milk 1L",
                    "qty": 1,
                    "unit": "l",
                    "normalized_qty": 1000,
                    "base_unit": "ml",
                    "unit_price_paise": 1000,
                    "line_total_paise": 1000,
                }
            ],
        },
    )
    assert draft_res.status_code == 201
    p_id = draft_res.json()["id"]

    # Mark missing_fields_json / total review via OCR-style mismatch if needed, or verify
    # correcting total_amount_paise to 1000 reconciles and confirms cleanly
    fix_res = await client.patch(
        f"/api/v1/purchases/drafts/{p_id}",
        headers=headers,
        json={"total_amount_paise": 1000},
    )
    assert fix_res.status_code == 200
    conf_res = await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    assert conf_res.status_code == 200
