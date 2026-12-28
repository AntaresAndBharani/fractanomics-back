from __future__ import annotations

import html
import logging
from typing import Protocol

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

_RESEND_API_URL = "https://api.resend.com/emails"


class MailerError(Exception):
    """Raised when transactional email delivery fails."""


class AuthMailer(Protocol):
    async def send_password_reset(
        self,
        *,
        to_email: str,
        username: str,
        reset_url: str,
        expires_minutes: int,
    ) -> None: ...


class ResendMailer:
    """Async zero-extra-dependency transactional mailer via Resend HTTPS API."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str,
        from_email: str,
        timeout_seconds: float = 10.0,
        api_url: str = _RESEND_API_URL,
    ) -> None:
        self._client = client
        self._api_key = api_key.strip()
        self._from_email = from_email.strip()
        self._timeout = timeout_seconds
        self._api_url = api_url
        if not self._api_key or not self._from_email:
            raise ValueError("ResendMailer requires api_key and from_email.")

    async def send_password_reset(
        self,
        *,
        to_email: str,
        username: str,
        reset_url: str,
        expires_minutes: int,
    ) -> None:
        safe_user = html.escape(username)
        safe_url = html.escape(reset_url, quote=True)
        text_body = (
            f"Hello {username},\n\n"
            "We received a request to reset your Fractanomics portal password.\n"
            f"Use this single-use link (valid for {expires_minutes} minutes) "
            "to set a new password:\n\n"
            f"{reset_url}\n\n"
            "If you did not request this, you can safely ignore this email. "
            "Your password will remain unchanged.\n"
        )
        html_body = (
            "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', "
            'sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; color: #0f172a;">'
            '<h2 style="margin: 0 0 12px; font-size: 18px;">Reset your Fractanomics password</h2>'
            f'<p style="margin: 0 0 16px; font-size: 14px; line-height: 1.5;">'
            f"Hello <strong>{safe_user}</strong>, use the single-use link below to set a new "
            f"password. This link expires in <strong>{expires_minutes} minutes</strong>.</p>"
            f'<p style="margin: 0 0 20px;">'
            f'<a href="{safe_url}" style="display: inline-block; background: #2563eb; '
            "color: #ffffff; text-decoration: none; font-weight: 600; font-size: 14px; "
            'padding: 10px 18px; border-radius: 8px;">Set new password</a></p>'
            f'<p style="margin: 0 0 12px; font-size: 12px; color: #64748b; '
            f'word-break: break-all;">Or open: {safe_url}</p>'
            '<p style="margin: 0; font-size: 12px; color: #64748b;">'
            "If you did not request this email, you can safely ignore it.</p></div>"
        )
        payload = {
            "from": self._from_email,
            "to": [to_email],
            "subject": "Reset your Fractanomics password",
            "text": text_body,
            "html": html_body,
        }
        try:
            response = await self._client.post(
                self._api_url,
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise MailerError("Password reset email request failed.") from exc

        if response.status_code not in (200, 201, 202):
            logger.warning("Resend email delivery failed with status=%s", response.status_code)
            raise MailerError(f"Email provider returned HTTP {response.status_code}.")


class ConsoleMailer:
    """Development/test mailer that logs reset delivery without calling external APIs."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str | int]] = []

    async def send_password_reset(
        self,
        *,
        to_email: str,
        username: str,
        reset_url: str,
        expires_minutes: int,
    ) -> None:
        self.sent.append(
            {
                "to_email": to_email,
                "username": username,
                "reset_url": reset_url,
                "expires_minutes": expires_minutes,
            }
        )
        logger.info(
            "DEV password reset link issued for user=%s expires_minutes=%s url=%s",
            username,
            expires_minutes,
            reset_url,
        )


class NullMailer:
    """Fallback mailer when outbound email credentials are not configured."""

    async def send_password_reset(
        self,
        *,
        to_email: str,
        username: str,
        reset_url: str,
        expires_minutes: int,
    ) -> None:
        raise MailerError("Password reset email delivery is not configured.")


def build_auth_mailer(settings: Settings, client: httpx.AsyncClient) -> AuthMailer:
    if settings.resend_api_key.strip() and settings.auth_email_from.strip():
        return ResendMailer(
            client=client,
            api_key=settings.resend_api_key,
            from_email=settings.auth_email_from,
            timeout_seconds=settings.auth_email_timeout_seconds,
        )
    if settings.app_env.strip().lower() in {"local", "test"}:
        return ConsoleMailer()
    return NullMailer()
