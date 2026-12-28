from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI

from app.main import require_authenticated_user
from app.services.auth_service import AuthenticatedUser

TEST_AUTH_USER = AuthenticatedUser(
    user_id="usr_test_frcttrdr",
    username="frcttrdr",
    email="fractanomics@gmail.com",
    session_expires_at=datetime.now(UTC) + timedelta(hours=24),
    remember_me=False,
)


def authenticate_test_app(app: FastAPI, user: AuthenticatedUser = TEST_AUTH_USER) -> FastAPI:
    """Attach a deterministic authenticated user override for non-auth endpoint tests."""
    app.dependency_overrides[require_authenticated_user] = lambda: user
    return app
