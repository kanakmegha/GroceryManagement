"""Dedicated receipt image staging store, pixel-level privacy pipeline, and ground-truth provenance.

Render deployment note:
`LocalEphemeralStagingStore` writes staged image bytes to `RESEARCH_IMAGE_STAGING_DIR` on the
container filesystem. On Render's starter plan, the local filesystem is ephemeral (wiped on
redeploy/restart) and not shared across multiple instances. Before enabling
`RESEARCH_IMAGE_CONTRIBUTION_ENABLED=true` in multi-instance production, swap in an encrypted
private object-storage implementation (S3/R2/GCS) implementing `ImageStagingStore`.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np
from PIL import Image, ImageDraw

from app.core.config import get_settings
from app.infra.ocr.privacy import redact_pii_text

IMAGE_PRIVACY_METHOD = "opencv_visual_plus_ocr_box_masking"
IMAGE_PRIVACY_VERSION = "2026-12-v1"

_CARD_OR_BANK_RE = re.compile(
    r"\b(?:\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}|xxxx[\s\-]?\d{4}|ifsc\s*[:\-]?\s*[A-Z]{4}0[A-Z0-9]{6})\b",
    re.IGNORECASE,
)


class ImageStagingStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> bool: ...


class LocalEphemeralStagingStore:
    """Bounded local-filesystem staging store (ephemeral on Render; single-instance only)."""

    def __init__(self, base_dir: str | None = None) -> None:
        self._base = Path(base_dir or get_settings().RESEARCH_IMAGE_STAGING_DIR)
        self._base.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, key: str) -> Path:
        clean = key.replace("..", "").lstrip("/")
        path = (self._base / clean).resolve()
        if not str(path).startswith(str(self._base.resolve())):
            raise ValueError("Invalid staging storage key")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._safe_path(key)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def get(self, key: str) -> bytes | None:
        path = self._safe_path(key)
        if not path.is_file():
            return None
        return path.read_bytes()

    def exists(self, key: str) -> bool:
        path = self._safe_path(key)
        return path.is_file()

    def delete(self, key: str) -> bool:
        path = self._safe_path(key)
        if path.is_file():
            path.unlink(missing_ok=True)
            return True
        return False


@dataclass
class ImageSanitizationResult:
    ok: bool
    sanitized_jpeg_bytes: bytes | None = None
    image_sha256: str | None = None
    redaction_method: str = IMAGE_PRIVACY_METHOD
    redaction_version: str = IMAGE_PRIVACY_VERSION
    detected_categories: list[str] = field(default_factory=list)
    redaction_status: str = "rejected_privacy"
    privacy_validation_result: str = "failed"
    rejection_reason: str | None = None
    masked_regions_count: int = 0


def _detect_visual_qr_and_barcode_boxes(
    rgb_array: np.ndarray,
) -> tuple[list[tuple[int, int, int, int]], list[str]]:
    """Run OpenCV QRCodeDetector and BarcodeDetector on raw pixels."""
    boxes: list[tuple[int, int, int, int]] = []
    cats: list[str] = []
    bgr = cv2.cvtColor(rgb_array, cv2.COLOR_RGB2BGR)

    # 1. QR codes
    qr_detector = cv2.QRCodeDetector()
    ok_qr, _decoded, points, _ = qr_detector.detectAndDecodeMulti(bgr)
    if ok_qr and points is not None:
        for poly in points:
            xs = poly[:, 0]
            ys = poly[:, 1]
            boxes.append((int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())))
        if boxes:
            cats.append("visual_qr_code")

    # 2. Barcodes (if OpenCV build includes barcode module)
    if hasattr(cv2, "barcode") and hasattr(cv2.barcode, "BarcodeDetector"):
        try:
            bc_detector = cv2.barcode.BarcodeDetector()
            ok_bc, _info, _types, bc_points = bc_detector.detectAndDecodeWithType(bgr)
            if ok_bc and bc_points is not None:
                for poly in bc_points:
                    xs = poly[:, 0]
                    ys = poly[:, 1]
                    boxes.append((int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())))
                cats.append("visual_barcode")
        except Exception:
            pass

    return boxes, cats


def sanitize_receipt_image(
    image_bytes: bytes,
    boxes: list[dict[str, Any]],
    *,
    raw_text: str = "",
    post_redaction_ocr_fn: Callable[[bytes], str] | None = None,
    face_detector_fn: Callable[[np.ndarray], list[tuple[int, int, int, int]]] | None = None,
    require_face_detector: bool = False,
) -> ImageSanitizationResult:
    """Pixel-level receipt image sanitization with visual QR/barcode detection and EXIF strip.

    Fails closed on oversized inputs, decompression bombs, decode errors, missing PII box
    coordinates, PII present in raw_text without corresponding boxes, residual PII after
    redaction, or excessive redaction area.
    """
    max_input_bytes = 15 * 1024 * 1024  # 15 MiB hard cap
    max_pixels = 25_000_000  # 25 MP decompression-bomb guard
    if len(image_bytes) > max_input_bytes:
        return ImageSanitizationResult(
            ok=False,
            rejection_reason="image_exceeds_max_bytes",
        )
    try:
        src = Image.open(io.BytesIO(image_bytes))
        w_raw, h_raw = src.size
        if w_raw * h_raw > max_pixels:
            return ImageSanitizationResult(
                ok=False,
                rejection_reason="image_exceeds_max_pixels",
            )
        # Strip EXIF and all auxiliary metadata by copying pure RGB pixels
        rgb_img = Image.new("RGB", src.size)
        rgb_img.paste(src.convert("RGB"))
    except Exception:
        return ImageSanitizationResult(
            ok=False,
            rejection_reason="image_decode_failed",
        )

    width, height = rgb_img.size
    if width < 32 or height < 32:
        return ImageSanitizationResult(
            ok=False,
            rejection_reason="image_too_small_uncertain",
        )

    rgb_arr = np.array(rgb_img)
    detected_cats: set[str] = set()
    mask_rects: list[tuple[int, int, int, int]] = []

    # 0. Conservative face screening (reject any image containing a detected face)
    if face_detector_fn is not None:
        faces = face_detector_fn(rgb_arr)
        if faces:
            return ImageSanitizationResult(
                ok=False,
                detected_categories=["face"],
                rejection_reason="face_detected_image_rejected",
            )
    elif require_face_detector:
        cascade_path = os.path.join(
            getattr(cv2, "data", type("_", (), {"haarcascades": ""})()).haarcascades,
            "haarcascade_frontalface_default.xml",
        )
        if not os.path.isfile(cascade_path):
            return ImageSanitizationResult(
                ok=False,
                rejection_reason="face_detector_unavailable",
            )
        clf = cv2.CascadeClassifier(cascade_path)
        gray = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2GRAY)
        detected_faces = clf.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4)
        if len(detected_faces) > 0:
            return ImageSanitizationResult(
                ok=False,
                detected_categories=["face"],
                rejection_reason="face_detected_image_rejected",
            )

    # 1. Independent visual QR/barcode detection
    visual_boxes, visual_cats = _detect_visual_qr_and_barcode_boxes(rgb_arr)
    for x0, y0, x1, y1 in visual_boxes:
        pad = 12
        mask_rects.append(
            (max(0, x0 - pad), max(0, y0 - pad), min(width, x1 + pad), min(height, y1 + pad))
        )
    detected_cats.update(visual_cats)

    # 2. Check if raw_text contains PII but no OCR boxes were supplied (cannot locate PII!)
    if raw_text:
        _, raw_cats = redact_pii_text(raw_text)
        if _CARD_OR_BANK_RE.search(raw_text):
            raw_cats.append("bank_or_card")
        if raw_cats and not boxes:
            return ImageSanitizationResult(
                ok=False,
                detected_categories=sorted(set(raw_cats)),
                rejection_reason="pii_outside_ocr_boxes_cannot_locate",
            )

    # 3. OCR-box PII masking with conservative margins
    for box in boxes:
        txt = str(box.get("text") or "")
        red_txt, cats = redact_pii_text(txt)
        if _CARD_OR_BANK_RE.search(txt):
            cats.append("bank_or_card")
        if cats or red_txt != txt:
            x, y, w, h = box.get("x"), box.get("y"), box.get("w"), box.get("h")
            if not all(isinstance(v, (int, float)) for v in (x, y, w, h)):
                return ImageSanitizationResult(
                    ok=False,
                    detected_categories=sorted(detected_cats | set(cats)),
                    rejection_reason="pii_box_missing_coordinates",
                )
            bx0 = int(float(x) * width)
            by0 = int(float(y) * height)
            bx1 = int((float(x) + float(w)) * width)
            by1 = int((float(y) + float(h)) * height)
            pad = max(6, int(0.08 * max(1, by1 - by0)))
            mask_rects.append(
                (
                    max(0, bx0 - pad),
                    max(0, by0 - pad),
                    min(width, bx1 + pad),
                    min(height, by1 + pad),
                )
            )
            detected_cats.update(cats)

    # 4. Paint solid black rectangles over sensitive regions
    draw = ImageDraw.Draw(rgb_img)
    masked_area = 0
    for x0, y0, x1, y1 in mask_rects:
        draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))
        masked_area += max(0, x1 - x0) * max(0, y1 - y0)

    # Guard: never silently wipe > 60% of the receipt (preserves product & price utility)
    if masked_area > 0.60 * (width * height):
        return ImageSanitizationResult(
            ok=False,
            detected_categories=sorted(detected_cats),
            rejection_reason="excessive_redaction_area_rejected",
        )

    # 5. Re-encode cleanly to JPEG (strips all EXIF/metadata)
    out = io.BytesIO()
    rgb_img.save(out, format="JPEG", quality=88, optimize=True)
    jpeg_bytes = out.getvalue()

    # 6. Post-redaction OCR verification hook (if provided)
    if post_redaction_ocr_fn is not None:
        residual_text = post_redaction_ocr_fn(jpeg_bytes) or ""
        _, residual_cats = redact_pii_text(residual_text)
        if _CARD_OR_BANK_RE.search(residual_text):
            residual_cats.append("bank_or_card")
        if residual_cats:
            return ImageSanitizationResult(
                ok=False,
                detected_categories=sorted(detected_cats | set(residual_cats)),
                rejection_reason=f"residual_pii_after_redaction:{','.join(sorted(set(residual_cats)))}",
            )

    return ImageSanitizationResult(
        ok=True,
        sanitized_jpeg_bytes=jpeg_bytes,
        image_sha256=hashlib.sha256(jpeg_bytes).hexdigest(),
        detected_categories=sorted(detected_cats),
        redaction_status="sanitized_verified",
        privacy_validation_result="passed",
        masked_regions_count=len(mask_rects),
    )


def build_field_provenance_record(
    *,
    original_prediction: dict[str, Any],
    final_values: dict[str, Any],
    correction_history: list[dict[str, Any]] | None = None,
    explicitly_approved_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Build immutable field-level provenance linking original prediction, edits, and reversals.

    Rules:
    - Untouched fields remain `unreviewed` (or `inferred`), NEVER auto-promoted to `verified`.
    - Explicit edits mark only the edited field as `explicitly_edited`.
    - Reversed edits are preserved in `correction_history` with `superseded: True`.
    """
    approved = explicitly_approved_fields or set()
    history = list(correction_history or [])
    edited_fields = {
        str(ev.get("field"))
        for ev in history
        if not ev.get("superseded", False) and ev.get("field")
    }

    field_states: dict[str, str] = {}
    all_fields = sorted(set(original_prediction.keys()) | set(final_values.keys()))
    for fname in all_fields:
        if fname in edited_fields:
            field_states[fname] = "explicitly_edited"
        elif fname in approved:
            field_states[fname] = "explicitly_approved"
        elif original_prediction.get(fname) != final_values.get(fname):
            field_states[fname] = "explicitly_edited"
        else:
            field_states[fname] = "unreviewed"

    return {
        "original_prediction": original_prediction,
        "final_values": final_values,
        "field_provenance": field_states,
        "correction_history": history,
    }
