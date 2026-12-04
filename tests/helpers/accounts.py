"""Credentials for disposable authentication test accounts only."""

from secrets import token_urlsafe


def new_fixture_password() -> str:
    """Generate a different compliant password for each fixture account."""
    return "Aa9!" + token_urlsafe(24)
