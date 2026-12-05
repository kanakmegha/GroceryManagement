"""Phase 3.6 tests: dual-purpose consent, image staging, pixel-level privacy pipeline,
EXIF stripping, field-level ground-truth provenance, and linked HF image+metadata upload."""

from __future__ import annotations

import io
from uuid import UUID

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image

from app.core.config import get_settings
from app.modules.research_consent.image_privacy import (
    LocalEphemeralStagingStore,
    build_field_provenance_record,
    sanitize_receipt_image,
)
from app.modules.research_consent.worker import (
    stage_receipt_image_for_research,
    upload_payload_to_private_hf_http,
)
from tests.conftest import EphemeralJWKSProvider


def _auth_headers(jwks_provider: EphemeralJWKSProvider, sub: str) -> dict[str, str]:
    token = jwks_provider.make_token(sub=sub, email=f"{sub}@example.com", name=sub)
    return {"Authorization": f"Bearer {token}"}


def _make_jpeg_with_exif(width: int = 300, height: int = 400) -> bytes:
    img = Image.new("RGB", (width, height), color=(250, 250, 250))
    exif = img.getexif()
    exif[0x010F] = "SyntheticPhoneCamera"  # Make tag
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def test_image_privacy_exif_strip_pii_masking_and_fail_closed_rejections() -> None:
    raw_jpeg = _make_jpeg_with_exif()

    # 1. Valid PII box -> masked cleanly, EXIF stripped, product area preserved
    res = sanitize_receipt_image(
        raw_jpeg,
        boxes=[
            {
                "text": "Phone: 9876543210 UPI: buyer@ybl",
                "x": 0.05,
                "y": 0.05,
                "w": 0.6,
                "h": 0.06,
            },
            {"text": "Whole Milk 1L Rs 60.00", "x": 0.05, "y": 0.4, "w": 0.7, "h": 0.06},
        ],
    )
    assert res.ok is True
    assert res.sanitized_jpeg_bytes is not None
    assert res.redaction_status == "sanitized_verified"
    assert res.masked_regions_count == 1
    assert "phone" in res.detected_categories
    assert "upi_id" in res.detected_categories
    # Verify EXIF stripped
    sanitized_img = Image.open(io.BytesIO(res.sanitized_jpeg_bytes))
    assert len(sanitized_img.getexif()) == 0

    # 2. PII outside OCR bounding boxes -> rejected fail-closed
    res_no_boxes = sanitize_receipt_image(
        raw_jpeg,
        boxes=[],
        raw_text="Customer: Rahul\nPhone: 9876543210\nMilk 60.00",
    )
    assert res_no_boxes.ok is False
    assert res_no_boxes.rejection_reason == "pii_outside_ocr_boxes_cannot_locate"

    # 3. Missing coordinates on PII box -> rejected fail-closed
    res_missing_coords = sanitize_receipt_image(
        raw_jpeg,
        boxes=[{"text": "Email: test@example.com"}],
    )
    assert res_missing_coords.ok is False
    assert res_missing_coords.rejection_reason == "pii_box_missing_coordinates"

    # 4. Residual PII detected by post-redaction OCR -> rejected fail-closed
    res_residual = sanitize_receipt_image(
        raw_jpeg,
        boxes=[{"text": "Milk 60.00", "x": 0.1, "y": 0.4, "w": 0.5, "h": 0.05}],
        post_redaction_ocr_fn=lambda _b: "Missed phone 9876543210",
    )
    assert res_residual.ok is False
    assert (res_residual.rejection_reason or "").startswith("residual_pii_after_redaction:")

    # 5. Decode failure -> rejected fail-closed
    res_bad = sanitize_receipt_image(b"not-an-image", boxes=[])
    assert res_bad.ok is False
    assert res_bad.rejection_reason == "image_decode_failed"


def test_field_level_ground_truth_provenance_and_reversals() -> None:
    record = build_field_provenance_record(
        original_prediction={"name": "M1lk 1L", "qty": 1, "price": 60, "mrp": 65},
        final_values={"name": "Whole Milk 1L", "qty": 1, "price": 60, "mrp": 65},
        correction_history=[
            {"field": "qty", "from": 1, "to": 2, "superseded": True},
            {"field": "qty", "from": 2, "to": 1, "superseded": True},
            {"field": "name", "from": "M1lk 1L", "to": "Whole Milk 1L", "superseded": False},
        ],
        explicitly_approved_fields={"price"},
    )
    prov = record["field_provenance"]
    assert prov["name"] == "explicitly_edited"
    assert prov["price"] == "explicitly_approved"
    # Untouched fields NEVER auto-promoted to verified
    assert prov["mrp"] == "unreviewed"
    assert prov["qty"] == "unreviewed"
    assert len(record["correction_history"]) == 3


