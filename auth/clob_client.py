from __future__ import annotations

from pathlib import Path

from py_clob_client_v2 import ApiCreds, ClobClient

from auth.credentials import DEFAULT_ENV_PATH, ClientCredentials, load_credentials


HOST = "https://clob.polymarket.com"
CHAIN_ID = 137

# Change this to the correct type for your wallet.
SIGNATURE_TYPE = 3

def create_api_credentials(
    private_key: str,
) -> ApiCreds:
    temporary_client = ClobClient(
        host=HOST,
        chain_id=CHAIN_ID,
        key=private_key,
    )

    return temporary_client.create_or_derive_api_key()


def build_client(
    credentials: ClientCredentials,
) -> ClobClient:
    api_credentials = ApiCreds(
        api_key=credentials.api_key,
        api_secret=credentials.api_secret,
        api_passphrase=credentials.api_passphrase,
    )

    return ClobClient(
        host=HOST,
        chain_id=CHAIN_ID,
        key=credentials.private_key,
        creds=api_credentials,
        signature_type=SIGNATURE_TYPE,
        funder=credentials.funder_address,
    )


def load_client(
    env_path: str | Path = DEFAULT_ENV_PATH,
) -> ClobClient:
    credentials = load_credentials(env_path)
    return build_client(credentials)