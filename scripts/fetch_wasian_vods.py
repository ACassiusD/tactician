import html
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import requests

CHANNEL_URL = os.getenv("WASIAN_CHANNEL_URL", "https://www.youtube.com/@WasianiversonVODs/videos")
MAX_VIDEOS = int(os.getenv("MAX_VIDEOS", "10"))
EXPLICIT_VIDEO_URL = os.getenv("VIDEO_URL", "").strip()
OUT = Path("data")
TRANSCRIPTS = OUT / "transcripts"
TMP = Path(".tmp_subs")
FREE_API = "https://api.freetranscriptapi.com/v1/transcript"


def run(cmd):
    return subprocess.run(cmd, text=True, capture_output=True)


def extract_video_id(url):
    """Extract a YouTube video ID without contacting YouTube."""
    patterns = [
        r"[?&]v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"youtube\.com/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    return None


def list_recent_videos():
    if EXPLICIT_VIDEO_URL:
        # Do NOT ask YouTube/yt-dlp for metadata here. GitHub-hosted runners are
        # frequently challenged by YouTube's bot check. The transcript API only
        # needs the ID, so extract it locally and go straight to the transcript.
        video_id = extract_video_id(EXPLICIT_VIDEO_URL)
        if not video_id:
            raise RuntimeError(f"Could not extract YouTube video ID from: {EXPLICIT_VIDEO_URL}")
        return [{"id": video_id, "title": video_id}]
    p = run(["yt-dlp", "--flat-playlist", "--playlist-end", str(MAX_VIDEOS), "--dump-single-json", CHANNEL_URL])
    if p.returncode != 0:
        raise RuntimeError(p.stderr)
    return json.loads(p.stdout).get("entries", [])


def valid_text(text):
    if not text:
        return False
    bad = [
        "You're calling this API at high volume",
        "stable transcript API",
        "sign in to confirm you’re not a bot",
    ]
    lower = text.lower()
    return len(text.split()) >= 200 and not any(x.lower() in lower for x in bad)


def fetch_free_api(video_id):
    try:
        r = requests.get(FREE_API, params={"video_url": video_id}, timeout=60)
        if r.status_code != 200:
            return None, f"FreeTranscriptAPI HTTP {r.status_code}: {r.text[:300]}"
        data = r.json()
        segments = data.get("transcript") or []
        if isinstance(segments, list):
            lines = []
            for seg in segments:
                if isinstance(seg, dict):
                    txt = (seg.get("text") or "").strip()
                    start = seg.get("start")
                    if txt:
                        if isinstance(start, (int, float)):
                            m, s = divmod(int(start), 60)
                            lines.append(f"[{m}:{s:02d}] {txt}")
                        else:
                            lines.append(txt)
            text = "\n".join(lines)
        else:
            text = str(segments)
        if valid_text(text):
            return text, None
        return None, "FreeTranscriptAPI returned no usable transcript"
    except Exception as e:
        return None, f"FreeTranscriptAPI error: {e}"


def clean_vtt(text):
    out = []
    last = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s == "WEBVTT" or "-->" in s or s.startswith(("Kind:", "Language:")) or s.isdigit():
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"&nbsp;", " ", html.unescape(s))
        s = re.sub(r"\s+", " ", s).strip()
        if s and s != last:
            out.append(s)
            last = s
    return "\n".join(out)


def fetch_ytdlp_captions(video_id):
    TMP.mkdir(exist_ok=True)
    base = TMP / video_id
    for f in TMP.glob(video_id + "*"):
        f.unlink()
    url = f"https://www.youtube.com/watch?v={video_id}"
    p = run([
        "yt-dlp", "--skip-download", "--write-subs", "--write-auto-subs",
        "--sub-langs", "en.*,en", "--sub-format", "vtt",
        "-o", str(base) + ".%(ext)s", url,
    ])
    files = sorted(TMP.glob(video_id + "*.vtt"))
    if not files:
        return None, (p.stderr or p.stdout)[-1000:]
    text = clean_vtt(files[0].read_text(encoding="utf-8", errors="ignore"))
    return (text, None) if valid_text(text) else (None, "yt-dlp caption track too short")


def valid_existing(path):
    if not path.exists():
        return False
    return valid_text(path.read_text(encoding="utf-8", errors="ignore"))


def main():
    OUT.mkdir(exist_ok=True)
    TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
    manifest = []
    available = []

    for entry in list_recent_videos():
        video_id = entry.get("id")
        if not video_id:
            continue
        title = entry.get("title") or video_id
        url = f"https://www.youtube.com/watch?v={video_id}"
        path = TRANSCRIPTS / f"{video_id}.md"
        error = None
        source = None

        if valid_existing(path):
            status = "cached"
            source = "cached"
        else:
            transcript, api_error = fetch_free_api(video_id)
            if transcript:
                source = "FreeTranscriptAPI"
            else:
                transcript, ytdlp_error = fetch_ytdlp_captions(video_id)
                source = "YouTube caption track via yt-dlp" if transcript else None
                error = f"{api_error}; yt-dlp: {ytdlp_error}"

            if transcript:
                header = (
                    f"# {title}\n\n- Video ID: `{video_id}`\n- URL: {url}\n"
                    f"- Source: {source}\n- Fetched: {datetime.now(timezone.utc).isoformat()}\n\n"
                )
                path.write_text(header + transcript + "\n", encoding="utf-8")
                status = "fetched"
            else:
                status = "unavailable"
                if path.exists():
                    path.unlink()

        if valid_existing(path):
            available.append((title, video_id, path))

        manifest.append({
            "id": video_id, "title": title, "url": url,
            "transcript_status": status, "source": source, "error": error,
            "path": str(path) if valid_existing(path) else None,
        })

    (OUT / "manifest.json").write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "channel": CHANNEL_URL,
        "videos": manifest,
    }, indent=2), encoding="utf-8")

    lines = [
        "# Latest Wasianiverson VOD transcripts", "",
        f"Updated: {datetime.now(timezone.utc).isoformat()}", "",
        "These files contain actual transcript/caption text. Use them for Wasian-specific claims; do not infer decisions from titles alone.", "",
    ]
    for title, video_id, path in available:
        lines.append(f"- **{title}** — `{video_id}` — `{path}`")
    (OUT / "latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
