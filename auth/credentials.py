from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from dotenv import dotenv_values

# The legacy single-wallet key names (no PROFILE_<ID>_ prefix) -- still
# read as a fallback for profile_id == "main" so an existing .env from
# before multi-wallet support keeps working untouched (see
# load_credentials below). Never written by save_credentials anymore.
_LEGACY_PROFILE_ID = "main"
_FIELD_SUFFIXES = (
    "PRIVATE_KEY",
    "FUNDER_ADDRESS",
    "API_KEY",
    "API_SECRET",
    "API_PASSPHRASE",
)


@dataclass(frozen=True, slots=True)
class ClientCredentials:
    private_key: str
    funder_address: str
    api_key: str
    api_secret: str
    api_passphrase: str


def _env_key(profile_id: str, suffix: str) -> str:
    return f"PROFILE_{profile_id.upper()}_{suffix}"


def _read_env_file_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def save_credentials(
    credentials: ClientCredentials,
    profile_id: str,
    env_path: str | Path = ".env",
) -> Path:
    """Write credentials.env_key=value for this profile only, preserving
    every other line in the file untouched (including every other
    wallet's own keys) -- a full-file overwrite here would silently
    destroy every other saved wallet's secrets.
    """
    path = Path(env_path)

    values = {
        _env_key(profile_id, "PRIVATE_KEY"): json.dumps(credentials.private_key),
        _env_key(profile_id, "FUNDER_ADDRESS"): json.dumps(credentials.funder_address),
        _env_key(profile_id, "API_KEY"): json.dumps(credentials.api_key),
        _env_key(profile_id, "API_SECRET"): json.dumps(credentials.api_secret),
        _env_key(profile_id, "API_PASSPHRASE"): json.dumps(credentials.api_passphrase),
    }

    existing_lines = _read_env_file_lines(path)
    remaining = dict(values)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp_path.replace(path)

    try:
        path.chmod(0o600)
    except OSError:
        pass

    return path.resolve()


def load_credentials(profile_id: str, env_path: str | Path = ".env") -> ClientCredentials:
    path = Path(env_path)

    if not path.exists():
        raise FileNotFoundError(f"Credentials file was not found: {path.resolve()}")

    # dotenv_values() parses the file into a plain dict without touching
    # os.environ -- load_dotenv() would instead merge into the process-wide
    # environment and never clear a key that's since been removed from the
    # file, so a later call could silently keep serving a stale value left
    # over from an earlier one.
    env = dotenv_values(path)

    values = {suffix: env.get(_env_key(profile_id, suffix)) for suffix in _FIELD_SUFFIXES}

    # An existing single-wallet .env predates the PROFILE_<ID>_ prefix --
    # fall back to the legacy unprefixed keys for the "main" profile only,
    # so migrating into profiles doesn't force a rewrite of a working .env.
    if profile_id == _LEGACY_PROFILE_ID and any(value is None for value in values.values()):
        legacy_values = {suffix: env.get(suffix) for suffix in _FIELD_SUFFIXES}
        values = {
            suffix: values[suffix] if values[suffix] is not None else legacy_values[suffix]
            for suffix in _FIELD_SUFFIXES
        }

    missing = [suffix for suffix in _FIELD_SUFFIXES if not values[suffix]]
    if missing:
        raise ValueError(
            f"Missing credentials for profile {profile_id!r} in {path}: {', '.join(missing)}"
        )

    return ClientCredentials(
        private_key=values["PRIVATE_KEY"],
        funder_address=values["FUNDER_ADDRESS"],
        api_key=values["API_KEY"],
        api_secret=values["API_SECRET"],
        api_passphrase=values["API_PASSPHRASE"],
    )


def list_profile_ids_with_credentials(env_path: str | Path = ".env") -> set[str]:
    """Which profile_ids have a full credential set saved in env_path --
    lets the Wallets tab / a --live preflight report exactly which wallet
    is missing creds instead of a generic failure. Does not validate the
    legacy unprefixed fallback for "main" -- callers that care should just
    try load_credentials("main", ...) directly.
    """
    path = Path(env_path)
    if not path.exists():
        return set()

    lines = _read_env_file_lines(path)

    found_keys_by_profile: dict[str, set[str]] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if not key.startswith("PROFILE_"):
            continue
        for suffix in _FIELD_SUFFIXES:
            if key.endswith(f"_{suffix}"):
                profile_id = key[len("PROFILE_") : -len(f"_{suffix}")].lower()
                found_keys_by_profile.setdefault(profile_id, set()).add(suffix)
                break

    return {
        profile_id
        for profile_id, suffixes in found_keys_by_profile.items()
        if suffixes == set(_FIELD_SUFFIXES)
    }
