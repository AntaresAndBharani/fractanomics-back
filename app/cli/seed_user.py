from __future__ import annotations

import argparse
import asyncio
import sys

import httpx

from app.auth.mailer import NullMailer
from app.config import Settings
from app.services.auth_service import AuthService, UserAlreadyExistsError
from app.storage.auth_store import AuthStoreError, NullAuthStore, build_auth_store
from app.storage.gcs_auth import GcsTokenProvider


async def _run_seed(username: str, email: str) -> int:
    settings = Settings()
    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.http_timeout_seconds)) as client:
        token_provider = GcsTokenProvider(client=client, access_token=settings.gcs_access_token)
        store = build_auth_store(settings, client, token_provider=token_provider)
        if isinstance(store, NullAuthStore):
            print(
                "Error: Configure AUTH_GCS_BUCKET or AUTH_LOCAL_DIR before seeding a user.",
                file=sys.stderr,
            )
            return 2

        service = AuthService(store=store, mailer=NullMailer())
        try:
            user = await service.seed_user(username=username, email=email)
        except (ValueError, UserAlreadyExistsError, AuthStoreError) as exc:
            print(f"Error seeding user: {exc}", file=sys.stderr)
            return 1

        print(
            f"User ready: username={user.display_username} email={user.email} "
            f"user_id={user.user_id} (use Forgot Password to set initial password)"
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently seed a portal user with an unusable random password hash."
    )
    parser.add_argument("--username", required=True, help="Username (e.g. trader_one)")
    parser.add_argument("--email", required=True, help="Email address for password resets")
    args = parser.parse_args(argv)
    return asyncio.run(_run_seed(args.username, args.email))


if __name__ == "__main__":
    raise SystemExit(main())
