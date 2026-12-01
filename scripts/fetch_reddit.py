import argparse
import json
import os
import sys
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactician.db import connect, initialize, require_postgres_database_url  # noqa: E402
from tactician.reddit import RedditClient, collect_subreddits, ingest_thread  # noqa: E402


DEFAULT_SUBREDDITS = ("CompetitiveTFT", "TeamfightTactics")


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def arguments():
    parser = argparse.ArgumentParser(description="Ingest bounded TFT Reddit discussions")
    parser.add_argument("--thread", help="Reddit thread URL or post ID to ingest immediately")
    subreddit_group = parser.add_mutually_exclusive_group()
    subreddit_group.add_argument("--subreddit", help="Collect one subreddit (legacy-compatible path)")
    subreddit_group.add_argument("--subreddits", help="Comma-separated subreddits to collect")
    parser.add_argument("--post-limit", type=positive_int, default=int(os.getenv("REDDIT_POST_LIMIT", "10")))
    parser.add_argument(
        "--comment-limit", type=positive_int, default=int(os.getenv("REDDIT_COMMENT_LIMIT", "200"))
    )
    parser.add_argument("--depth", type=positive_int, default=int(os.getenv("REDDIT_COMMENT_DEPTH", "8")))
    parser.add_argument(
        "--require-postgres",
        action="store_true",
        help="Fail instead of falling back to SQLite; required for scheduled production ingestion",
    )
    return parser.parse_args()


def configured_subreddits(args) -> list[str]:
    configured = (
        args.subreddit
        or args.subreddits
        or os.getenv("REDDIT_SUBREDDITS")
        or os.getenv("REDDIT_SUBREDDIT")
        or ",".join(DEFAULT_SUBREDDITS)
    )
    subreddits = []
    seen = set()
    for value in configured.split(","):
        subreddit = value.strip().removeprefix("r/")
        key = subreddit.casefold()
        if subreddit and key not in seen:
            subreddits.append(subreddit)
            seen.add(key)
    if not subreddits:
        raise SystemExit("configuration error: at least one subreddit is required")
    return subreddits


def main():
    args = arguments()
    if args.require_postgres:
        try:
            require_postgres_database_url()
        except RuntimeError as error:
            raise SystemExit(f"configuration error: {error}") from error
    client = RedditClient(
        user_agent=os.getenv("REDDIT_USER_AGENT", RedditClient.user_agent),
        client_id=os.getenv("REDDIT_CLIENT_ID"),
        client_secret=os.getenv("REDDIT_CLIENT_SECRET"),
    )
    with connect() as connection:
        if args.require_postgres and not connection.is_postgres:
            raise RuntimeError("Production Reddit ingestion requires a Postgres connection")
        initialize(connection)
        if args.thread:
            try:
                changed, units = ingest_thread(
                    connection, client.thread(args.thread, args.comment_limit, args.depth)
                )
                result = {
                    "threads_found": 1,
                    "documents_changed": int(changed),
                    "units_changed": units,
                    "errors": [],
                }
            except (requests.RequestException, ValueError) as error:
                result = {
                    "threads_found": 0,
                    "documents_changed": 0,
                    "units_changed": 0,
                    "errors": [{"scope": "thread", "thread": args.thread, "error": str(error)}],
                }
        else:
            result = collect_subreddits(
                connection,
                client,
                subreddits=configured_subreddits(args),
                post_limit=args.post_limit,
                comment_limit=args.comment_limit,
                depth=args.depth,
            )
    print(json.dumps(result, indent=2))
    if result.get("errors"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
