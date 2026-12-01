"""Collect selected creator teaching transcripts; never ingest titles as evidence."""

import argparse
import html
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as clock_time, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tactician.creator_knowledge import educational_upload, temporal_scope  # noqa: E402

CONFIG = ROOT / "config" / "creator_sources.json"
OUTPUT = ROOT / "data" / "creator_transcripts"
MANIFEST = ROOT / "data" / "creator_manifest.json"
API = "https://api.freetranscriptapi.com/v1/transcript"
SUPADATA_API = "https://api.supadata.ai/v1/transcript"
NS = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
DEFAULT_CAPTION_GRACE_HOURS = 168


def recent_uploads(channel_id: str) -> list[dict]:
    try:
        response = requests.get(
            "https://www.youtube.com/feeds/videos.xml",
            params={"channel_id": channel_id}, timeout=30,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        feed_id = root.findtext("yt:channelId", namespaces=NS)
        channel_link = root.find("atom:link[@rel='alternate']", NS)
        # HappyKevin's live feed omits UC at feed level, but its channel link
        # and each video entry retain the canonical ID. Accept only that exact
        # discrepancy with corroborating feed identity; never rewrite the ID.
        shortened_feed_id = (
            feed_id == channel_id[2:]
            and root.findtext("atom:id", namespaces=NS) == f"yt:channel:{feed_id}"
            and channel_link is not None
            and channel_link.get("href") == f"https://www.youtube.com/channel/{channel_id}"
        )
        if feed_id != channel_id and not shortened_feed_id:
            raise ValueError(f"YouTube feed channel mismatch: {feed_id!r}")
        entries = root.findall("atom:entry", NS)
        if any(item.findtext("yt:channelId", namespaces=NS) != channel_id
               for item in entries):
            raise ValueError("YouTube feed entry channel mismatch")
        return [
            {"id": item.findtext("yt:videoId", namespaces=NS),
             "title": item.findtext("atom:title", default="", namespaces=NS),
             "published": item.findtext("atom:published", namespaces=NS)}
            for item in entries
        ]
    except (requests.RequestException, ET.ParseError):
        # Some valid channels return 404 for the public RSS endpoint.
        process = subprocess.run([
            sys.executable, "-m", "yt_dlp", "--flat-playlist", "--playlist-end", "15",
            "--dump-single-json", "--no-warnings",
            f"https://www.youtube.com/channel/{channel_id}/videos",
        ], capture_output=True, text=True, timeout=90, check=False)
        if process.returncode:
            raise RuntimeError(f"Channel discovery failed (yt-dlp exit {process.returncode})")
        payload = json.loads(process.stdout)
        if payload.get("channel_id") != channel_id and payload.get("id") != channel_id:
            raise ValueError("yt-dlp channel ID mismatch")
        return [{"id": item["id"], "title": item.get("title", ""),
                 "duration": item.get("duration")}
                for item in payload.get("entries", []) if item and item.get("id")]


def timestamp(seconds: float) -> str:
    value = int(seconds)
    hours, remainder = divmod(value, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"[{hours}:{minutes:02d}:{seconds:02d}]" if hours else f"[{minutes}:{seconds:02d}]"


def api_transcript(video_id: str) -> tuple[str | None, str]:
    try:
        response = requests.get(API, params={"video_url": video_id}, timeout=60)
        response.raise_for_status()
        payload = response.json()
        segments = payload.get("transcript") if isinstance(payload, dict) else None
        if not isinstance(segments, list):
            return None, "no_segments"
        lines = [f"{timestamp(segment['start'])} {segment['text'].strip()}"
                 for segment in segments if isinstance(segment, dict)
                 and isinstance(segment.get("start"), (int, float))
                 and isinstance(segment.get("text"), str) and segment["text"].strip()]
        result = "\n".join(lines)
        bad = ("you're calling this api at high volume", "stable transcript api",
               "sign in to confirm you")
        if len(result.split()) >= 100 and not any(marker in result.lower() for marker in bad):
            return result, "FreeTranscriptAPI"
        return None, "short_or_invalid_transcript"
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else "unknown"
        return None, f"http_{status}"
    except requests.Timeout:
        return None, "timeout"
    except requests.exceptions.ProxyError as error:
        status = "http_403" if "403" in str(error) else "connection_failed"
        return None, f"proxy_{status}"
    except requests.RequestException:
        return None, "request_error"
    except (ValueError, KeyError, TypeError):
        return None, "invalid_response"


def parse_vtt(text: str) -> str:
    """Retain cue starts and remove exact rolling-caption duplicates."""
    lines = []
    last = None
    cue_start = None
    for raw in text.splitlines():
        if "-->" in raw:
            start = raw.split("-->", 1)[0].strip().replace(",", ".")
            parts = start.split(":")
            try:
                seconds = float(parts[-1]) + 60 * int(parts[-2])
                if len(parts) == 3:
                    seconds += 3600 * int(parts[0])
                cue_start = timestamp(seconds)
            except (ValueError, IndexError):
                cue_start = None
            continue
        if not raw.strip() or raw.strip() == "WEBVTT" or raw.strip().isdigit():
            continue
        if raw.startswith(("Kind:", "Language:")):
            continue
        cleaned = re.sub(r"<[^>]+>", "", raw)
        cleaned = re.sub(r"\s+", " ", html.unescape(cleaned)).strip()
        if cue_start and cleaned and cleaned != last:
            lines.append(f"{cue_start} {cleaned}")
            last = cleaned
    return "\n".join(lines)


def caption_transcript(video_id: str) -> tuple[str | None, str]:
    with tempfile.TemporaryDirectory() as directory:
        output = str(Path(directory) / "captions.%(ext)s")
        try:
            process = subprocess.run([
                sys.executable, "-m", "yt_dlp", "--skip-download", "--write-subs",
                "--write-auto-subs", "--sub-langs", "en.*,en", "--sub-format", "vtt",
                "--no-warnings", "-o", output,
                f"https://www.youtube.com/watch?v={video_id}",
            ], capture_output=True, text=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            return None, "timeout"
        tracks = sorted(Path(directory).glob("*.vtt"))
        for track in tracks:
            content = parse_vtt(track.read_text(encoding="utf-8", errors="replace"))
            if len(content.split()) >= 100:
                return content, "YouTube caption track via yt-dlp"
        error = process.stderr.lower()
        if "tunnel connection failed" in error or "proxyerror" in error:
            code = "proxy_http_403" if "403" in error else "proxy_connection_failed"
        elif "429" in error or "too many requests" in error:
            code = "http_429"
        elif "sign in to confirm" in error or "bot" in error:
            code = "access_blocked"
        elif "video unavailable" in error or "private video" in error:
            code = "video_unavailable"
        elif process.returncode:
            code = f"extractor_exit_{process.returncode}"
        else:
            code = "no_valid_english_track" if tracks else "no_caption_track"
        return None, code


def supadata_transcript(video_id: str) -> tuple[str | None, str]:
    """Use only existing caption chunks; never generate synthetic evidence."""
    key = os.environ.get("SUPADATA_API_KEY", "").strip()
    if not key:
        return None, "not_configured"
    headers = {"x-api-key": key}
    try:
        response = requests.get(
            SUPADATA_API,
            params={"url": f"https://www.youtube.com/watch?v={video_id}",
                    "lang": "en", "text": "false", "mode": "native"},
            headers=headers, timeout=60,
        )
        if response.status_code == 202:
            initial = response.json()
            job_id = initial.get("jobId") if isinstance(initial, dict) else None
            if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", job_id):
                return None, "invalid_job_id"
            for _ in range(15):
                time.sleep(1)
                response = requests.get(f"{SUPADATA_API}/{job_id}", headers=headers, timeout=30)
                if response.status_code != 200:
                    break
                payload = response.json()
                if not isinstance(payload, dict):
                    return None, "invalid_response"
                if payload.get("status") == "completed":
                    break
                if payload.get("status") == "failed":
                    return None, "job_failed"
                if payload.get("status") not in {"queued", "active"}:
                    return None, "invalid_job_status"
            else:
                return None, "job_timeout"
        if response.status_code == 206:
            return None, "no_native_transcript"
        if response.status_code != 200:
            return None, f"http_{response.status_code}"
        payload = response.json()
        if not isinstance(payload, dict):
            return None, "invalid_response"
        if payload.get("lang") != "en" or not isinstance(payload.get("content"), list):
            return None, "non_english_or_unsegmented"
        lines = []
        for segment in payload["content"]:
            if not isinstance(segment, dict):
                return None, "invalid_segments"
            offset, raw = segment.get("offset"), segment.get("text")
            if (not isinstance(offset, (int, float)) or isinstance(offset, bool)
                    or offset < 0 or not isinstance(raw, str)):
                return None, "invalid_segments"
            if raw.strip():
                lines.append(f"{timestamp(offset / 1000)} {raw.strip()}")
        result = "\n".join(lines)
        if len(result.split()) < 100:
            return None, "short_or_empty_transcript"
        return result, "Supadata native YouTube captions"
    except requests.Timeout:
        return None, "timeout"
    except requests.RequestException:
        return None, "request_error"
    except (ValueError, TypeError):
        return None, "invalid_response"


def fetch_transcript(video_id: str) -> tuple[str | None, str, list[dict]]:
    transcript, source = api_transcript(video_id)
    if transcript:
        return transcript, source, []
    failures = [{"provider": "FreeTranscriptAPI", "code": source}]
    captions, caption_source = caption_transcript(video_id)
    if captions:
        return captions, caption_source, failures
    failures.append({"provider": "yt-dlp", "code": caption_source})
    fallback, fallback_source = supadata_transcript(video_id)
    if fallback:
        return fallback, fallback_source, failures
    failures.append({"provider": "Supadata", "code": fallback_source})
    return None, "; ".join(f"{item['provider']}:{item['code']}" for item in failures), failures


def duration_seconds(video: dict) -> int | float | None:
    """Keep source-provided duration as metadata, never infer it from captions."""
    raw = video.get("duration_seconds", video.get("duration"))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    return raw


def caption_grace_until(video: dict, hours: int) -> datetime | None:
    """Treat a date-only publication as ending at the next UTC midnight."""
    published = video.get("published")
    if published:
        try:
            start = datetime.fromisoformat(published.replace("Z", "+00:00"))
        except ValueError:
            return None
        if start.tzinfo is None:
            return None
    elif video.get("published_date"):
        try:
            start = datetime.combine(date.fromisoformat(video["published_date"])
                                     + timedelta(days=1), clock_time.min, tzinfo=timezone.utc)
        except ValueError:
            return None
    else:
        return None
    return start.astimezone(timezone.utc) + timedelta(hours=hours)


def collect(config_path: Path = CONFIG, output: Path = OUTPUT, manifest: Path = MANIFEST,
            max_new: int = 10, caption_grace_hours: int = DEFAULT_CAPTION_GRACE_HOURS,
            now: datetime | None = None) -> dict:
    if caption_grace_hours < 0:
        raise ValueError("caption_grace_hours must not be negative")
    as_of = now or datetime.now(timezone.utc)
    if as_of.tzinfo is None:
        raise ValueError("now must include a timezone")
    as_of = as_of.astimezone(timezone.utc)
    creators = json.loads(config_path.read_text(encoding="utf-8"))["creators"]
    output.mkdir(parents=True, exist_ok=True)
    statuses = []
    for creator in creators:
        channel_id = creator["channel_id"]
        if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
            raise ValueError(f"Invalid canonical channel ID: {channel_id}")
        curated = {video["id"]: dict(video) for video in creator["backfill"]}
        if creator["seed_video_id"] not in curated:
            raise ValueError("Seed video must be part of curated backfill")
        discovery_failure = None
        try:
            uploads = recent_uploads(channel_id)
        except (RuntimeError, ValueError) as error:
            # A blocked discovery endpoint must not prevent probes of curated
            # video IDs. Keep the sanitized failure alongside every affected
            # result rather than dropping the creator or aborting the cohort.
            uploads = []
            discovery_failure = str(error)
        for video in uploads[:max_new]:
            if video["id"] in curated:
                if video.get("published"):
                    curated[video["id"]]["published"] = video["published"]
                upload_duration = duration_seconds(video)
                if upload_duration is not None:
                    curated[video["id"]]["duration_seconds"] = upload_duration
            elif educational_upload(video["title"], video.get("duration")):
                curated[video["id"]] = video
        for video in curated.values():
            video_id = video["id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                raise ValueError(f"Invalid video ID: {video_id}")
            path = output / f"{video_id}.md"
            duration = duration_seconds(video)
            status_metadata = {"duration_seconds": duration} if duration is not None else {}
            if discovery_failure:
                status_metadata["channel_discovery_failure"] = discovery_failure
            if path.exists():
                cached = path.read_text(encoding="utf-8")
                if (len(cached.split()) >= 100 and
                        re.search(r"(?m)^\[(?:\d+:)?\d+:[0-5]\d\]\s+\S", cached)):
                    if (duration is not None and "- Duration Seconds:" not in cached
                            and "- Source Type: youtube_guide\n" in cached):
                        cached = cached.replace("- Source Type: youtube_guide\n",
                                                "- Source Type: youtube_guide\n"
                                                f"- Duration Seconds: {duration}\n", 1)
                        path.write_text(cached, encoding="utf-8")
                    statuses.append({"id": video_id, "status": "cached", **status_metadata,
                                     "path": str(path.relative_to(output.parent.parent))})
                    continue
            transcript, source, failures = fetch_transcript(video_id)
            if not transcript:
                grace_until = caption_grace_until(video, caption_grace_hours)
                pending = (caption_grace_hours > 0 and grace_until is not None
                           and as_of < grace_until)
                entry = {"id": video_id, "status": "pending" if pending else "unavailable",
                         **status_metadata, "reason": source, "provider_failures": failures}
                if pending:
                    entry["grace_until"] = grace_until.isoformat()
                    entry["retry_after"] = (as_of + timedelta(days=1)).isoformat()
                statuses.append(entry)
                continue
            scope = temporal_scope(video["title"], explicit_patch=video.get("patch"),
                                   explicit_set=video.get("set"),
                                   verified_evergreen=video.get("verified_evergreen", False))
            header = [f"# {video['title']}", "",
                      "- Source Type: youtube_guide", f"- Video ID: {video_id}",
                      f"- URL: https://www.youtube.com/watch?v={video_id}",
                      f"- Channel: {creator['channel_name']}", f"- Channel ID: {channel_id}",
                      f"- Channel URL: https://www.youtube.com/channel/{channel_id}",
                      f"- Transcript Source: {source}",
                      f"- Teaching Scope: {scope['teaching_scope']}",
                      f"- Scope Basis: {scope['scope_basis']}"]
            if duration is not None:
                header.append(f"- Duration Seconds: {duration}")
            if scope["patch"]:
                header.append(f"- Patch: {scope['patch']}")
            if scope["set"]:
                header.append(f"- Set: {scope['set']}")
            if video.get("published"):
                header.append(f"- Published: {video['published']}")
            if video.get("published_date"):
                header.append(f"- Published Date: {video['published_date']}")
            header.extend([f"- Fetched: {as_of.isoformat()}", "", transcript, ""])
            path.write_text("\n".join(header), encoding="utf-8")
            statuses.append({"id": video_id, "status": "fetched", **status_metadata,
                             "path": str(path.relative_to(output.parent.parent))})
    result = {"generated_at": as_of.isoformat(), "videos": statuses}
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-new", type=int, default=10)
    parser.add_argument("--caption-grace-hours", type=int, default=DEFAULT_CAPTION_GRACE_HOURS,
                        help="Mark recent caption failures pending for this many hours (default: 168)")
    parser.add_argument("--require-seed", action="store_true",
                        help="Fail visibly unless every configured seed has a cached transcript")
    args = parser.parse_args()
    if not 0 <= args.max_new <= 15:
        parser.error("--max-new must be between 0 and 15")
    if args.caption_grace_hours < 0:
        parser.error("--caption-grace-hours must not be negative")
    report = collect(max_new=args.max_new, caption_grace_hours=args.caption_grace_hours)
    print(json.dumps(report, indent=2))
    if args.require_seed:
        seeds = {creator["seed_video_id"] for creator in
                 json.loads(CONFIG.read_text(encoding="utf-8"))["creators"]}
        ready = {video["id"] for video in report["videos"]
                 if video["status"] in {"cached", "fetched"}}
        if not seeds.issubset(ready):
            raise SystemExit(f"Seed transcript unavailable: {', '.join(sorted(seeds - ready))}")
