"""Create local credentials for the Compose example."""

import argparse
import os
from pathlib import Path
import secrets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".env"))
    args = parser.parse_args()
    keys = ("MCP_TOKEN", "OPERATOR_PASSWORD", "SESSION_SECRET", "POSTGRES_PASSWORD")
    contents = "".join(f"{key}={secrets.token_urlsafe(40)}\n" for key in keys)
    try:
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        parser.error(
            f"{args.output} already exists. Reuse its credentials or choose another output path."
        )
    with os.fdopen(descriptor, "w") as output:
        output.write(contents)
    print(f"Created {args.output} with owner-only permissions.")


if __name__ == "__main__":
    main()
