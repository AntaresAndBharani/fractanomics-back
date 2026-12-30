from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

import httpx

from app.auth.security import PasswordPolicyError, validate_password_policy
from app.config import Settings
from app.services.auth_service import AuthService, UserNotFoundError
from app.storage.auth_store import AuthStoreError, NullAuthStore, build_auth_store
from app.storage.gcs_auth import GcsTokenProvider


def _read_password(*, password_stdin: bool) -> str:
    if password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("New password: ")
    confirm = getpass.getpass("Confirm new password: ")
    if password != confirm:
        raise ValueError("Passwords do not match.")
    return password


async def _run_set_password(identifier: str, new_password: str) -> int:
    settings = Settings()
    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.http_timeout_seconds)) as client:
        token_provider = GcsTokenProvider(client=client, access_token=settings.gcs_access_token)
        store = build_auth_store(settings, client, token_provider=token_provider)
        if isinstance(store, NullAuthStore):
            print(
                "Error: Configure AUTH_GCS_BUCKET or AUTH_LOCAL_DIR before setting a password.",
                file=sys.stderr,
            )
            return 2

        service = AuthService(store=store)
        try:
            user = await service.set_password(identifier=identifier, new_password=new_password)
        except (PasswordPolicyError, UserNotFoundError, AuthStoreError) as exc:
            print(f"Error setting password: {exc}", file=sys.stderr)
            return 1

        print(
            f"Password updated for username={user.display_username} user_id={user.user_id} "
            "(all existing sessions revoked)."
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Set or reset a portal user's password via CLI and revoke existing sessions."
    )
    parser.add_argument(
        "--username",
        required=True,
        help="Username or email of the account to update",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from stdin (single line, no CLI arg echo).",
    )
    args = parser.parse_args(argv)

    try:
        new_password = _read_password(password_stdin=args.password_stdin)
        validate_password_policy(new_password)
    except (PasswordPolicyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return asyncio.run(_run_set_password(args.username, new_password))


if __name__ == "__main__":
    raise SystemExit(main())
