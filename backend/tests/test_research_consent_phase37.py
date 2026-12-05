"""Phase 3.7 tests: S3EncryptedImageStagingStore (SigV4, SSE, checksums, outage),
face-detection fail-closed gate, multi-image linkage, and pseudonymous keys."""

from __future__ import annotations

import hashlib
import io

import httpx
import pytest
from PIL import Image

from app.modules.research_consent.image_privacy import (
    build_field_provenance_record,
    sanitize_receipt_image,
)
from app.modules.research_consent.storage import (
    S3EncryptedImageStagingStore,
    StorageChecksumError,
    StorageUnavailableError,
    build_pseudonymous_staging_key,
)


def _make_jpeg() -> bytes:
    img = Image.new("RGB", (240, 320), color=(248, 248, 248))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_s3_encrypted_staging_store_put_get_exists_delete_checksum_and_outage() -> None:
    # 1. Plain http:// endpoint is rejected fail-closed
    with pytest.raises(ValueError, match="must use https://"):
        S3EncryptedImageStagingStore(
            endpoint_url="http://insecure.example.com",
            bucket="private-staging",
            region="auto",
            access_key_id="AKIA_TEST",
            secret_access_key="SECRET_TEST",
        )

    # 2. Pseudonymous deterministic key contains no household/user/purchase IDs
    raw = _make_jpeg()
    sha = hashlib.sha256(raw).hexdigest()
    k0 = build_pseudonymous_staging_key(
        salt="test-salt", purchase_id_str="purchase-uuid-123", image_sha256=sha, page_index=0
    )
    k1 = build_pseudonymous_staging_key(
        salt="test-salt", purchase_id_str="purchase-uuid-123", image_sha256=sha, page_index=1
    )
    assert "purchase-uuid-123" not in k0
    assert k0 != k1

    # 3. Full PUT / HEAD / GET / DELETE cycle with SigV4 + SSE-AES256 + SHA-256 check
    objects: dict[str, tuple[bytes, dict[str, str]]] = {}
    seen_put_headers: dict[str, str] = {}

    def _s3_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PUT":
            assert request.headers.get("authorization", "").startswith("AWS4-HMAC-SHA256 ")
            assert request.headers.get("x-amz-acl") == "private"
            assert request.headers.get("x-amz-server-side-encryption") == "AES256"
            seen_put_headers.update(dict(request.headers))
            objects[path] = (
                request.content,
                {"x-amz-meta-sha256": request.headers["x-amz-meta-sha256"]},
            )
            return httpx.Response(200)
        if request.method == "HEAD":
            return httpx.Response(200 if path in objects else 404)
        if request.method == "GET":
            if path not in objects:
                return httpx.Response(404)
            body, hdrs = objects[path]
            return httpx.Response(200, content=body, headers=hdrs)
        if request.method == "DELETE":
            if path in objects:
                del objects[path]
                return httpx.Response(204)
            return httpx.Response(404)
        return httpx.Response(405)

    with httpx.Client(transport=httpx.MockTransport(_s3_handler)) as mock_client:
        store = S3EncryptedImageStagingStore(
            endpoint_url="https://r2.example.test",
            bucket="private-staging",
            region="auto",
            access_key_id="AKIA_TEST",
            secret_access_key="SECRET_TEST",
            http_client=mock_client,
        )
        assert store.exists(k0) is False
        store.put(k0, raw, expected_sha256=sha, retention_expires_iso="2026-12-06T00:00:00Z")
        assert store.exists(k0) is True
        assert seen_put_headers.get("x-amz-meta-expires-at") == "2026-12-06T00:00:00Z"
        assert store.get(k0, expected_sha256=sha) == raw

        # Corrupt stored bytes -> post-retrieval checksum fails closed
        obj_path = f"/private-staging/{k0}"
        objects[obj_path] = (b"corrupted-bytes", {"x-amz-meta-sha256": sha})
        with pytest.raises(StorageChecksumError):
            store.get(k0, expected_sha256=sha)

        assert store.delete(k0) is True
        assert store.exists(k0) is False
        assert store.get(k0) is None

    # 4. Object storage outage (503) raises StorageUnavailableError
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="Outage"))
    ) as outage_client:
        store_outage = S3EncryptedImageStagingStore(
            endpoint_url="https://r2.example.test",
            bucket="private-staging",
            region="auto",
            access_key_id="AKIA_TEST",
            secret_access_key="SECRET_TEST",
            http_client=outage_client,
        )
        with pytest.raises(StorageUnavailableError):
            store_outage.put(k0, raw)


def test_face_detection_fail_closed_and_repeated_correction_cycles() -> None:
    raw = _make_jpeg()

    # 1. Detected face -> conservatively rejected fail-closed
    res_face = sanitize_receipt_image(
        raw,
        boxes=[],
        face_detector_fn=lambda _arr: [(10, 10, 50, 50)],
    )
    assert res_face.ok is False
    assert res_face.rejection_reason == "face_detected_image_rejected"
    assert "face" in res_face.detected_categories

    # 2. require_face_detector=True when no cascade/detector available -> fails closed
    res_no_det = sanitize_receipt_image(raw, boxes=[], require_face_detector=True)
    assert res_no_det.ok is False
    assert res_no_det.rejection_reason == "face_detector_unavailable"

    # 3. Repeated correction cycles preserve full history and leave untouched fields unreviewed
    prov = build_field_provenance_record(
        original_prediction={"name": "Coke Zero", "qty": 1, "selling_price": 105, "mrp": 120},
        final_values={"name": "Coke Zero 300ml", "qty": 2, "selling_price": 105, "mrp": 120},
        correction_history=[
            {"field": "qty", "from": 1, "to": 3, "superseded": True},
            {"field": "qty", "from": 3, "to": 2, "superseded": False},
            {"field": "name", "from": "Coke Zero", "to": "Coke Zero 300ml", "superseded": False},
        ],
    )
    assert prov["field_provenance"]["name"] == "explicitly_edited"
    assert prov["field_provenance"]["qty"] == "explicitly_edited"
    assert prov["field_provenance"]["selling_price"] == "unreviewed"
    assert prov["field_provenance"]["mrp"] == "unreviewed"


def test_p1_security_hardening_bounds_key_traversal_and_prod_local_block(monkeypatch) -> None:
    from app.core.config import get_settings
    from app.modules.research_consent.storage import get_image_staging_store

    # 1. Oversized input (>15 MiB) rejected fail-closed before decode
    oversized = b"\x00" * (15 * 1024 * 1024 + 1)
    res_big = sanitize_receipt_image(oversized, boxes=[])
    assert res_big.ok is False
    assert res_big.rejection_reason == "image_exceeds_max_bytes"

    # 2. Path traversal in S3 object key rejected fail-closed
    store = S3EncryptedImageStagingStore(
        endpoint_url="https://r2.example.test",
        bucket="private-staging",
        region="auto",
        access_key_id="AKIA_TEST",
        secret_access_key="SECRET_TEST",
    )
    with pytest.raises(ValueError, match="Invalid S3 object key"):
        store.exists("../other-bucket/secret.bin")

    # 3. Production refuses accidental fallback to local ephemeral storage
    settings = get_settings()
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "RESEARCH_IMAGE_STAGING_BACKEND", "local")
    with pytest.raises(RuntimeError, match="forbidden in production"):
        get_image_staging_store()
