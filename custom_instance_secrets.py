"""Make the key pair for custom instance details, and decrypt what users submit.

Run this on your own machine, never on the server:

    uv run python custom_instance_secrets.py generate private.key
    uv run python custom_instance_secrets.py decrypt private.key

decrypt waits for the block from the custom instances admin page to be pasted in.
"""

# ruff: noqa: T201

import argparse
import base64
import json
import os
import sys
from pathlib import Path

from nacl.public import PrivateKey, SealedBox

# What each value is called in the instance's Infisical folder
SECRET_NAMES = {
    "bot_token": "BOT_TOKEN",
    "oauth_client_id": "OAUTH_DISCORD_CLIENT_ID",
    "oauth_client_secret": "OAUTH_DISCORD_CLIENT_SECRET",
}


def generate(key_file: Path) -> None:
    private_key = PrivateKey.generate()
    # Refuses to overwrite, as losing a key loses everything encrypted with it
    descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(bytes(private_key).hex())

    print(f"Private key saved to {key_file}. Back it up, and keep it off the server.")
    print(f"CUSTOM_INSTANCE_PUBLIC_KEY={bytes(private_key.public_key).hex()}")


def decrypt(key_file: Path) -> None:
    box = SealedBox(PrivateKey(bytes.fromhex(key_file.read_text().strip())))
    print("Paste the block, then press Ctrl+D (Ctrl+Z then Enter on Windows):")
    data = json.loads(sys.stdin.read())
    print(f"\n# Instance {data['id']}, {data['dashboard_subdomain']}.suggestions.bot")
    for column, name in SECRET_NAMES.items():
        print(f"{name}={box.decrypt(base64.b64decode(data[column])).decode()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["generate", "decrypt"])
    parser.add_argument("key_file", type=Path)
    args = parser.parse_args()
    if args.command == "generate":
        generate(args.key_file)

    else:
        decrypt(args.key_file)
