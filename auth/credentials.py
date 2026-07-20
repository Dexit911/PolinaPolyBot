from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path

from dotenv import load_dotenv

# Project root (the directory containing main.py/ui_main.py), not whatever
# the process's current working directory happens to be -- so .env always
# lands next to the app regardless of where it was launched from (an IDE
# run configuration, a shortcut, etc. can all set a different cwd).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


@dataclass(frozen=True, slots=True)
class ClientCredentials:
    private_key: str
    funder_address: str
    api_key: str
    api_secret: str
    api_passphrase: str


def save_credentials(
    credentials: ClientCredentials,
    env_path: str | Path = DEFAULT_ENV_PATH,
) -> Path:
    path = Path(env_path)

    content = "\n".join(
        [
            f"PRIVATE_KEY={json.dumps(credentials.private_key)}",
            f"FUNDER_ADDRESS={json.dumps(credentials.funder_address)}",
            f"API_KEY={json.dumps(credentials.api_key)}",
            f"API_SECRET={json.dumps(credentials.api_secret)}",
            f"API_PASSPHRASE={json.dumps(credentials.api_passphrase)}",
            "",
        ]
    )

    path.write_text(content, encoding="utf-8")

    try:
        path.chmod(0o600)
    except OSError:
        pass

    return path.resolve()


def load_credentials(env_path: str | Path = DEFAULT_ENV_PATH) -> ClientCredentials:
    path = Path(env_path)

    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file was not found: {path.resolve()}"
        )

    load_dotenv(dotenv_path=path, override=True)

    required_values = {
        "private_key": os.getenv("PRIVATE_KEY"),
        "funder_address": os.getenv("FUNDER_ADDRESS"),
        "api_key": os.getenv("API_KEY"),
        "api_secret": os.getenv("API_SECRET"),
        "api_passphrase": os.getenv("API_PASSPHRASE"),
    }

    missing = [
        name
        for name, value in required_values.items()
        if not value
    ]

    if missing:
        raise ValueError(
            f"Missing values in {path}: {', '.join(missing)}"
        )

    return ClientCredentials(
        private_key=required_values["private_key"],
        funder_address=required_values["funder_address"],
        api_key=required_values["api_key"],
        api_secret=required_values["api_secret"],
        api_passphrase=required_values["api_passphrase"],
    )