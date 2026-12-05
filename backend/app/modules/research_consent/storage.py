"""Encrypted S3-compatible object storage adapter for staged research receipt images.

Features:
- Private bucket only (never generates or returns public URLs).
- Enforces HTTPS transport (rejects plain http:// unless explicitly allowed in local tests).
- Server-side encryption (`x-amz-server-side-encryption: AES256` or `aws:kms` when KMS key set).
- Deterministic, pseudonymous object keys (no household_id, user_id, or purchase_id in key).
- SHA-256 checksum verification before upload and after retrieval (fails closed on mismatch).
- Zero extra third-party SDK dependencies: uses stdlib AWS SigV4 signing + `httpx`.
- Preserves the `ImageStagingStore` protocol so providers (R2, S3, B2, GCS) are swappable.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime
from urllib.parse import quote, urlparse

import httpx

from app.core.config import get_settings
from app.modules.research_consent.image_privacy import (
    ImageStagingStore,
    LocalEphemeralStagingStore,
)

logger = logging.getLogger(__name__)


class StorageChecksumError(RuntimeError):
    """Raised when retrieved object bytes fail SHA-256 integrity verification."""


class StorageUnavailableError(RuntimeError):
    """Raised when the object storage backend is unreachable or returns an error."""


def build_pseudonymous_staging_key(
    *,
    salt: str,
    purchase_id_str: str,
    image_sha256: str,
    page_index: int = 0,
) -> str:
    """Build a deterministic, pseudonymous object key without exposing user/household IDs."""
    digest = hashlib.sha256(f"{salt}:{purchase_id_str}:{page_index}".encode()).hexdigest()[:24]
    return f"staged/v1/{digest}_{image_sha256[:16]}.bin"


def _sign_aws_v4(
    *,
    method: str,
    url: str,
    region: str,
    access_key: str,
    secret_key: str,
    payload_sha256: str,
    extra_headers: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 headers for S3-compatible REST requests."""
    dt = now or datetime.now(UTC)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")
    parsed = urlparse(url)
    host = parsed.netloc
    canonical_uri = quote(parsed.path or "/", safe="/~-._")
    canonical_querystring = parsed.query

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v.strip()

    sorted_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_querystring,
            canonical_headers,
            signed_headers,
            payload_sha256,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k_date = _hmac(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, "s3")
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    out = {k: v for k, v in headers.items() if k != "host"}
    out["Authorization"] = auth_header
    return out


