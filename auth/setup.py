from auth.credentials import ClientCredentials, save_credentials
from auth.clob_client import build_client, create_api_credentials


def setup_client():
    funder_address = input("Funder address: ").strip()
    private_key = input("Private key: ").strip()

    if not private_key:
        raise ValueError("Private key cannot be empty")

    if not funder_address:
        raise ValueError("Funder address cannot be empty")

    api_credentials = create_api_credentials(private_key)

    credentials = ClientCredentials(
        private_key=private_key,
        funder_address=funder_address,
        api_key=api_credentials.api_key,
        api_secret=api_credentials.api_secret,
        api_passphrase=api_credentials.api_passphrase,
    )

    saved_path = save_credentials(credentials)

    client = build_client(credentials)

    print(f"Credentials saved to: {saved_path}")
    print("Authenticated ClobClient created successfully")

    return client


if __name__ == "__main__":
    setup_client()