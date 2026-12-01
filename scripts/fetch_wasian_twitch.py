import html
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

TWITCH_URL = os.getenv("WASIAN_TWITCH_URL", "https://www.twitch.tv/wasianiverson/videos?filter=archives&sort=time")
MAX_TWITCH_VODS = int(os.getenv("MAX_TWITCH_VODS", "6"))
OUT = Path("data")
TRANSCRIPTS = OUT / "twitch_transcripts"
TMP = Path(".tmp_twitch_subs")


def run(cmd):
    return subprocess.run(cmd, text=True, capture_output=True)


def clean_vtt(text):
    out = []
    last = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s == "WEBVTT" or "-->" in s or s.startswith(("Kind:", "Language:")) or s.isdigit():
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = html.unescape(s)
        s = re.sub(r"\s+", " ", s).strip()
        if s and s != last:
            out.append(s)
            last = s
    return "\n".join(out)


def valid_text(text):
    return bool(text and len(text.split()) >= 200)


def list_vods():
    p = run([
        "yt-dlp", "--flat-playlist", "--playlist-end", str(MAX_TWITCH_VODS),
        "--dump-single-json", TWITCH_URL,
    ])
    if p.returncode != 0:
        return [], (p.stderr or p.stdout)[-2000:]
    try:
        return json.loads(p.stdout).get("entries", []), None
    except Exception as e:
        return [], f"failed to parse Twitch playlist: {e}"


def fetch_caption_track(vod_id, url):
    TMP.mkdir(exist_ok=True)
    prefix = f"twitch_{vod_id}"
    for f in TMP.glob(prefix + "*"):
        f.unlink()

    # Twitch's extractor may expose chat replay as 'rechat'. We explicitly reject
    # that and only keep real caption/subtitle tracks if Twitch exposes one.
    p = run([
        "yt-dlp", "--skip-download", "--write-subs", "--write-auto-subs",
        "--sub-langs", "all", "--sub-format", "vtt",
        "-o", str(TMP / prefix) + ".%(ext)s", url,
    ])

    files = [f for f in TMP.glob(prefix + "*") if f.suffix.lower() == ".vtt" and "rechat" not in f.name.lower()]
    for f in sorted(files):
        text = clean_vtt(f.read_text(encoding="utf-8", errors="ignore"))
        if valid_text(text):
            return text, f.name, None

    return None, None, (p.stderr or p.stdout)[-2000:]


def main():
    OUT.mkdir(exist_ok=True)
    TRANSCRIPTS.mkdir(parents=True, exist_ok=True)

    entries, listing_error = list_vods()
    results = []
    available = []

    for entry in entries:
        raw_id = entry.get("id")
        if not raw_id:
            continue
        vod_id = str(raw_id).lstrip("v")
        title = entry.get("title") or f"Twitch VOD {vod_id}"
        url = entry.get("url") or entry.get("webpage_url") or f"https://www.twitch.tv/videos/{vod_id}"
        if not str(url).startswith("http"):
            url = f"https://www.twitch.tv/videos/{vod_id}"
        path = TRANSCRIPTS / f"{vod_id}.md"

        if path.exists() and valid_text(path.read_text(encoding="utf-8", errors="ignore")):
            status = "cached"
            error = None
            source = "cached"
        else:
            text, source_file, error = fetch_caption_track(vod_id, url)
            if text:
                source = f"Twitch caption track ({source_file})"
                header = (
                    f"# {title}\n\n- Twitch VOD ID: `{vod_id}`\n- URL: {url}\n"
                    f"- Source: {source}\n- Fetched: {datetime.now(timezone.utc).isoformat()}\n\n"
                )
                path.write_text(header + text + "\n", encoding="utf-8")
                status = "fetched"
            else:
                source = None
                status = "no_caption_track"
                if path.exists():
                    path.unlink()

        if path.exists():
            available.append((title, vod_id, path))

        results.append({
            "id": vod_id,
            "title": title,
            "url": url,
            "transcript_status": status,
            "source": source,
            "error": error,
            "path": str(path) if path.exists() else None,
        })

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "channel": TWITCH_URL,
        "listing_error": listing_error,
        "videos": results,
    }
    (OUT / "twitch_manifest.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines = [
        "# Latest Wasianiverson Twitch caption transcripts", "",
        f"Updated: {datetime.now(timezone.utc).isoformat()}", "",
        "Only actual Twitch caption tracks are accepted. Chat replay/rechat is excluded.", "",
    ]
    for title, vod_id, path in available:
        lines.append(f"- **{title}** — `{vod_id}` — `{path}`")
    (OUT / "twitch_latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
