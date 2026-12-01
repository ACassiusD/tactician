import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.fetch_creator_knowledge import (api_transcript, caption_grace_until,
                                             caption_transcript, collect, duration_seconds,
                                             fetch_transcript, parse_vtt, recent_uploads,
                                             supadata_transcript)
from tactician.bundle import evidence_bundle
from tactician.creator_knowledge import educational_upload, temporal_scope
from tactician.db import DatabaseConnection, initialize, wrap_sqlite
from tactician.ingest import (EvidenceUnit, ingest_creator_transcripts, ingest_transcripts,
                             parse_transcript, transcript_units, upsert_document,
                             upsert_evidence_unit)
from tactician.search import SearchFilters, search


class CreatorKnowledgeTests(unittest.TestCase):
    def test_config_tracks_curated_creator_seeds_and_publisher_identity(self):
        root = Path(__file__).parents[1]
        config = json.loads((root / "config" / "creator_sources.json").read_text(
            encoding="utf-8"))
        creators = {creator["channel_name"]: creator for creator in config["creators"]}

        self.assertEqual(creators["HappyKevin365"]["channel_id"],
                         "UCAyaMI2Plylzzt-zZs38uVQ")
        self.assertEqual(creators["HappyKevin365"]["seed_video_id"], "2NnbpOh10Aw")
        broseph = creators["BrosephTFT"]
        self.assertEqual(broseph["channel_id"], "UCgNDNmJ1sFl3pcahkC4imPA")
        self.assertEqual(broseph["seed_video_id"], "Yez0weG0vr4")
        self.assertIn("Yez0weG0vr4", {video["id"] for video in broseph["backfill"]})
        self.assertEqual(creators["Water Park Tactics"]["channel_id"],
                         "UCKmvup_u6I6rKYriOSQFMQw")
        self.assertEqual(creators["Learning TFT"]["channel_id"],
                         "UCav-U50WviNUEG99TqBLi6w")
        self.assertNotIn("Aesah", creators)
        self.assertEqual(creators["Upsetmax"]["channel_id"],
                         "UCVazGVxQ-VbtjqMXy7RII9Q")

        transcript = "[0:10] Review the decision before committing the board. " * 25
        with tempfile.TemporaryDirectory() as directory, \
             patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=[]), \
             patch("scripts.fetch_creator_knowledge.fetch_transcript",
                   return_value=(transcript, "captions", [])):
            temporary = Path(directory)
            report = collect(root / "config" / "creator_sources.json",
                             temporary / "creator_transcripts",
                             temporary / "creator_manifest.json")
        self.assertEqual({video["id"] for video in report["videos"]},
                         {"2NnbpOh10Aw", "4Na9RtNoC1Y", "SPI37-BK7LE",
                          "bvl3yLWAKA0", "Yez0weG0vr4", "QltTaxd63fw",
                          "uGKtf06iW9U", "UZbEMv3_SRM", "BBWJK1scC7M",
                          "otrzPxxnmxw", "-mn8z65_oe0"})
        self.assertTrue(all(video["status"] == "fetched" for video in report["videos"]))

    def test_schedule_requires_seed_and_postgres_after_cache_publish(self):
        root = Path(__file__).parents[1]
        workflow = (root / "examples/workflows/fetch-creator-knowledge.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", workflow)
        self.assertIn("python scripts/fetch_creator_knowledge.py --require-seed", workflow)
        self.assertIn("uses: actions/upload-artifact@v4", workflow)
        self.assertIn("name: creator-caption-status", workflow)
        self.assertIn("if: always()", workflow)
        self.assertIn("TACTICIAN_DATABASE_URL: ${{ secrets.TACTICIAN_DATABASE_URL }}", workflow)
        self.assertIn("python scripts/ingest_research.py --require-postgres --creator-only", workflow)
        self.assertLess(workflow.index("git checkout -B main origin/main"),
                        workflow.index("python scripts/fetch_creator_knowledge.py --require-seed"))
        self.assertLess(workflow.index("python scripts/fetch_creator_knowledge.py --require-seed"),
                        workflow.index("uses: actions/upload-artifact@v4"))
        self.assertLess(workflow.index("python scripts/publish_research_cache.py"),
                        workflow.index("python scripts/ingest_research.py --require-postgres --creator-only"))

    def test_conservative_selection_and_temporal_scope(self):
        self.assertTrue(educational_upload("TFT Opener Fundamentals Masterclass", 430))
        self.assertTrue(educational_upload("TFT Opener Fundamentals Masterclass", 5 * 3600))
        self.assertTrue(educational_upload("How to win games | Maximize Tempo and Econ"))
        self.assertFalse(educational_upload("Riot has a HUGE TFT Reddit Problem"))
        self.assertFalse(educational_upload("TFT item guide", 55))
        self.assertEqual(temporal_scope("Set 18 Data Explorer Masterclass")["teaching_scope"],
                         "set_specific_patch_unknown")
        self.assertEqual(temporal_scope("TFT Opener Fundamentals 18.2")["patch"], "18.2")
        self.assertEqual(temporal_scope("Tempo and Econ guide")["teaching_scope"], "patch_uncertain")
        self.assertEqual(temporal_scope("Tempo and Econ guide", verified_evergreen=True)["teaching_scope"],
                         "evergreen")
        self.assertEqual(temporal_scope("Set 18 guide", verified_evergreen=True)["teaching_scope"],
                         "set_specific_patch_unknown")

    def test_vtt_keeps_source_timestamps(self):
        vtt = "WEBVTT\n\n00:00:12.000 --> 00:00:15.000\nBuild your economy.\n\n"
        self.assertEqual(parse_vtt(vtt), "[0:12] Build your economy.")

    def test_provider_failures_are_classified_without_response_bodies(self):
        import requests

        response = requests.Response()
        response.status_code = 500
        response._content = b'{"error":"do not log provider response bodies"}'
        with patch("scripts.fetch_creator_knowledge.requests.get", return_value=response):
            self.assertEqual(api_transcript("2NnbpOh10Aw"), (None, "http_500"))
        with patch("scripts.fetch_creator_knowledge.requests.get",
                   side_effect=requests.exceptions.ProxyError(
                       "Tunnel connection failed: 403 Forbidden")):
            self.assertEqual(api_transcript("2NnbpOh10Aw"),
                             (None, "proxy_http_403"))
        with patch("scripts.fetch_creator_knowledge.subprocess.run", return_value=SimpleNamespace(
                returncode=1, stderr="ERROR: HTTP Error 429: Too Many Requests")):
            self.assertEqual(caption_transcript("2NnbpOh10Aw"), (None, "http_429"))
        with patch("scripts.fetch_creator_knowledge.subprocess.run", return_value=SimpleNamespace(
                returncode=1, stderr="ProxyError: Tunnel connection failed: 403 Forbidden")):
            self.assertEqual(caption_transcript("2NnbpOh10Aw"),
                             (None, "proxy_http_403"))
        with patch("scripts.fetch_creator_knowledge.subprocess.run", return_value=SimpleNamespace(
                returncode=0, stderr="")):
            self.assertEqual(caption_transcript("2NnbpOh10Aw"), (None, "no_caption_track"))
        with patch("scripts.fetch_creator_knowledge.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("yt_dlp", 120)):
            self.assertEqual(caption_transcript("2NnbpOh10Aw"), (None, "timeout"))

        def partial_download(args, **kwargs):
            output = args[args.index("-o") + 1]
            Path(output.replace("%(ext)s", "en-orig.vtt")).write_text(
                "WEBVTT\n\n00:00:12.000 --> 00:00:15.000\n" +
                "Keep a flexible item holder. " * 25 + "\n", encoding="utf-8")
            return SimpleNamespace(returncode=1, stderr="HTTP Error 429")

        with patch("scripts.fetch_creator_knowledge.subprocess.run", side_effect=partial_download):
            transcript, source = caption_transcript("2NnbpOh10Aw")
        self.assertTrue(transcript.startswith("[0:12] Keep a flexible item holder."))
        self.assertEqual(source, "YouTube caption track via yt-dlp")

    def test_supadata_native_fallback_preserves_offsets_and_rejects_plain_text(self):
        class Response:
            status_code = 200

            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        chunks = [{"offset": 12500, "duration": 1000,
                   "text": "Keep a flexible item holder. " * 25}]
        with patch.dict(os.environ, {"SUPADATA_API_KEY": "test-key"}), \
             patch("scripts.fetch_creator_knowledge.requests.get",
                   return_value=Response({"lang": "en", "content": chunks})) as get:
            transcript, source = supadata_transcript("2NnbpOh10Aw")
        self.assertTrue(transcript.startswith("[0:12] Keep a flexible item holder."))
        self.assertEqual(source, "Supadata native YouTube captions")
        self.assertEqual(get.call_args.kwargs["params"]["mode"], "native")
        self.assertEqual(get.call_args.kwargs["params"]["text"], "false")
        self.assertEqual(get.call_args.kwargs["headers"], {"x-api-key": "test-key"})
        with patch.dict(os.environ, {"SUPADATA_API_KEY": "test-key"}), \
             patch("scripts.fetch_creator_knowledge.requests.get",
                   return_value=Response({"lang": "en", "content": "title only"})):
            self.assertEqual(supadata_transcript("2NnbpOh10Aw"),
                             (None, "non_english_or_unsegmented"))
        with patch.dict(os.environ, {"SUPADATA_API_KEY": "test-key"}), \
             patch("scripts.fetch_creator_knowledge.requests.get",
                   return_value=Response({"lang": "fr", "content": chunks})):
            self.assertEqual(supadata_transcript("2NnbpOh10Aw"),
                             (None, "non_english_or_unsegmented"))
        empty_native = Response({"error": "transcript-unavailable"})
        empty_native.status_code = 206
        with patch.dict(os.environ, {"SUPADATA_API_KEY": "test-key"}), \
             patch("scripts.fetch_creator_knowledge.requests.get", return_value=empty_native):
            self.assertEqual(supadata_transcript("2NnbpOh10Aw"),
                             (None, "no_native_transcript"))

        queued = Response({"jobId": "123e4567-e89b-12d3-a456-426614174000"})
        queued.status_code = 202
        complete = Response({"status": "completed", "lang": "en", "content": chunks})
        with patch.dict(os.environ, {"SUPADATA_API_KEY": "test-key"}), \
             patch("scripts.fetch_creator_knowledge.requests.get",
                   side_effect=[queued, complete]) as get, \
             patch("scripts.fetch_creator_knowledge.time.sleep"):
            self.assertEqual(supadata_transcript("2NnbpOh10Aw")[1],
                             "Supadata native YouTube captions")
        self.assertEqual(get.call_count, 2)

    def test_transcript_chain_uses_native_fallback_or_reports_every_failure(self):
        text = "[0:12] Keep a flexible item holder. " * 25
        with patch("scripts.fetch_creator_knowledge.api_transcript", return_value=(None, "http_500")), \
             patch("scripts.fetch_creator_knowledge.caption_transcript",
                   return_value=(None, "access_blocked")), \
             patch("scripts.fetch_creator_knowledge.supadata_transcript",
                   return_value=(text, "Supadata native YouTube captions")):
            result = fetch_transcript("2NnbpOh10Aw")
        self.assertEqual(result[0], text)
        self.assertEqual(result[1], "Supadata native YouTube captions")
        self.assertEqual(result[2], [{"provider": "FreeTranscriptAPI", "code": "http_500"},
                                     {"provider": "yt-dlp", "code": "access_blocked"}])
        with patch("scripts.fetch_creator_knowledge.api_transcript", return_value=(None, "http_500")), \
             patch("scripts.fetch_creator_knowledge.caption_transcript",
                   return_value=(None, "access_blocked")), \
             patch("scripts.fetch_creator_knowledge.supadata_transcript",
                   return_value=(None, "not_configured")):
            failed = fetch_transcript("2NnbpOh10Aw")
        self.assertIsNone(failed[0])
        self.assertEqual([item["code"] for item in failed[2]],
                         ["http_500", "access_blocked", "not_configured"])

    def test_channel_feed_mismatch_refused(self):
        xml = b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"><yt:channelId>other</yt:channelId></feed>'
        class Response:
            content = xml
            def raise_for_status(self):
                return None
        with patch("scripts.fetch_creator_knowledge.requests.get", return_value=Response()):
            with self.assertRaisesRegex(ValueError, "channel mismatch"):
                recent_uploads("UCAyaMI2Plylzzt-zZs38uVQ")

    def test_happykevin_feed_short_id_requires_canonical_link_and_entry(self):
        channel_id = "UCAyaMI2Plylzzt-zZs38uVQ"
        # Exact feed/entry identity pattern observed in the failed production run.
        xml = (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
            '<id>yt:channel:AyaMI2Plylzzt-zZs38uVQ</id>'
            '<yt:channelId>AyaMI2Plylzzt-zZs38uVQ</yt:channelId>'
            '<link rel="self" href="http://www.youtube.com/feeds/videos.xml?'
            'channel_id=UCAyaMI2Plylzzt-zZs38uVQ"/>'
            '<link rel="alternate" href="https://www.youtube.com/channel/'
            'UCAyaMI2Plylzzt-zZs38uVQ"/>'
            '<entry><yt:videoId>PucAIPsZkyQ</yt:videoId>'
            '<yt:channelId>UCAyaMI2Plylzzt-zZs38uVQ</yt:channelId>'
            '<title>TFT Opener Fundamentals</title>'
            '<published>2026-09-26T18:46:14+00:00</published></entry></feed>'
        )

        class Response:
            def __init__(self, body):
                self.content = body.encode("utf-8")

            def raise_for_status(self):
                return None

        with patch("scripts.fetch_creator_knowledge.requests.get", return_value=Response(xml)) as get:
            self.assertEqual(recent_uploads(channel_id), [{
                "id": "PucAIPsZkyQ", "title": "TFT Opener Fundamentals",
                "published": "2026-09-26T18:46:14+00:00",
            }])
        self.assertEqual(get.call_args.kwargs["params"], {"channel_id": channel_id})

        for label, old, new in (
            ("wrong feed Atom ID", "yt:channel:AyaMI2Plylzzt-zZs38uVQ",
             "yt:channel:other"),
            ("wrong canonical channel link", "channel/UCAyaMI2Plylzzt-zZs38uVQ",
             "channel/UCother"),
            ("wrong entry channel", "<yt:channelId>UCAyaMI2Plylzzt-zZs38uVQ</yt:channelId>",
             "<yt:channelId>UCother</yt:channelId>"),
        ):
            with self.subTest(label=label):
                altered = xml.replace(old, new)
                self.assertNotEqual(altered, xml)
                with patch("scripts.fetch_creator_knowledge.requests.get",
                           return_value=Response(altered)):
                    with self.assertRaisesRegex(ValueError, "mismatch"):
                        recent_uploads(channel_id)

    def test_collection_filters_uploads_and_preserves_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sources.json"
            config.write_text(json.dumps({"creators": [{
                "channel_id": "UCAyaMI2Plylzzt-zZs38uVQ", "channel_name": "Teacher",
                "seed_video_id": "abcdefghijk",
                "backfill": [{"id": "abcdefghijk", "title": "Set 18 item guide",
                              "set": "18", "published_date": "2026-08-01"}],
            }]}), encoding="utf-8")
            uploads = [
                {"id": "lmnopqrstuv", "title": "TFT itemization masterclass"},
                {"id": "12345678901", "title": "TFT community drama"},
            ]
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=uploads), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript", side_effect=[
                     ("[0:10] Preserve flexible items on your carry. " * 25, "captions", []),
                     (None, "yt-dlp:http_429", [{"provider": "yt-dlp", "code": "http_429"}]),
                 ]):
                result = collect(config, root / "data" / "creator_transcripts",
                                 root / "data" / "creator_manifest.json")
            self.assertEqual({v["id"] for v in result["videos"]},
                             {"abcdefghijk", "lmnopqrstuv"})
            self.assertEqual(result["videos"][1]["status"], "unavailable")
            self.assertEqual(result["videos"][1]["provider_failures"],
                             [{"provider": "yt-dlp", "code": "http_429"}])
            self.assertFalse((root / "data" / "creator_transcripts" / "lmnopqrstuv.md").exists())
            self.assertIn("- Published Date: 2026-08-01", (root / "data" / "creator_transcripts"
                                                              / "abcdefghijk.md").read_text(encoding="utf-8"))

    def test_collection_continues_curated_probes_when_channel_discovery_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sources.json"
            config.write_text(json.dumps({"creators": [{
                "channel_id": "UCAyaMI2Plylzzt-zZs38uVQ", "channel_name": "Teacher",
                "seed_video_id": "abcdefghijk",
                "backfill": [{"id": "abcdefghijk", "title": "TFT economy guide"}],
            }]}), encoding="utf-8")
            failures = [{"provider": "yt-dlp", "code": "proxy_http_403"}]
            with patch("scripts.fetch_creator_knowledge.recent_uploads",
                       side_effect=RuntimeError("Channel discovery failed (yt-dlp exit 1)")), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript",
                       return_value=(None, "yt-dlp:proxy_http_403", failures)):
                result = collect(config, root / "transcripts", root / "manifest.json")
        self.assertEqual(result["videos"][0]["status"], "unavailable")
        self.assertEqual(result["videos"][0]["provider_failures"], failures)
        self.assertEqual(result["videos"][0]["channel_discovery_failure"],
                         "Channel discovery failed (yt-dlp exit 1)")

    def test_recent_long_video_retries_without_title_only_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sources.json"
            config.write_text(json.dumps({"creators": [{
                "channel_id": "UCAyaMI2Plylzzt-zZs38uVQ", "channel_name": "Teacher",
                "seed_video_id": "abcdefghijk",
                "backfill": [{"id": "abcdefghijk", "title": "Set 18 item guide",
                              "published_date": "2026-09-04"}],
            }]}), encoding="utf-8")
            output = root / "data" / "creator_transcripts"
            manifest = root / "data" / "creator_manifest.json"
            uploads = [{"id": "lmnopqrstuv", "title": "TFT opener fundamentals masterclass",
                        "published": "2026-09-26T12:00:00+00:00", "duration": 5 * 3600}]
            transcript = "[0:10] Preserve flexible items on your carry. " * 25
            failed = (None, "yt-dlp:no_caption_track",
                      [{"provider": "yt-dlp", "code": "no_caption_track"}])
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=uploads), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript",
                       side_effect=[(transcript, "captions", []), failed]) as fetch:
                first = collect(config, output, manifest,
                                now=datetime(2026, 9, 27, tzinfo=timezone.utc))
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(first["videos"][1]["status"], "pending")
            self.assertEqual(first["videos"][1]["duration_seconds"], 18000)
            self.assertEqual(first["videos"][1]["retry_after"], "2026-09-28T00:00:00+00:00")
            self.assertEqual(first["videos"][1]["grace_until"], "2026-10-03T12:00:00+00:00")
            self.assertFalse((output / "lmnopqrstuv.md").exists())
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=uploads), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript", return_value=failed) as fetch:
                second = collect(config, output, manifest,
                                 now=datetime(2026, 10, 4, tzinfo=timezone.utc))
            fetch.assert_called_once_with("lmnopqrstuv")
            self.assertEqual(second["videos"][1]["status"], "unavailable")
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=uploads), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript",
                       return_value=(transcript, "YouTube caption track via yt-dlp", [])):
                third = collect(config, output, manifest,
                                now=datetime(2026, 10, 5, tzinfo=timezone.utc))
            self.assertEqual(third["videos"][1]["status"], "fetched")
            document = parse_transcript(output / "lmnopqrstuv.md", root)
            self.assertEqual(document.metadata["duration_seconds"], 18000)
            self.assertEqual(document.published_at, "2026-09-26T12:00:00+00:00")
            self.assertTrue(document.body.startswith("[0:10]"))

    def test_duration_and_date_only_grace_keep_source_precision(self):
        self.assertEqual(duration_seconds({"duration": 2 * 3600}), 7200)
        self.assertIsNone(duration_seconds({"duration": True}))
        self.assertIsNone(duration_seconds({"duration": float("nan")}))
        self.assertEqual(caption_grace_until({"published_date": "2026-09-24"}, 168),
                         datetime(2026, 10, 2, tzinfo=timezone.utc))

    def test_existing_cached_transcript_gains_known_duration_without_refetch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sources.json"
            config.write_text(json.dumps({"creators": [{
                "channel_id": "UCAyaMI2Plylzzt-zZs38uVQ", "channel_name": "Teacher",
                "seed_video_id": "abcdefghijk",
                "backfill": [{"id": "abcdefghijk", "title": "TFT guide", "duration_seconds": 7200}],
            }]}), encoding="utf-8")
            output = root / "data" / "creator_transcripts"
            output.mkdir(parents=True)
            path = output / "abcdefghijk.md"
            path.write_text("# TFT guide\n- Source Type: youtube_guide\n"
                            "- Channel: Teacher\n- Channel ID: UCAyaMI2Plylzzt-zZs38uVQ\n"
                            "- Teaching Scope: patch_uncertain\n\n" +
                            "[0:10] Preserve flexible items on your carry. \n" * 25,
                            encoding="utf-8")
            original_body = parse_transcript(path, root).body
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=[]), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript") as fetch:
                result = collect(config, output, root / "data" / "creator_manifest.json")
            fetch.assert_not_called()
            self.assertEqual(result["videos"][0]["status"], "cached")
            self.assertEqual(parse_transcript(path, root).metadata["duration_seconds"], 7200)
            self.assertEqual(parse_transcript(path, root).body, original_body)

    def test_long_title_only_cache_does_not_satisfy_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "sources.json"
            config.write_text(json.dumps({"creators": [{
                "channel_id": "UCAyaMI2Plylzzt-zZs38uVQ", "channel_name": "Teacher",
                "seed_video_id": "2NnbpOh10Aw",
                "backfill": [{"id": "2NnbpOh10Aw", "title": "Guide"}],
            }]}), encoding="utf-8")
            output = root / "data" / "creator_transcripts"
            output.mkdir(parents=True)
            (output / "2NnbpOh10Aw.md").write_text(
                "# Guide\n- Source Type: youtube_guide\n- Channel: Teacher\n\n" +
                "title only " * 100, encoding="utf-8")
            with patch("scripts.fetch_creator_knowledge.recent_uploads", return_value=[]), \
                 patch("scripts.fetch_creator_knowledge.fetch_transcript", return_value=(
                     None, "all providers failed", [{"provider": "yt-dlp", "code": "no_caption_track"}])):
                report = collect(config, output, root / "data" / "creator_manifest.json")
            self.assertEqual(report["videos"][0]["status"], "unavailable")

    def test_guide_evidence_search_deep_links_and_wasian_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "data" / "creator_transcripts" / "abcdefghijk.md"
            path.parent.mkdir(parents=True)
            path.write_text(
                "# Set 18 Itemization Masterclass\n\n"
                "- Source Type: youtube_guide\n- Video ID: abcdefghijk\n"
                "- Channel: Teacher\n- Channel ID: UCAyaMI2Plylzzt-zZs38uVQ\n"
                "- Channel URL: https://www.youtube.com/channel/UCAyaMI2Plylzzt-zZs38uVQ\n"
                "- Transcript Source: captions\n- Teaching Scope: set_specific_patch_unknown\n"
                "- Set: 18\n- Published Date: 2026-09-04\n"
                "- Fetched: 2026-09-25T00:00:00+00:00\n\n"
                "[0:12] Preserve flexible items for your carry.\n"
                "[0:34] Scout the lobby before committing components.\n", encoding="utf-8")
            connection = wrap_sqlite(sqlite3.connect(":memory:"))
            self.addCleanup(connection.close)
            initialize(connection)
            self.assertEqual(ingest_creator_transcripts(connection, root), (1, 2))
            self.assertEqual(ingest_creator_transcripts(connection, root), (1, 0))
            self.assertEqual(ingest_transcripts(connection, root), (0, 0))
            result = search(connection, "flexible items", filters=SearchFilters(source_type="youtube_guide"))
            segment = result[0]
            self.assertEqual(segment["unit"]["direct_url"], "https://www.youtube.com/watch?v=abcdefghijk&t=12s")
            self.assertEqual(segment["document"]["metadata"]["teaching_scope"], "set_specific_patch_unknown")
            self.assertEqual(segment["document"]["title"], "Set 18 Itemization Masterclass")
            self.assertEqual(segment["context"]["parents"], [])
            self.assertEqual(search(connection, "Masterclass",
                                    filters=SearchFilters(source_type="youtube_guide")), [])
            self.assertEqual(evidence_bundle(connection, "Masterclass",
                                             source_types=["youtube_guide"])["total_items"], 0)
            bundle = evidence_bundle(connection, "flexible items", source_types=["youtube_guide"])
            self.assertEqual(bundle["groups"][0]["evidence_class"], "creator_teaching")
            self.assertEqual(bundle["groups"][0]["items"][0]["freshness"]["timestamp"], "2026-09-04")
            self.assertEqual(bundle["groups"][0]["items"][0]["freshness"]["timestamp_precision"], "date")
            self.assertEqual(parse_transcript(path, root).published_at, "2026-09-04")
            self.assertEqual(parse_transcript(path, root).metadata["publication_precision"], "date")
            self.assertEqual(evidence_bundle(
                connection, "flexible items", source_types=["youtube_guide"],
                since=datetime(2026, 9, 4, 12, tzinfo=timezone.utc))["total_items"], 1)
            self.assertEqual(evidence_bundle(
                connection, "flexible items", source_types=["youtube_guide"],
                since=datetime(2026, 9, 5, tzinfo=timezone.utc))["total_items"], 0)

    def test_reingest_detaches_legacy_title_parent_without_deleting_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "data" / "creator_transcripts" / "abcdefghijk.md"
            path.parent.mkdir(parents=True)
            path.write_text(
                "# Title Only Masterclass\n- Video ID: abcdefghijk\n"
                "- Channel: Teacher\n- Channel ID: UCAyaMI2Plylzzt-zZs38uVQ\n"
                "- Teaching Scope: patch_uncertain\n- Published Date: 2026-08-01\n\n"
                "[0:12] Discuss flexible items and item holders.\n", encoding="utf-8")
            connection = wrap_sqlite(sqlite3.connect(":memory:"))
            self.addCleanup(connection.close)
            initialize(connection)
            document = parse_transcript(path, root)
            upsert_document(connection, document)
            upsert_evidence_unit(connection, EvidenceUnit(
                document_source_key=document.source_key, external_id="video:title",
                text=document.title, unit_type="source_title"))
            upsert_evidence_unit(connection, EvidenceUnit(
                document_source_key=document.source_key,
                external_id=transcript_units(document)[0].external_id,
                parent_external_id="video:title", text="[0:12] Legacy transcript text."))
            self.assertEqual(ingest_creator_transcripts(connection, root)[0], 1)
            units = connection.execute(
                "SELECT external_id, parent_id FROM evidence_units ORDER BY external_id"
            ).fetchall()
            self.assertEqual(len(units), 1)
            self.assertIsNone(units[0]["parent_id"])
            self.assertEqual(search(connection, "Masterclass",
                                    filters=SearchFilters(source_type="youtube_guide")), [])
            self.assertEqual(len(search(connection, "flexible items",
                                        filters=SearchFilters(source_type="youtube_guide"))), 1)

    def test_guide_without_timestamp_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "data" / "creator_transcripts" / "abcdefghijk.md"
            path.parent.mkdir(parents=True)
            path.write_text("# Guide\n- Channel: Teacher\n- Channel ID: UC123\n"
                            "- Teaching Scope: patch_uncertain\n\nNo timestamp.\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "timestamped evidence"):
                parse_transcript(path, root)

    def test_postgres_date_only_freshness_query_keeps_day_precision(self):
        class EmptyCursor:
            def fetchall(self):
                return []

        class Raw:
            def __init__(self):
                self.calls = []

            def execute(self, sql, params=()):
                self.calls.append((sql, params))
                return EmptyCursor()

        raw = Raw()
        since = "2026-09-04T12:00:00+00:00"
        self.assertEqual(search(DatabaseConnection(raw, "postgres"), "flexible items", 3,
                                SearchFilters(source_type="youtube_guide", since=since,
                                              parse_since=True)), [])
        sql, params = raw.calls[0]
        self.assertIn("d.published_at::date >= (%s::timestamptz AT TIME ZONE 'UTC')::date", sql)
        self.assertEqual(params.count(since), 2)
