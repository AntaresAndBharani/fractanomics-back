from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.models import (
    IbkrAccountData,
    IbkrAccountSummary,
    IbkrSnapshotDocument,
)
from app.storage.ibkr_store import (
    IbkrConnectionRecord,
    IbkrCrypto,
    IbkrEncryptionError,
    IbkrEncryptionNotConfiguredError,
    LocalFileIbkrStore,
    mask_token_tail,
)


def test_ibkr_crypto_roundtrip_and_fail_closed() -> None:
    key = Fernet.generate_key().decode("ascii")
    crypto = IbkrCrypto(key)
    assert crypto.is_configured
    ct = crypto.encrypt("my-flex-token-1234")
    assert "my-flex-token-1234" not in ct
    assert crypto.decrypt(ct) == "my-flex-token-1234"
    assert mask_token_tail("my-flex-token-1234") == "••••1234"
    assert mask_token_tail("abc") == "••••"

    unconfigured = IbkrCrypto("")
    assert not unconfigured.is_configured
    with pytest.raises(IbkrEncryptionNotConfiguredError):
        unconfigured.encrypt("token")

    other = IbkrCrypto(Fernet.generate_key().decode("ascii"))
    with pytest.raises(IbkrEncryptionError):
        other.decrypt(ct)


def test_settings_ibkr_bucket_never_falls_back_to_history() -> None:
    settings = Settings(
        history_gcs_bucket="market-bucket",
        auth_gcs_bucket="",
    )
    assert settings.effective_ibkr_gcs_bucket == ""

    settings_with_auth = Settings(
        history_gcs_bucket="market-bucket",
        auth_gcs_bucket="private-auth-bucket",
    )
    assert settings_with_auth.effective_ibkr_gcs_bucket == "private-auth-bucket"


async def test_local_file_ibkr_store_roundtrip(tmp_path: Path) -> None:
    store = LocalFileIbkrStore(tmp_path, prefix="test")
    now = datetime.now(UTC)
    record = IbkrConnectionRecord(
        encrypted_token="enc-blob",
        token_hint="••••9999",
        query_id="1048291",
        created_at=now,
        updated_at=now,
    )
    await store.save_connection("u1", record)
    loaded = await store.get_connection("u1")
    assert loaded is not None
    assert loaded.query_id == "1048291"
    assert loaded.token_hint == "••••9999"

    snap = IbkrSnapshotDocument(
        synced_at=now.isoformat().replace("+00:00", "Z"),
        source="xml_upload",
        accounts=[
            IbkrAccountData(
                summary=IbkrAccountSummary(
                    account_id="U1234567",
                    base_currency="EUR",
                    nav_base=12345.67,
                )
            )
        ],
    )
    await store.save_snapshot("u1", snap)
    loaded_snap = await store.get_snapshot("u1")
    assert loaded_snap is not None
    assert loaded_snap.accounts[0].summary.nav_base == 12345.67

    await store.delete_connection("u1")
    assert await store.get_connection("u1") is None
    await store.delete_snapshot("u1")
    assert await store.get_snapshot("u1") is None
