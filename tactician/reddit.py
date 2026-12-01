import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import urlparse

import requests

from tactician.ingest import Document, EvidenceUnit, upsert_document, upsert_evidence_unit


REDDIT_BASE_URL = "https://www.reddit.com"
REDDIT_OAUTH_URL = "https://oauth.reddit.com"
DEFAULT_USER_AGENT = "Tactician/0.3 (TFT research; contact: github.com/ACassiusD)"
PATCH_PATTERN = re.compile(r"\b(?:patch\s*)?(\d{1,2}\.\d{1,2}[a-z]?)\b", re.IGNORECASE)


def iso_timestamp(value: int | float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def is_deleted(value: str | None) -> bool:
    return value in {"[deleted]", "[removed]"}


def normalize_thread_id(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("A Reddit thread URL or post ID is required")
    if value.startswith("t3_"):
        return value[3:]
    if "://" not in value:
        return value
    parts = [part for part in urlparse(value).path.split("/") if part]
    try:
        comments_index = parts.index("comments")
        return parts[comments_index + 1]
    except (ValueError, IndexError) as error:
        raise ValueError(f"Could not find a Reddit post ID in {value!r}") from error


def explicit_patch(post: dict) -> str | None:
    for value in (post.get("link_flair_text"), post.get("title")):
        match = PATCH_PATTERN.search(value or "")
        if match:
            return match.group(1).lower()
    return None


@dataclass
class RedditClient:
    user_agent: str = DEFAULT_USER_AGENT
    timeout: int = 30
    request_delay: float = 1.0
    max_retries: int = 2
    client_id: str | None = None
    client_secret: str | None = None

    def __post_init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": self.user_agent})
        self._last_request_at = 0.0
        self._oauth_enabled = bool(self.client_id and self.client_secret)
        if bool(self.client_id) != bool(self.client_secret):
            raise ValueError("REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET must be set together")

    def _authenticate(self):
        if not self._oauth_enabled or "Authorization" in self.session.headers:
            return
        response = self.session.post(
            f"{REDDIT_BASE_URL}/api/v1/access_token",
            auth=(self.client_id, self.client_secret),
            data={"grant_type": "client_credentials"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        token = response.json().get("access_token")
        if not token:
            raise RuntimeError("Reddit OAuth response did not include an access token")
        self.session.headers.update({"Authorization": f"bearer {token}"})

    def _get_json(self, path: str, params: dict | None = None):
        self._authenticate()
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self.request_delay:
            time.sleep(self.request_delay - elapsed)
        base_url = REDDIT_OAUTH_URL if self._oauth_enabled else REDDIT_BASE_URL
        if not self._oauth_enabled and not path.endswith(".json"):
            path = f"{path}.json"
        url = path if path.startswith("http") else f"{base_url}{path}"
        for attempt in range(self.max_retries + 1):
            response = self.session.get(url, params=params, timeout=self.timeout)
            self._last_request_at = time.monotonic()
            if response.status_code != 429:
                response.raise_for_status()
                return response.json()
            if attempt == self.max_retries:
                response.raise_for_status()
            retry_after = min(float(response.headers.get("Retry-After", "2")), 30.0)
            time.sleep(retry_after)
        raise RuntimeError("Reddit request retry loop ended unexpectedly")

    def recent_thread_ids(self, subreddit: str, limit: int) -> list[str]:
        payload = self._get_json(f"/r/{subreddit}/new", {"limit": limit, "raw_json": 1})
        return [
            child["data"]["id"]
            for child in payload.get("data", {}).get("children", [])
            if child.get("kind") == "t3" and child.get("data", {}).get("id")
        ]

    def thread(self, thread: str, comment_limit: int, depth: int):
        thread_id = normalize_thread_id(thread)
        return self._get_json(
            f"/comments/{thread_id}",
            {"limit": comment_limit, "depth": depth, "raw_json": 1, "sort": "confidence"},
        )


def _children(listing: dict | str | None) -> list[dict]:
    if not isinstance(listing, dict):
        return []
    return listing.get("data", {}).get("children", [])


def _walk_comments(children: list[dict]) -> Iterator[dict]:
    for child in children:
        if child.get("kind") != "t1":
            continue
        data = child.get("data", {})
        yield data
        yield from _walk_comments(_children(data.get("replies")))


def parse_thread(payload, fetched_at: str | None = None) -> tuple[Document, list[EvidenceUnit]]:
    if not isinstance(payload, list) or len(payload) < 2:
        raise ValueError("Reddit thread response must contain post and comment listings")
    posts = _children(payload[0])
    if not posts or posts[0].get("kind") != "t3":
        raise ValueError("Reddit thread response does not contain a root post")

    post = posts[0]["data"]
    post_id = post["id"]
    subreddit = post.get("subreddit") or "unknown"
    permalink = post.get("permalink") or f"/comments/{post_id}/"
    url = f"{REDDIT_BASE_URL}{permalink}"
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    title = post.get("title") or f"Reddit thread {post_id}"
    selftext = post.get("selftext") or ""
    root_text = title if not selftext else f"{title}\n\n{selftext}"
    post_deleted = is_deleted(post.get("selftext")) or post.get("author") == "[deleted]"
    document = Document(
        source_key=f"reddit:thread:{post_id}",
        source_type="reddit_thread",
        source_name=f"r/{subreddit}",
        title=title,
        body=selftext,
        url=url,
        region=None,
        patch=explicit_patch(post),
        published_at=iso_timestamp(post.get("created_utc")),
        fetched_at=fetched_at,
        metadata={
            "reddit_post_id": post_id,
            "subreddit": subreddit,
            "author": post.get("author"),
            "score": post.get("score"),
            "edited": bool(post.get("edited")),
            "deleted": post_deleted,
        },
    )
    root_id = f"t3_{post_id}"
    units = [
        EvidenceUnit(
            document_source_key=document.source_key,
            external_id=root_id,
            unit_type="thread",
            sequence=0,
            author=post.get("author"),
            text=root_text,
            direct_url=url,
            published_at=document.published_at,
            fetched_at=fetched_at,
            metadata={
                "reddit_post_id": post_id,
                "subreddit": subreddit,
                "title": title,
                "selftext": selftext,
                "score": post.get("score"),
                "depth": 0,
                "edited": bool(post.get("edited")),
                "deleted": post_deleted,
            },
        )
    ]

    seen_ids = {root_id}
    for sequence, comment in enumerate(_walk_comments(_children(payload[1])), start=1):
        comment_id = comment["id"]
        external_id = f"t1_{comment_id}"
        body = comment.get("body") or ""
        comment_permalink = comment.get("permalink") or permalink
        reddit_parent_id = comment.get("parent_id") or root_id
        parent_id = reddit_parent_id if reddit_parent_id in seen_ids else root_id
        units.append(
            EvidenceUnit(
                document_source_key=document.source_key,
                external_id=external_id,
                parent_external_id=parent_id,
                unit_type="comment",
                sequence=sequence,
                author=comment.get("author"),
                text=body,
                direct_url=f"{REDDIT_BASE_URL}{comment_permalink}",
                published_at=iso_timestamp(comment.get("created_utc")),
                fetched_at=fetched_at,
                metadata={
                    "reddit_comment_id": comment_id,
                    "reddit_parent_id": reddit_parent_id,
                    "parent_missing": parent_id != reddit_parent_id,
                    "subreddit": subreddit,
                    "score": comment.get("score"),
                    "depth": comment.get("depth"),
                    "edited": bool(comment.get("edited")),
                    "deleted": is_deleted(body) or comment.get("author") == "[deleted]",
                },
            )
        )
        seen_ids.add(external_id)
    return document, units


def ingest_thread(connection, payload, fetched_at: str | None = None) -> tuple[bool, int]:
    document, units = parse_thread(payload, fetched_at=fetched_at)
    document_changed = upsert_document(connection, document)
    unit_changes = sum(int(upsert_evidence_unit(connection, unit)) for unit in units)
    return document_changed, unit_changes


def collect_recent(
    connection,
    client: RedditClient,
    subreddit: str = "CompetitiveTFT",
    post_limit: int = 10,
    comment_limit: int = 200,
    depth: int = 8,
) -> dict:
    result = {
        "subreddit": subreddit,
        "threads_found": 0,
        "documents_changed": 0,
        "units_changed": 0,
        "errors": [],
    }
    try:
        thread_ids = client.recent_thread_ids(subreddit, post_limit)
    except (requests.RequestException, RuntimeError, ValueError) as error:
        result["errors"].append({"scope": "listing", "subreddit": subreddit, "error": str(error)})
        return result
    result["threads_found"] = len(thread_ids)
    for thread_id in thread_ids:
        try:
            document_changed, unit_changes = ingest_thread(
                connection, client.thread(thread_id, comment_limit, depth)
            )
            result["documents_changed"] += int(document_changed)
            result["units_changed"] += unit_changes
        except (requests.RequestException, RuntimeError, ValueError) as error:
            result["errors"].append(
                {"scope": "thread", "subreddit": subreddit, "thread_id": thread_id, "error": str(error)}
            )
    return result


def collect_subreddits(
    connection,
    client: RedditClient,
    subreddits: list[str] | tuple[str, ...],
    post_limit: int = 10,
    comment_limit: int = 200,
    depth: int = 8,
) -> dict:
    """Collect each configured subreddit while preserving per-source outcomes."""
    result = {
        "subreddits": {},
        "threads_found": 0,
        "documents_changed": 0,
        "units_changed": 0,
        "errors": [],
    }
    for subreddit in subreddits:
        subreddit_result = collect_recent(
            connection,
            client,
            subreddit=subreddit,
            post_limit=post_limit,
            comment_limit=comment_limit,
            depth=depth,
        )
        result["subreddits"][subreddit] = subreddit_result
        for field in ("threads_found", "documents_changed", "units_changed"):
            result[field] += subreddit_result[field]
        result["errors"].extend(subreddit_result["errors"])
    return result