class S3EncryptedImageStagingStore:
    """Durable, encrypted S3-compatible `ImageStagingStore` (path-style private bucket)."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        kms_key_id: str = "",
        http_client: httpx.Client | None = None,
        allow_insecure_http_for_tests: bool = False,
    ) -> None:
        ep = endpoint_url.rstrip("/")
        if not ep.startswith("https://") and not allow_insecure_http_for_tests:
            raise ValueError("S3 staging endpoint_url must use https://")
        if not bucket.strip():
            raise ValueError("S3 staging bucket is required")
        if not access_key_id.strip() or not secret_access_key.strip():
            raise ValueError("S3 staging credentials are required")
        self._endpoint = ep
        self._bucket = bucket.strip()
        self._region = region.strip() or "auto"
        self._access_key = access_key_id.strip()
        self._secret_key = secret_access_key.strip()
        self._kms_key_id = kms_key_id.strip()
        self._client = http_client

    def _object_url(self, key: str) -> str:
        if ".." in key or "\x00" in key or "\n" in key or "\r" in key:
            raise ValueError("Invalid S3 object key")
        clean = key.lstrip("/")
        if not clean:
            raise ValueError("S3 object key must not be empty")
        return f"{self._endpoint}/{self._bucket}/{clean}"

    def _with_client(self) -> tuple[httpx.Client, bool]:
        if self._client is not None:
            return self._client, False
        return httpx.Client(timeout=20.0), True

    def put(
        self,
        key: str,
        data: bytes,
        *,
        expected_sha256: str | None = None,
        retention_expires_iso: str | None = None,
    ) -> None:
        actual_sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and actual_sha != expected_sha256:
            raise StorageChecksumError("Pre-upload SHA-256 checksum mismatch")

        url = self._object_url(key)
        extra: dict[str, str] = {
            "content-type": "application/octet-stream",
            "x-amz-meta-sha256": actual_sha,
            "x-amz-acl": "private",
        }
        if self._kms_key_id:
            extra["x-amz-server-side-encryption"] = "aws:kms"
            extra["x-amz-server-side-encryption-aws-kms-key-id"] = self._kms_key_id
        else:
            extra["x-amz-server-side-encryption"] = "AES256"
        if retention_expires_iso:
            extra["x-amz-meta-expires-at"] = retention_expires_iso

        headers = _sign_aws_v4(
            method="PUT",
            url=url,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            payload_sha256=actual_sha,
            extra_headers=extra,
        )
        client, owns = self._with_client()
        try:
            resp = client.put(url, headers=headers, content=data)
            if resp.status_code not in (200, 201):
                raise StorageUnavailableError(f"S3 PUT failed with status {resp.status_code}")
        except StorageUnavailableError:
            raise
        except Exception as exc:
            raise StorageUnavailableError(f"S3 PUT error: {type(exc).__name__}") from exc
        finally:
            if owns:
                client.close()

    def get(self, key: str, *, expected_sha256: str | None = None) -> bytes | None:
        url = self._object_url(key)
        empty_sha = hashlib.sha256(b"").hexdigest()
        headers = _sign_aws_v4(
            method="GET",
            url=url,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            payload_sha256=empty_sha,
        )
        client, owns = self._with_client()
        try:
            resp = client.get(url, headers=headers)
            if resp.status_code == 404:
                return None
            if resp.status_code != 200:
                raise StorageUnavailableError(f"S3 GET failed with status {resp.status_code}")
            data = resp.content
            actual_sha = hashlib.sha256(data).hexdigest()
            meta_sha = resp.headers.get("x-amz-meta-sha256")
            check_sha = expected_sha256 or meta_sha
            if check_sha and actual_sha != check_sha:
                raise StorageChecksumError("Post-retrieval SHA-256 checksum mismatch")
            return data
        except (StorageChecksumError, StorageUnavailableError):
            raise
        except Exception as exc:
            raise StorageUnavailableError(f"S3 GET error: {type(exc).__name__}") from exc
        finally:
            if owns:
                client.close()

    def exists(self, key: str) -> bool:
        url = self._object_url(key)
        empty_sha = hashlib.sha256(b"").hexdigest()
        headers = _sign_aws_v4(
            method="HEAD",
            url=url,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            payload_sha256=empty_sha,
        )
        client, owns = self._with_client()
        try:
            resp = client.head(url, headers=headers)
            if resp.status_code == 200:
                return True
            if resp.status_code == 404:
                return False
            raise StorageUnavailableError(f"S3 HEAD failed with status {resp.status_code}")
        except StorageUnavailableError:
            raise
        except Exception as exc:
            raise StorageUnavailableError(f"S3 HEAD error: {type(exc).__name__}") from exc
        finally:
            if owns:
                client.close()

    def delete(self, key: str) -> bool:
        url = self._object_url(key)
        empty_sha = hashlib.sha256(b"").hexdigest()
        headers = _sign_aws_v4(
            method="DELETE",
            url=url,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            payload_sha256=empty_sha,
        )
        client, owns = self._with_client()
        try:
            resp = client.delete(url, headers=headers)
            if resp.status_code in (200, 204):
                return True
            if resp.status_code == 404:
                return False
            raise StorageUnavailableError(f"S3 DELETE failed with status {resp.status_code}")
        except StorageUnavailableError:
            raise
        except Exception as exc:
            raise StorageUnavailableError(f"S3 DELETE error: {type(exc).__name__}") from exc
        finally:
            if owns:
                client.close()


def get_image_staging_store() -> ImageStagingStore:
    """Return configured staging store (`local` for dev/tests, `s3` for encrypted storage).

    In production (`ENVIRONMENT == "production"`), refuses accidental fallback to local
    ephemeral storage and requires `RESEARCH_IMAGE_STAGING_BACKEND == "s3"`.
    """
    settings = get_settings()
    if settings.RESEARCH_IMAGE_STAGING_BACKEND == "s3":
        return S3EncryptedImageStagingStore(
            endpoint_url=settings.RESEARCH_S3_ENDPOINT_URL,
            bucket=settings.RESEARCH_S3_BUCKET,
            region=settings.RESEARCH_S3_REGION,
            access_key_id=settings.RESEARCH_S3_ACCESS_KEY_ID,
            secret_access_key=settings.RESEARCH_S3_SECRET_ACCESS_KEY,
            kms_key_id=settings.RESEARCH_S3_KMS_KEY_ID,
        )
    if settings.ENVIRONMENT == "production":
        raise RuntimeError(
            "Local ephemeral image staging is forbidden in production; "
            "configure RESEARCH_IMAGE_STAGING_BACKEND=s3"
        )
    return LocalEphemeralStagingStore(settings.RESEARCH_IMAGE_STAGING_DIR)
