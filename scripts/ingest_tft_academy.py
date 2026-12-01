from pathlib import Path
import argparse
import json
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactician.db import connect, initialize, require_postgres_database_url  # noqa: E402
from tactician.tft_academy import ingest_tft_academy  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import a copied TFT Academy 0.9.20 SQLite timeline read-only."
    )
    parser.add_argument("source", type=Path, help="Path to a copy-safe tft-events.db")
    parser.add_argument("--db-path", type=Path, help="Local disposable Tactician SQLite target")
    parser.add_argument("--database-url", help="Durable Postgres target URL")
    args = parser.parse_args()

    source = args.source.resolve()
    if args.db_path and args.database_url:
        parser.error("--db-path and --database-url are mutually exclusive")
    if args.db_path and source == args.db_path.resolve():
        parser.error("source and destination databases must be different files")

    if args.db_path:
        # Explicit local mode must not be overridden by TACTICIAN_DATABASE_URL.
        target_url = ""
    else:
        target_url = require_postgres_database_url(args.database_url)

    with connect(path=args.db_path, url=target_url) as destination:
        initialize(destination)
        result = ingest_tft_academy(source, destination)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
