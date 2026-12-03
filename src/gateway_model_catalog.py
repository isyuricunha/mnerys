"""Owner-scoped passive capability discovery for Gateway clients."""

import json
from urllib.parse import urlsplit

from core.database import ModelEndpoint


def list_gateway_models(sessions, owner: str) -> list[dict]:
    """Project enabled, visible IDs without probing providers or loading keys."""
    if not isinstance(owner, str) or not owner:
        raise ValueError("Model discovery needs an authenticated owner")
    with sessions() as db:
        rows = db.query(ModelEndpoint.id, ModelEndpoint.base_url, ModelEndpoint.cached_models).filter(
            ModelEndpoint.is_enabled.is_(True),
            (ModelEndpoint.owner.is_(None)) | (ModelEndpoint.owner == owner),
        ).order_by(ModelEndpoint.id).all()

    items = []
    for endpoint_id, base_url, cached in rows:
        try:
            host = urlsplit(base_url or "").hostname or ""
        except ValueError:
            host = ""
        if isinstance(cached, str):
            try:
                cached = json.loads(cached)
            except ValueError:
                continue
        if isinstance(cached, list):
            items.extend({"id": name, "host": host, "endpoint_id": endpoint_id}
                         for name in cached if isinstance(name, str) and name.strip())
    return items
