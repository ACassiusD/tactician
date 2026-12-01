import argparse
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactician.db import connect, initialize, require_postgres_database_url  # noqa: E402
from tactician.coaching import ingest_exemplars, ingest_reasoning_clusters  # noqa: E402
from tactician.ingest import ingest_creator_transcripts, ingest_transcripts  # noqa: E402


def arguments():
    parser = argparse.ArgumentParser(description="Index cached transcript evidence")
    parser.add_argument(
        "--require-postgres",
        action="store_true",
        help="Fail instead of falling back to SQLite; required for scheduled production ingestion",
    )
    parser.add_argument(
        "--youtube-only",
        action="store_true",
        help="Index cached YouTube transcripts without expanding production scope to Twitch",
    )
    parser.add_argument(
        "--creator-only", action="store_true",
        help="Index only creator teaching transcripts, excluding Wasian VOD caches",
    )
    return parser.parse_args()


def main() -> None:
    args = arguments()
    if args.require_postgres:
        try:
            require_postgres_database_url()
        except RuntimeError as error:
            raise SystemExit(f"configuration error: {error}") from error
    with connect() as connection:
        if args.require_postgres and not connection.is_postgres:
            raise RuntimeError("Production transcript ingestion requires a Postgres connection")
        initialize(connection)
        if args.creator_only:
            found, changed = ingest_creator_transcripts(connection, ROOT)
        else:
            found, changed = ingest_transcripts(connection, ROOT, include_twitch=not args.youtube_only)
            creator_found, creator_changed = ingest_creator_transcripts(connection, ROOT)
            found += creator_found
            changed += creator_changed
        exemplar_found, exemplar_changed = ingest_exemplars(
            connection, ROOT / "data" / "coaching_exemplars.json"
        )
        cluster_found, cluster_members = ingest_reasoning_clusters(
            connection, ROOT / "data" / "reasoning_clusters.json"
        )
        changed += exemplar_changed
    print(
        f"Indexed {found} transcript files, {exemplar_found} coaching exemplars, and "
        f"{cluster_found} reasoning clusters ({changed} evidence/exemplar rows and "
        f"{cluster_members} cluster memberships added or updated)."
    )


if __name__ == "__main__":
    main()
