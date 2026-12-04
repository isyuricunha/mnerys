"""Small text imports through the canonical owner-scoped upload store."""

from io import BytesIO
from pathlib import PurePath

from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile

from src.gateway_admission import AdmissionDenied

MAX_IMPORTED_TEXT_BYTES = 32 * 1024
_SUFFIX_MIME = {".txt": "text/plain", ".md": "text/markdown"}


def import_text_mime(name: str) -> str:
    if (
        not isinstance(name, str) or not 1 <= len(name) <= 128 or name != name.strip()
        or "/" in name or "\\" in name or not all(char.isprintable() for char in name)
    ):
        raise AdmissionDenied(422, "Choose a simple .txt or .md filename")
    mime = _SUFFIX_MIME.get(PurePath(name).suffix.lower())
    if mime is None:
        raise AdmissionDenied(422, "Only .txt and .md imports are supported")
    return mime


def store_owned_text_document(services, *, owner: str, origin: str, name: str, payload: bytes) -> str:
    mime = import_text_mime(name)
    if not owner or not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_IMPORTED_TEXT_BYTES:
        raise AdmissionDenied(422, "Text imports require 1–32768 bytes")
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise AdmissionDenied(422, "Text imports must contain valid UTF-8") from None
    if not decoded.strip() or "\x00" in decoded:
        raise AdmissionDenied(422, "Text imports must not be blank or binary")

    handler = getattr(getattr(services, "chat_handler", None), "upload_handler", None)
    if not callable(getattr(handler, "save_upload", None)) or not callable(getattr(handler, "resolve_upload", None)):
        raise AdmissionDenied(503, "The owner upload service is unavailable")
    with BytesIO(payload) as source:
        file = UploadFile(source, filename=name, headers=Headers({"content-type": mime}))
        try:
            accepted = handler.save_upload(file, origin, owner=owner)
        except HTTPException as exc:
            raise AdmissionDenied(
                429 if exc.status_code == 429 else 422,
                "The text import did not pass owner upload checks",
            ) from None
    attachment_id = accepted.get("id") if isinstance(accepted, dict) else None
    meta = handler.resolve_upload(attachment_id, owner=owner) if isinstance(attachment_id, str) else None
    if not isinstance(meta, dict) or meta.get("owner") != owner or meta.get("id") != attachment_id:
        raise AdmissionDenied(409, "Text upload ownership could not be confirmed")
    return attachment_id
