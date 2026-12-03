"""Seal one owner-scoped image to an admitted, verified vision route."""

import base64
from dataclasses import dataclass
import hashlib
import os
import stat
from pathlib import Path
from urllib.parse import urlsplit

from src.gateway_admission import AdmissionDenied
from src.gateway_attachment_context import AdmittedTextAttachment, resolve_admitted_attachments
from src.gateway_context_admission import owner_for_admitted_context
from src.gateway_owned_image_upload import MAX_NORMALIZED_IMAGE_BYTES, normalize_imported_image

_MIME_EXTENSIONS = {"image/png": ("png",), "image/jpeg": ("jpg", "jpeg")}


def _route_identity(session) -> tuple:
    return tuple(getattr(session, field, None) for field in ("incarnation_id", "endpoint_id", "endpoint_url", "model"))


def has_cached_image_input(model: str, url: str, owner: str) -> bool:
    """Trust exact route metadata already in the catalog, not name guesses."""
    from src.model_metadata import resolve_model_metadata

    modality = resolve_model_metadata(None, model, url, owner=owner, allow_network=False).modalities
    inputs = modality.value.get("input") if isinstance(modality.value, dict) else None
    outputs = modality.value.get("output") if isinstance(modality.value, dict) else None
    return (
        isinstance(inputs, (list, tuple)) and "image" in inputs
        and isinstance(outputs, (list, tuple)) and "text" in outputs
    )


def _require_registered_current_route(session_id: str, owner: str, route: tuple) -> None:
    from core import database
    from core.database import ModelEndpoint, Session
    from src.endpoint_resolver import build_chat_url, normalize_base
    from src.chatgpt_subscription import is_chatgpt_subscription_base

    incarnation, endpoint_id, url, model = route
    with database.SessionLocal() as db:
        saved = db.query(Session.id, ModelEndpoint.base_url, ModelEndpoint.owner).join(
            ModelEndpoint, ModelEndpoint.id == Session.endpoint_id,
        ).filter(
            Session.id == session_id, Session.owner == owner, Session.incarnation_id == incarnation,
            Session.endpoint_id == endpoint_id, Session.endpoint_url == url, Session.model == model,
            ModelEndpoint.is_enabled.is_(True),
            (ModelEndpoint.owner == owner) | ModelEndpoint.owner.is_(None),
            (ModelEndpoint.model_type == "llm") | ModelEndpoint.model_type.is_(None),
        ).first()
    if (
        saved is None or build_chat_url(normalize_base(saved.base_url or "")) != url
        or (is_chatgpt_subscription_base(saved.base_url or "") and saved.owner != owner)
    ):
        raise AdmissionDenied(409, "Image turn route is no longer registered for this conversation")


@dataclass(frozen=True)
class GatewayImageInput:
    owner: str
    session_id: str
    route: tuple
    upload: AdmittedTextAttachment

    def ensure_current_route(self, admission, session) -> None:
        if (
            self.owner != owner_for_admitted_context(admission, session, self.session_id)
            or self.route != _route_identity(session)
        ):
            raise AdmissionDenied(409, "Image turn model or conversation changed; review and retry")
        _require_registered_current_route(self.session_id, self.owner, self.route)

    def parts(self, prompt: str, *, upload_handler, ports) -> list[dict]:
        current = _resolve_image(self.upload.attachment_id, self.owner, upload_handler, ports)
        if current != self.upload:
            raise AdmissionDenied(409, "Selected image changed during preparation")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            with os.fdopen(os.open(current.path, flags), "rb") as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode) or info.st_size != current.size
                    or (info.st_dev, info.st_ino) != (current.device, current.inode)
                ):
                    raise ValueError
                payload = source.read(MAX_NORMALIZED_IMAGE_BYTES + 1)
            if (
                len(payload) != current.size
                or hashlib.sha256(payload).hexdigest() != current.checksum_sha256
            ):
                raise ValueError
        except (OSError, ValueError):
            raise AdmissionDenied(409, "Selected image changed during preparation") from None

        # Normalize Web-origin images too; filenames and uploaded metadata
        # cannot establish format, limits or canonical pixels by themselves.
        extension = _MIME_EXTENSIONS[current.mime][0]
        image = normalize_imported_image(payload, extension, stored=True)
        return [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{current.mime};base64,{base64.b64encode(image).decode('ascii')}"}},
        ]

    def history_reference(self) -> dict:
        info = self.upload
        return {
            "id": info.attachment_id, "name": info.name, "mime": info.mime,
            "size": info.size, "checksum_sha256": info.checksum_sha256,
        }


def _resolve_image(identifier: str, owner: str, upload_handler, ports) -> AdmittedTextAttachment:
    selected = resolve_admitted_attachments(
        attachment_ids=(identifier,), owner=owner, upload_handler=upload_handler,
        ports=ports, profile="text_and_image", max_chat_upload_bytes=MAX_NORMALIZED_IMAGE_BYTES,
    )[0]
    allowed = _MIME_EXTENSIONS.get(selected.mime, ())
    if selected.kind != "image" or Path(selected.name).suffix.lower().lstrip(".") not in allowed:
        raise AdmissionDenied(422, "Only PNG and JPEG images are supported")
    return selected


def require_gateway_image_route(admission, session) -> tuple[str, tuple]:
    from src.settings import get_setting

    owner = owner_for_admitted_context(admission, session, admission.session_id)
    route = _route_identity(session)
    if not owner or not all(isinstance(part, str) and part for part in route):
        raise AdmissionDenied(422, "Choose an exact registered vision model before attaching an image")
    _require_registered_current_route(admission.session_id, owner, route)
    if not urlsplit(route[2]).path.rstrip("/").endswith(("/chat/completions", "/messages")):
        raise AdmissionDenied(422, "This registered adapter is not enabled for CLI image input")
    if not get_setting("vision_enabled", True) or not has_cached_image_input(route[3], route[2], owner):
        raise AdmissionDenied(422, "Image input is not confirmed or enabled for this registered model")
    return owner, route


def prepare_gateway_image(admission, session, identifier: str, *, upload_handler, ports) -> GatewayImageInput:
    owner, route = require_gateway_image_route(admission, session)
    selected = _resolve_image(identifier, owner, upload_handler, ports)
    result = GatewayImageInput(owner, admission.session_id, route, selected)
    result.ensure_current_route(admission, session)
    return result
