import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactician.db import connect, initialize, require_postgres_database_url
from tactician.tftable import SURFACES, TFTableClient, collect


def main():
    parser = argparse.ArgumentParser(description="Collect TFTable public statistical evidence")
    parser.add_argument("--surface", action="append", choices=SURFACES,
                        help="Collect selected surfaces; defaults to all four")
    parser.add_argument("--require-postgres", action="store_true",
                        help="Require the production database URL; refuse SQLite fallback")
    args = parser.parse_args()
    if args.require_postgres:
        try:
            require_postgres_database_url()
        except RuntimeError as error:
            raise SystemExit(f"configuration error: {error}") from error
    try:
        client = TFTableClient(
            permission_granted=os.getenv("TFTABLE_PERMISSION_GRANTED") == "true"
        )
    except RuntimeError as error:
        raise SystemExit(f"configuration error: {error}") from error
    try:
        with connect() as connection:
            if args.require_postgres and not connection.is_postgres:
                raise RuntimeError("Production TFTable ingestion requires Postgres")
            initialize(connection)
            result = collect(connection, client.fetch, args.surface or SURFACES)
    finally:
        client.close()
    print(json.dumps(result, indent=2))
    if result["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
