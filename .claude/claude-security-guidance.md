# Project security guidance (fractanomics-back)

- Treat user-supplied symbols, queries and URLs as untrusted: validate before building provider requests (SSRF) or storage keys (path traversal under `LocalFile*Store` and GCS prefixes).
- Authentication is session-based (Argon2id via `app/auth/security.py`, cookies, CSRF, password-reset tokens). Never log passwords, tokens, session ids or raw `X-Portfolio-Key` values; keep login timing equalized.
- Preserve GCS isolation: market data in `HISTORY_GCS_BUCKET`, auth data in the private `AUTH_GCS_BUCKET`, previews under `pr-previews/pr-N`.
- GitHub Actions: no `${{ inputs.* }}` or `${{ github.event.* }}` in `run:` blocks, least-privilege `permissions:`, `@v7` checkout/setup actions (SHA-256 repo).
- Secrets are referenced by name only (`CLAUDE_CODE_OAUTH_TOKEN`, `ORCHESTRATION_PAT`, Secret Manager `resend-api-key`, `auth-email-from`); never commit values.
