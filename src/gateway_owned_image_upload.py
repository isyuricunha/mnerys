"""Bounded, normalized image imports for the Gateway owner upload store."""

from io import BytesIO

from fastapi import HTTPException
from PIL import Image, ImageOps
from starlette.datastructures import Headers, UploadFile

from src.gateway_admission import AdmissionDenied

MAX_IMPORTED_IMAGE_BYTES = 2 * 1024 * 1024
MAX_NORMALIZED_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_EDGE = 2048
_FORMATS = {"png": ("PNG", "image/png"), "jpg": ("JPEG", "image/jpeg")}


def import_image_mime(extension: str) -> str:
    return _FORMATS[extension][1]


def detect_imported_image_extension(payload: bytes) -> str:
    """Select a decoder from bounded bytes when transport supplies no format."""
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_IMPORTED_IMAGE_BYTES:
        raise AdmissionDenied(422, "Image exceeds the byte limit")
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "jpg"
    raise AdmissionDenied(422, "Use a PNG or JPEG image")


def normalize_imported_image(payload: bytes, extension: str, *, stored: bool = False) -> bytes:
    """Re-encode one bounded frame; never preserve embedded metadata."""
    limit = MAX_NORMALIZED_IMAGE_BYTES if stored else MAX_IMPORTED_IMAGE_BYTES
    if not isinstance(payload, bytes) or not 0 < len(payload) <= limit:
        raise AdmissionDenied(422, "Image exceeds the byte limit")
    format_name, _ = _FORMATS[extension]
    try:
        with Image.open(BytesIO(payload), formats=(format_name,)) as opened:
            width, height = opened.size
            if (
                opened.format != format_name or getattr(opened, "n_frames", 1) != 1
                or not 0 < width <= MAX_IMAGE_EDGE or not 0 < height <= MAX_IMAGE_EDGE
            ):
                raise AdmissionDenied(422, "Use a single PNG or JPEG frame up to 2048 × 2048")
            with ImageOps.exif_transpose(opened) as oriented:
                mode = "RGBA" if format_name == "PNG" and (
                    "A" in oriented.getbands() or "transparency" in oriented.info
                ) else "RGB"
                with oriented.convert(mode) as pixels, Image.new(mode, oriented.size) as cleaned, BytesIO() as output:
                    cleaned.paste(pixels)
                    settings = {"quality": 92} if format_name == "JPEG" else {}
                    cleaned.save(output, format=format_name, **settings)
                    normalized = output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise AdmissionDenied(422, "Image could not be decoded as the selected format") from None
    if len(normalized) > MAX_NORMALIZED_IMAGE_BYTES:
        raise AdmissionDenied(422, "Normalized image exceeds 4 MiB")
    return normalized


def store_owned_image(
    services, *, owner: str, extension: str, payload: bytes, origin: str | None = None,
) -> str:
    if not owner:
        raise AdmissionDenied(403, "An authenticated owner is required")
    handler = getattr(getattr(services, "chat_handler", None), "upload_handler", None)
    if not callable(getattr(handler, "save_upload", None)) or not callable(getattr(handler, "resolve_upload", None)):
        raise AdmissionDenied(503, "The owner upload service is unavailable")
    mime = import_image_mime(extension)
    name = "image-attachment." + extension
    normalized = normalize_imported_image(payload, extension)
    with BytesIO(normalized) as content:
        file = UploadFile(content, filename=name, headers=Headers({"content-type": mime}))
        try:
            accepted = handler.save_upload(file, origin or "gateway-image:" + owner, owner=owner)
        except HTTPException as exc:
            raise AdmissionDenied(429 if exc.status_code == 429 else 422, "Image import failed upload checks") from None
    attachment_id = accepted.get("id") if isinstance(accepted, dict) else None
    meta = handler.resolve_upload(attachment_id, owner=owner) if isinstance(attachment_id, str) else None
    if (
        not isinstance(meta, dict) or meta.get("id") != attachment_id
        or meta.get("owner") != owner or meta.get("mime") != mime
    ):
        raise AdmissionDenied(409, "Image upload ownership and format could not be confirmed")
    return attachment_id
