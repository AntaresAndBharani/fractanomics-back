from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

import httpx

from app.auth.security import PasswordPolicyError, validate_password_policy
from app.config import Settings
from app.services.auth_service import AuthService, UserAlreadyExistsError
from app.storage.auth_store import AuthStoreError, NullAuthStore, build_auth_store
from app.storage.gcs_auth import GcsTokenProvider


def _read_password(*, password_stdin: bool, prompt: str, confirm_prompt: str) -> str:
    if password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass(prompt)
    confirm = getpass.getpass(confirm_prompt)
    if password != confirm:
        raise ValueError("Passwords do not match.")
    return password


async def _run_seed(username: str, email: str, password: str | None) -> int:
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

        service = AuthService(store=store)
        try:
            user = await service.seed_user(username=username, email=email, password=password)
        except (PasswordPolicyError, ValueError, UserAlreadyExistsError, AuthStoreError) as exc:
            print(f"Error seeding user: {exc}", file=sys.stderr)
            return 1

        print(
            f"User ready: username={user.display_username} "
            f"email={user.email} user_id={user.user_id}"
        )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently seed a portal user with an initial password set via CLI."
    )
    parser.add_argument("--username", required=True, help="Username (e.g. trader_one)")
    parser.add_argument("--email", required=True, help="Email address for the account")
    pw_group = parser.add_mutually_exclusive_group()
    pw_group.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the initial password from stdin (single line, no CLI arg echo).",
    )
    pw_group.add_argument(
        "--skip-password",
        action="store_true",
        help="Create the user with an unusable random hash (set later via app.cli.set_password).",
    )
    args = parser.parse_args(argv)

    password: str | None = None
    if not args.skip_password:
        try:
            password = _read_password(
                password_stdin=args.password_stdin,
                prompt="Password: ",
                confirm_prompt="Confirm password: ",
            )
            validate_password_policy(password)
        except (PasswordPolicyError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    return asyncio.run(_run_seed(args.username, args.email, password))


if __name__ == "__main__":
    raise SystemExit(main())
