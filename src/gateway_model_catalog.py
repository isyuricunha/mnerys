"""Owner-scoped passive capability discovery for Gateway clients."""

from urllib.parse import urlsplit

from core.database import ModelEndpoint


def list_gateway_models(sessions, owner: str) -> list[dict]:
    """Project enabled, visible IDs without probing providers or loading keys."""
    if not isinstance(owner, str) or not owner:
        raise ValueError("Model discovery needs an authenticated owner")
    from routes.model_routes import registered_picker_model_ids
    from src.chatgpt_subscription import is_chatgpt_subscription_base

    # Query only the public projection. The presence flag is enough to
    # classify legacy keyed proxy endpoints in exactly the same way as Web.
    with sessions() as db:
        rows = db.query(
            ModelEndpoint.id, ModelEndpoint.base_url, ModelEndpoint.owner, ModelEndpoint.endpoint_kind,
            ModelEndpoint.cached_models, ModelEndpoint.hidden_models, ModelEndpoint.pinned_models,
            (ModelEndpoint.api_key.isnot(None) & (ModelEndpoint.api_key != "")).label("has_api_key"),
        ).filter(
            ModelEndpoint.is_enabled.is_(True),
            (ModelEndpoint.owner.is_(None)) | (ModelEndpoint.owner == owner),
        ).order_by(ModelEndpoint.id).all()

    items = []
    for endpoint in rows:
        if is_chatgpt_subscription_base(endpoint.base_url or "") and endpoint.owner != owner:
            continue
        try:
            host = urlsplit(endpoint.base_url or "").hostname or ""
        except ValueError:
            host = ""
        items.extend(
            {"id": name, "host": host, "endpoint_id": endpoint.id}
            for name in registered_picker_model_ids(endpoint, has_api_key=bool(endpoint.has_api_key))
        )
    return items
