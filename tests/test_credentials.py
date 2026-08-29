"""Tests for auth/credentials.py: per-profile credential storage in .env.

All redirected to a tmp_path .env file, never the real one.
"""

from __future__ import annotations

import pytest

from auth.credentials import (
    ClientCredentials,
    list_profile_ids_with_credentials,
    load_credentials,
    save_credentials,
)


def _creds(suffix: str = "") -> ClientCredentials:
    return ClientCredentials(
        private_key=f"pk{suffix}",
        funder_address=f"0xFunder{suffix}",
        api_key=f"key{suffix}",
        api_secret=f"secret{suffix}",
        api_passphrase=f"pass{suffix}",
    )


def test_load_missing_file_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_credentials("main", tmp_path / "does_not_exist.env")


def test_save_then_load_round_trips(tmp_path):
    env_path = tmp_path / ".env"
    save_credentials(_creds("1"), "alice", env_path)

    loaded = load_credentials("alice", env_path)
    assert loaded == _creds("1")


def test_saving_a_second_profile_preserves_the_first(tmp_path):
    """The historical bug this guards against: save_credentials() used to
    overwrite the whole .env file, silently destroying every other
    wallet's saved secrets.
    """
    env_path = tmp_path / ".env"
    save_credentials(_creds("1"), "alice", env_path)
    save_credentials(_creds("2"), "bob", env_path)

    assert load_credentials("alice", env_path) == _creds("1")
    assert load_credentials("bob", env_path) == _creds("2")


def test_resaving_a_profile_updates_only_that_profile(tmp_path):
    env_path = tmp_path / ".env"
    save_credentials(_creds("1"), "alice", env_path)
    save_credentials(_creds("2"), "bob", env_path)
    save_credentials(_creds("3"), "alice", env_path)

    assert load_credentials("alice", env_path) == _creds("3")
    assert load_credentials("bob", env_path) == _creds("2")


def test_load_unknown_profile_raises_value_error(tmp_path):
    env_path = tmp_path / ".env"
    save_credentials(_creds("1"), "alice", env_path)

    with pytest.raises(ValueError, match="Missing credentials"):
        load_credentials("bob", env_path)


def test_main_profile_falls_back_to_legacy_unprefixed_keys(tmp_path):
    """An existing single-wallet .env (from before multi-wallet support)
    must keep working untouched for the "main" profile."""
    env_path = tmp_path / ".env"
    env_path.write_text(
        'PRIVATE_KEY="legacy-pk"\n'
        'FUNDER_ADDRESS="legacy-funder"\n'
        'API_KEY="legacy-key"\n'
        'API_SECRET="legacy-secret"\n'
        'API_PASSPHRASE="legacy-pass"\n',
        encoding="utf-8",
    )

    loaded = load_credentials("main", env_path)
    assert loaded.private_key == "legacy-pk"
    assert loaded.funder_address == "legacy-funder"


def test_legacy_fallback_does_not_apply_to_other_profiles(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text('PRIVATE_KEY="legacy-pk"\n', encoding="utf-8")

    with pytest.raises(ValueError):
        load_credentials("bob", env_path)


def test_list_profile_ids_with_credentials(tmp_path):
    env_path = tmp_path / ".env"
    save_credentials(_creds("1"), "alice", env_path)
    save_credentials(_creds("2"), "bob", env_path)

    assert list_profile_ids_with_credentials(env_path) == {"alice", "bob"}


def test_list_profile_ids_empty_when_no_file(tmp_path):
    assert list_profile_ids_with_credentials(tmp_path / "does_not_exist.env") == set()
