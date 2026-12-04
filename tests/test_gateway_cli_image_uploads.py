"""Owner-scoped, bounded image imports against the actual upload index."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
import pytest

from routes import gateway_api
from src.gateway_admission import Principal
from src.gateway_owned_image_upload import MAX_IMPORTED_IMAGE_BYTES
from src.upload_handler import UploadHandler


def picture(kind, *, dims=(12, 16), metadata=False):
    output = BytesIO()
    with Image.new("RGBA" if kind == "PNG" else "RGB", dims, (40, 70, 90)) as image:
        options = {}
        if metadata and kind == "PNG":
            fields = PngInfo()
            fields.add_text("Comment", "private image metadata")
            options["pnginfo"] = fields
        if metadata and kind == "JPEG":
            orientation = Image.Exif()
            orientation[274] = 6
            options["exif"] = orientation
        image.save(output, format=kind, **options)
    return output.getvalue()


@pytest.fixture
def image_client(tmp_path, monkeypatch):
    uploader = UploadHandler(str(tmp_path), str(tmp_path / "uploads"))
    app = FastAPI()
    app.include_router(gateway_api.router)
    app.state.auth_manager = SimpleNamespace(users={"alice": {"created": 10.0}, "bob": {"created": 11.0}})
    app.state.chat_handler = SimpleNamespace(upload_handler=uploader)
    monkeypatch.setattr(gateway_api, "principal_for_chat_request", lambda request: Principal(
        request.headers.get("x-fixture-owner"), request.headers.get("x-fixture-client", "bearer"),
        frozenset({"chat"}),
    ))
    with TestClient(app, base_url="http://fixture") as client:
        yield client, uploader


@pytest.mark.parametrize(("suffix", "kind", "mime", "size"), [
    ("png", "PNG", "image/png", (12, 16)), ("jpg", "JPEG", "image/jpeg", (16, 12)),
])
def test_import_normalizes_metadata_and_uses_real_owner_store(image_client, suffix, kind, mime, size):
    client, uploader = image_client
    url = f"/api/v1/attachments/image?format={suffix}"
    headers = {"x-fixture-owner": "alice", "content-type": mime}
    payload = picture(kind, metadata=True)
    uploaded = client.post(url, headers=headers, content=payload)
    assert uploaded.status_code == 201, uploaded.text
    assert set(uploaded.json()) == {"attachment_id"}
    assert uploaded.headers["Cache-Control"] == "no-store"
    identifier = uploaded.json()["attachment_id"]
    saved = uploader.resolve_upload(identifier, owner="alice")
    assert saved["name"] == f"image-attachment.{suffix}"
    assert saved["mime"] == mime
    with Image.open(Path(saved["path"])) as clean:
        clean.load()
        assert clean.size == size and clean.format == kind
        assert not clean.getexif() and "Comment" not in clean.info
    assert uploader.resolve_upload(identifier, owner="bob") is None
    assert client.post(url, headers=headers, content=payload).json()["attachment_id"] == identifier


def test_image_input_rejected_before_any_upload_is_saved(image_client):
    client, uploader = image_client
    url = "/api/v1/attachments/image?format=png"
    headers = {"x-fixture-owner": "alice", "content-type": "image/png"}
    assert client.post(url, headers={"content-type": "image/png"}, content=b"not an image").status_code == 401
    assert client.post(url, headers={**headers, "content-type": "image/jpeg"}, content=picture("JPEG")).status_code == 415
    assert client.post(url, headers=headers, content=picture("JPEG")).status_code == 422
    assert client.post(url, headers=headers, content=picture("PNG", dims=(2049, 2))).status_code == 422
    assert client.post(url, headers=headers, content=b"a" * (MAX_IMPORTED_IMAGE_BYTES + 1)).status_code == 413
    browser = {**headers, "x-fixture-client": "browser", "Origin": "http://wrong-origin.invalid"}
    assert client.post(url, headers=browser, content=picture("PNG")).status_code == 403
    assert uploader._load_upload_index() == {}
