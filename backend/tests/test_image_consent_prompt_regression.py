"""Regression tests for tri-state `sanitized_receipt_images` consent."""

from __future__ import annotations

from uuid import UUID

import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.modules.research_consent.worker import stage_receipt_image_for_research
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_existing_users_see_not_asked_for_image_consent_and_transitions(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
    tmp_path,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_existing_img_prompt")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    user_id = UUID(me.json()["user"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    # 1. Existing user with NO research-consent record -> image_consent_state == "not_asked"
    r0 = await client.get("/api/v1/research-consent", headers=headers)
    assert r0.status_code == 200
    assert r0.json()["consented"] is False
    assert r0.json()["image_consented"] is False
    assert r0.json()["image_consent_state"] == "not_asked"
    assert r0.json()["image_answered"] is False

    # 2. Existing user with historical receipt upload + structured OCR consent
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Historical Mart",
            "items": [
                {
                    "display_name": "Milk 1L",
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
    p_id = UUID(draft_res.json()["id"])
    assert (
        await client.post(f"/api/v1/purchases/{p_id}/confirm", headers=headers, json={})
    ).status_code == 200

    r_struct = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": True, "purpose": "structured_ocr_research"},
    )
    assert r_struct.status_code == 200
    assert r_struct.json()["consented"] is True
    assert r_struct.json()["answered"] is True
    # MUST STILL BE not_asked for sanitized_receipt_images!
    assert r_struct.json()["image_consented"] is False
    assert r_struct.json()["image_consent_state"] == "not_asked"
    assert r_struct.json()["image_answered"] is False

    # Backend enforcement: missing image consent blocks staging even if feature flag is True
    settings = get_settings()
    monkeypatch.setattr(settings, "RESEARCH_IMAGE_CONTRIBUTION_ENABLED", True)
    session_maker = client._transport.app.state.session_maker  # type: ignore[union-attr]
    async with session_maker() as db:
        staged = await stage_receipt_image_for_research(
            db,
            household_id=hh_id,
            owner_user_id=user_id,
            purchase_id=p_id,
            image_bytes=b"synthetic-jpeg",
        )
        assert staged is None

    # 3. Explicit decline -> state becomes "declined" (distinct from "not_asked")
    r_dec = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": False, "purpose": "sanitized_receipt_images"},
    )
    assert r_dec.status_code == 200
    assert r_dec.json()["image_consented"] is False
    assert r_dec.json()["image_consent_state"] == "declined"
    assert r_dec.json()["image_answered"] is True
    # Structured consent remains independently accepted
    assert r_dec.json()["consented"] is True

    # 4. Explicit accept -> state becomes "accepted"
    r_acc = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": True, "purpose": "sanitized_receipt_images"},
    )
    assert r_acc.status_code == 200
    assert r_acc.json()["image_consented"] is True
    assert r_acc.json()["image_consent_state"] == "accepted"
    assert r_acc.json()["image_answered"] is True
    assert r_acc.json()["consented"] is True

    # 5. Withdraw -> state returns to "declined" (not "not_asked")
    r_wd = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": False, "purpose": "sanitized_receipt_images"},
    )
    assert r_wd.status_code == 200
    assert r_wd.json()["image_consented"] is False
    assert r_wd.json()["image_consent_state"] == "declined"
    assert r_wd.json()["image_answered"] is True