@pytest.mark.asyncio
async def test_dual_purpose_consent_image_staging_and_linked_hf_upload(
    client: AsyncClient,
    jwks_provider: EphemeralJWKSProvider,
    monkeypatch,
    tmp_path,
) -> None:
    headers = _auth_headers(jwks_provider, "clk_p36_dual")
    me = await client.get("/api/v1/auth/me", headers=headers)
    hh_id = UUID(me.json()["active_household"]["id"])
    user_id = UUID(me.json()["user"]["id"])
    headers["X-Household-Id"] = str(hh_id)

    # 1. Opt in to structured data ONLY -> image_consented remains False
    r_struct = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": True, "purpose": "structured_ocr_research"},
    )
    assert r_struct.status_code == 200
    assert r_struct.json()["consented"] is True
    assert r_struct.json()["image_consented"] is False

    # Create a purchase for FK
    draft_res = await client.post(
        "/api/v1/purchases",
        headers=headers,
        json={
            "merchant_name": "Synthetic Mart",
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

    raw_jpeg = _make_jpeg_with_exif()
    store = LocalEphemeralStagingStore(str(tmp_path / "staging"))
    session_maker = client._transport.app.state.session_maker  # type: ignore[union-attr]

    # 2. Image staging disabled by default -> returns None even with flag off
    async with session_maker() as db:
        staged_off = await stage_receipt_image_for_research(
            db,
            household_id=hh_id,
            owner_user_id=user_id,
            purchase_id=p_id,
            image_bytes=raw_jpeg,
            staging_store=store,
        )
        assert staged_off is None

    # 3. Enable image flag + grant independent image consent -> staging succeeds
    settings = get_settings()
    monkeypatch.setattr(settings, "RESEARCH_IMAGE_CONTRIBUTION_ENABLED", True)
    r_img = await client.put(
        "/api/v1/research-consent",
        headers=headers,
        json={"consented": True, "purpose": "sanitized_receipt_images"},
    )
    assert r_img.status_code == 200
    assert r_img.json()["image_consented"] is True

    async with session_maker() as db:
        staged = await stage_receipt_image_for_research(
            db,
            household_id=hh_id,
            owner_user_id=user_id,
            purchase_id=p_id,
            image_bytes=raw_jpeg,
            staging_store=store,
        )
        assert staged is not None
        assert store.get(staged.storage_key) == raw_jpeg
        await db.commit()

    # 4. Atomic HF NDJSON upload links metadata/{version}/{id}.json and images/{version}/{id}.jpg
    monkeypatch.setattr(settings, "HF_RESEARCH_UPLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "HF_RESEARCH_DATASET_REPO", "org/private-receipt-ds")
    monkeypatch.setattr(settings, "HF_RESEARCH_WRITE_TOKEN", "hf_synthetic_token")

    captured_body = ""

    def _hf_handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_body
        if request.method == "GET":
            return httpx.Response(200, json={"id": "org/private-receipt-ds", "private": True})
        captured_body = request.content.decode()
        return httpx.Response(200, json={"commitOid": "p36_linked_sha"})

    san = sanitize_receipt_image(raw_jpeg, boxes=[])
    assert san.ok is True and san.sanitized_jpeg_bytes is not None

    async with httpx.AsyncClient(transport=httpx.MockTransport(_hf_handler)) as mock_http:
        ok, _, sha, err = await upload_payload_to_private_hf_http(
            dataset_example_id="ex_p36_linked",
            payload={
                "dataset_version": "1.0.0",
                "dataset_example_id": "ex_p36_linked",
                "redacted_raw_text": "SYNTHETIC MART\nMilk 1L 60.00",
                "items": [{"display_name": "Milk 1L", "line_total_paise": 6000}],
            },
            sanitized_jpeg_bytes=san.sanitized_jpeg_bytes,
            http_client=mock_http,
        )
    assert ok is True, f"Upload failed: {err}"
    assert sha == "p36_linked_sha"
    assert "metadata/1.0.0/ex_p36_linked.json" in captured_body
    assert "images/1.0.0/ex_p36_linked.jpg" in captured_body
