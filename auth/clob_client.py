from __future__ import annotations

from py_clob_client_v2 import ApiCreds, ClobClient

from auth.credentials import ClientCredentials, load_credentials


HOST = "https://clob.polymarket.com"
CHAIN_ID = 137

# Values: 0=EOA, 1=Polymarket Proxy, 2=Polymarket Gnosis Safe,
# 3=smart-contract wallet/vault (POLY_1271). Default a newly-created
# wallet profile starts with -- each Profile can override its own via
# trading/profiles.py::Profile.signature_type, since different wallets
# (different people, different Polymarket account setups) can genuinely
# need different values. Getting this wrong for a given wallet shows up
# as spurious "insufficient balance" errors, because the client checks
# the wrong address.
DEFAULT_SIGNATURE_TYPE = 3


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
    *,
    signature_type: int = DEFAULT_SIGNATURE_TYPE,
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
        signature_type=signature_type,
        funder=credentials.funder_address,
    )


def load_client(
    profile_id: str,
    env_path: str = ".env",
    *,
    signature_type: int = DEFAULT_SIGNATURE_TYPE,
) -> ClobClient:
    credentials = load_credentials(profile_id, env_path)
    return build_client(credentials, signature_type=signature_type)
