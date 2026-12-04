"""Access and response defaults for private, read-only browser views."""

from fastapi import HTTPException, Request

from routes.auth_routes import SESSION_COOKIE
from src.auth_helpers import is_delegated_credential


def saved_view_browser_owner(request: Request, *, resource: str) -> str:
    auth = getattr(request.app.state, "auth_manager", None)
    lookup = getattr(auth, "get_username_for_token", None)
    owner = None
    if callable(lookup) and not is_delegated_credential(request):
        owner = lookup(request.cookies.get(SESSION_COOKIE))
    if not owner:
        raise HTTPException(401, f"Sign in to view this {resource}")
    return owner


def saved_view_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
    }
