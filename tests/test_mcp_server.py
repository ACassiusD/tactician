"""Protocol-level regression coverage for the private Tactician MCP bridge."""

import json
import os
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mcp import Client

from tactician.api import BundleRequest
from tactician.bundle import evidence_bundle
from tactician.coaching import ingest_exemplars
from tactician.db import initialize, wrap_sqlite
from tactician.ingest import (Document, EvidenceUnit, ingest_creator_transcripts,
                              ingest_transcripts, transcript_units, upsert_document,
                              upsert_evidence_unit)
from tactician.mcp_server import app, lifespan, mcp
from tests.test_personal_timeline import add_match, add_observation
from tactician.tftable import ingest_surface


ROOT = Path(__file__).parents[1]
STAMP = "2026-09-23T12:00:00+00:00"


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.connection = wrap_sqlite(sqlite3.connect(":memory:", check_same_thread=False))
        initialize(self.connection)
        self.addCleanup(self.connection.close)

        reddit = Document(
            source_key="reddit:yunara", source_type="reddit_thread",
            source_name="r/CompetitiveTFT", title="Yunara Dragon discussion",
            body="Yunara Dragon alternatives", url="https://reddit.com/r/CompetitiveTFT/comments/yunara",
            published_at=STAMP, fetched_at=STAMP,
        )
        upsert_document(self.connection, reddit)
        for unit in (
            EvidenceUnit(reddit.source_key, "root", "Yunara Dragon alternatives", unit_type="thread",
                         direct_url=reddit.url, published_at=STAMP),
            EvidenceUnit(reddit.source_key, "reply:parent", "Yunara may be contested.",
                         unit_type="comment", parent_external_id="root", sequence=1,
                         direct_url=f"{reddit.url}/parent", published_at=STAMP),
            EvidenceUnit(reddit.source_key, "reply:child", "Dragon can be a Yunara pivot.",
                         unit_type="comment", parent_external_id="reply:parent", sequence=2,
                         direct_url=f"{reddit.url}/child", published_at=STAMP),
        ):
            upsert_evidence_unit(self.connection, unit)

        vod = Document(
            source_key="youtube_vod:dragon", source_type="youtube_vod",
            source_name="Expert", title="Dragon board", body="[12:34] Dragon is an alternative.",
            url="https://www.youtube.com/watch?v=dragon", player="Expert",
            patch="18.3", fetched_at=STAMP,
        )
        upsert_document(self.connection, vod)
        for unit in transcript_units(vod):
            upsert_evidence_unit(self.connection, unit)

        pages = json.loads((ROOT / "tests/fixtures/tftable_pages.json").read_text(encoding="utf-8"))
        ingest_surface(self.connection, "meta", pages["meta"], STAMP)
        add_match(self.connection)
        add_observation(self.connection, 1, observation={
            "family": "gold",
            "value": {
                "amount": 1,
                "PUUID": "mcp-private-puuid",
                "nested": [{
                    "recordingPath": "/home/private/recording.mp4",
                    "secretToken": "mcp-private-secret",
                    "action": "buy_xp",
                }],
            },
        })
        add_observation(self.connection, 2)
        self.connection.commit()

        @contextmanager
        def fixture_connection():
            yield self.connection

        connection_patch = patch("tactician.mcp_server.connect", fixture_connection)
        connection_patch.start()
        self.addCleanup(connection_patch.stop)
        environment_patch = patch.dict(os.environ, {"TACTICIAN_ENV": "development", "TACTICIAN_DATABASE_URL": ""})
        environment_patch.start()
        self.addCleanup(environment_patch.stop)

    async def test_advertises_read_only_private_tools_with_bounded_schemas(self):
        async with Client(mcp, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
        self.assertEqual([tool.name for tool in tools],
                         ["get_evidence_bundle", "get_personal_game_timeline"])
        tool = tools[0]
        self.assertTrue(tool.annotations.read_only_hint)
        self.assertFalse(tool.annotations.open_world_hint)
        self.assertFalse(tool.annotations.destructive_hint)
        self.assertIn("source_coverage", tool.description)
        self.assertIn("source_coverage", mcp.instructions)
        self.assertEqual(set(tool.input_schema["properties"]), set(BundleRequest.model_fields))
        self.assertEqual(tool.input_schema["required"], ["query"])
        for field in ("query", "source_types", "max_age_days", "per_source_limit"):
            mcp_field = tool.input_schema["properties"][field]
            if "anyOf" in mcp_field:
                mcp_field = next(part for part in mcp_field["anyOf"] if part.get("type") != "null")
            rest_field = BundleRequest.model_json_schema()["properties"][field]
            if "anyOf" in rest_field:
                rest_field = next(part for part in rest_field["anyOf"] if part.get("type") != "null")
            for bound in ("minLength", "maxLength", "maxItems", "minimum", "maximum"):
                self.assertEqual(mcp_field.get(bound), rest_field.get(bound), (field, bound))
        metadata = json.dumps(tool.model_dump(mode="json"))
        self.assertNotIn("TACTICIAN_DATABASE_URL", metadata)
        self.assertNotIn("TACTICIAN_API_TOKEN", metadata)
        self.assertNotIn("Authorization", metadata)
        timeline = tools[1]
        self.assertTrue(timeline.annotations.read_only_hint)
        self.assertFalse(timeline.annotations.destructive_hint)
        self.assertFalse(timeline.annotations.open_world_hint)
        self.assertEqual(timeline.input_schema["properties"]["limit"]["maximum"], 100)
        self.assertEqual(timeline.input_schema["properties"]["offset"]["maximum"], 100_000)

    async def test_personal_timeline_mcp_contract_and_privacy(self):
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool(
                "get_personal_game_timeline", {"limit": 1, "family": "gold"}
            )
            invalid = await client.call_tool("get_personal_game_timeline", {"limit": 101})
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "timeline_ready")
        self.assertEqual(result.structured_content["pagination"]["returned"], 1)
        self.assertTrue(result.structured_content["pagination"]["has_more"])
        serialized = json.dumps(result.structured_content)
        self.assertNotIn("private-puuid-hash", serialized)
        self.assertNotIn("C:/private/game.mp4", serialized)
        self.assertNotIn("postgresql://", serialized)
        self.assertNotIn("mcp-private-puuid", serialized)
        self.assertNotIn("/home/private/recording.mp4", serialized)
        self.assertNotIn("mcp-private-secret", serialized)
        self.assertIn("buy_xp", serialized)
        self.assertTrue(invalid.is_error)

    async def test_evidence_bundle_routes_latest_personal_game(self):
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool(
                "get_evidence_bundle", {"query": "personal-game latest"}
            )
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "timeline_ready")
        self.assertEqual(result.structured_content["selection"], "latest")
        self.assertEqual(result.structured_content["match"]["riot_match_id"], "NA1_1")

    async def test_evidence_bundle_routes_explicit_personal_match(self):
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool(
                "get_evidence_bundle", {"query": "personal-game game-1"}
            )
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "timeline_ready")
        self.assertEqual(result.structured_content["selection"], "specific")
        self.assertEqual(result.structured_content["match"]["source_game_id"], "game-1")

    async def test_evidence_bundle_personal_game_reports_no_matches(self):
        self.connection.execute("DELETE FROM personal_observations")
        self.connection.execute("DELETE FROM personal_raw_events")
        self.connection.execute("DELETE FROM personal_matches")
        self.connection.commit()
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool(
                "get_evidence_bundle", {"query": "personal-game latest"}
            )
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content["status"], "no_personal_matches")
        self.assertIsNone(result.structured_content["match"])

    async def test_evidence_bundle_personal_game_uses_dedicated_privacy_projection(self):
        async with Client(mcp, raise_exceptions=True) as client:
            bridge = await client.call_tool(
                "get_evidence_bundle", {"query": "personal-game NA1_1"}
            )
            dedicated = await client.call_tool(
                "get_personal_game_timeline", {"match_id": "NA1_1"}
            )
        self.assertEqual(bridge.structured_content, dedicated.structured_content)
        self.assertEqual(bridge.structured_content["status"], "timeline_ready")
        self.assertIn("buy_xp", json.dumps(bridge.structured_content))
        serialized = json.dumps(bridge.structured_content)
        for private_value in (
            "mcp-private-puuid", "/home/private/recording.mp4", "mcp-private-secret"
        ):
            self.assertNotIn(private_value, serialized)

    async def test_non_command_personal_game_text_remains_an_evidence_query(self):
        arguments = {"query": "personal-game latest strategy"}
        expected = evidence_bundle(self.connection, **arguments)
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool("get_evidence_bundle", arguments)
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, expected)
        self.assertIn("answer_status", result.structured_content)

    async def test_yunara_nested_context_and_direct_bundle_are_identical(self):
        arguments = {"query": "Yunara", "source_types": ["reddit_thread"], "per_source_limit": 4}
        expected = evidence_bundle(self.connection, **arguments)
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool("get_evidence_bundle", arguments)
            child_result = await client.call_tool(
                "get_evidence_bundle", {"query": "pivot", "source_types": ["reddit_thread"]}
            )
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, expected)
        self.assertEqual(json.loads(result.content[0].text), expected)
        self.assertEqual(expected["answer_status"], "evidence_ready")
        items = child_result.structured_content["groups"][0]["items"]
        child = next(item for item in items if item["unit"]["external_id"] == "reply:child")
        self.assertEqual(
            [parent["external_id"] for parent in child["context"]["parents"]],
            ["root", "reply:parent"],
        )
        self.assertTrue(child["direct_url"].endswith("/child"))
        self.assertIn("freshness", child)

    async def test_vod_and_tftable_raw_context_survive_serialization(self):
        arguments = {"query": "Dragon", "per_source_limit": 3}
        expected = evidence_bundle(self.connection, **arguments)
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool("get_evidence_bundle", arguments)
        self.assertEqual(result.structured_content, expected)
        groups = {group["source_type"]: group["items"] for group in result.structured_content["groups"]}
        self.assertIn("t=754s", groups["youtube_vod"][0]["direct_url"])
        metric = groups["tftable_stats"][0]
        self.assertIn("raw_record", metric["unit"]["metadata"])
        self.assertIn("observation_context", metric["unit"]["metadata"])
        self.assertIn("freshness", metric)

    async def test_empty_and_invalid_inputs_fail_or_report_cleanly(self):
        async with Client(mcp, raise_exceptions=True) as client:
            empty = await client.call_tool("get_evidence_bundle", {"query": "NotARealTrait"})
            short = await client.call_tool("get_evidence_bundle", {"query": "X"})
            limit = await client.call_tool("get_evidence_bundle", {"query": "Yunara", "per_source_limit": 11})
            naive = await client.call_tool("get_evidence_bundle", {"query": "Yunara", "since": "2026-09-23T00:00:00"})
        self.assertFalse(empty.is_error)
        self.assertEqual(empty.structured_content["answer_status"], "insufficient_evidence")
        self.assertEqual(empty.structured_content["total_items"], 0)
        self.assertTrue(short.is_error)
        self.assertTrue(limit.is_error)
        self.assertTrue(naive.is_error)
        self.assertIn("timezone", naive.content[0].text)

    async def test_requested_source_coverage_survives_mcp_serialization(self):
        arguments = {
            "query": "Yunara",
            "source_types": ["reddit_thread", "youtube_vod", "tftable_stats", "discord"],
        }
        expected = evidence_bundle(self.connection, **arguments)
        async with Client(mcp, raise_exceptions=True) as client:
            result = await client.call_tool("get_evidence_bundle", arguments)
        self.assertEqual(result.structured_content, expected)
        self.assertEqual(result.structured_content["source_coverage"], [
            {"source_type": "reddit_thread", "status": "matched"},
            {"source_type": "youtube_vod", "status": "no_matches"},
            {"source_type": "tftable_stats", "status": "no_matches"},
            {"source_type": "discord", "status": "source_unavailable"},
        ])
        self.assertEqual([group["source_type"] for group in result.structured_content["groups"]],
                         ["reddit_thread"])

    async def test_coaching_exemplars_survive_mcp_serialization_without_new_tool(self):
        ingest_transcripts(self.connection, ROOT, include_twitch=False)
        ingest_creator_transcripts(self.connection, ROOT)
        ingest_exemplars(self.connection, ROOT / "data" / "coaching_exemplars.json")
        self.connection.commit()
        arguments = {
            "query": "item slam components",
            "source_types": ["coaching_exemplar"],
            "per_source_limit": 10,
        }
        async with Client(mcp, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("get_evidence_bundle", arguments)
        self.assertEqual([tool.name for tool in tools],
                         ["get_evidence_bundle", "get_personal_game_timeline"])
        self.assertFalse(result.is_error)
        self.assertEqual(result.structured_content, evidence_bundle(self.connection, **arguments))
        items = result.structured_content["groups"][0]["items"]
        self.assertGreaterEqual(len({item["creator"] for item in items}), 2)
        self.assertTrue(all(item["content_kind"] == "source_derived_exemplar"
                            for item in items))
        self.assertTrue(all("t=" in item["direct_url"] for item in items))

    def test_http_routes_are_local_mcp_and_minimal_health_only(self):
        self.assertEqual({route.path for route in app.routes}, {"/mcp", "/health"})
        with TestClient(app, base_url="http://127.0.0.1:8001") as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok"})
            self.assertEqual(client.get("/docs").status_code, 404)
            self.assertEqual(client.get("/openapi.json").status_code, 404)
            headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

            def rpc(method, params=None):
                response = client.post(
                    "/mcp", headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                )
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["result"]

            initialized = rpc("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "Tactician tests", "version": "1"},
            })
            self.assertEqual(initialized["serverInfo"]["name"], "Tactician Evidence")
            self.assertEqual(
                [tool["name"] for tool in rpc("tools/list")["tools"]],
                ["get_evidence_bundle", "get_personal_game_timeline"],
            )
            result = rpc("tools/call", {
                "name": "get_evidence_bundle", "arguments": {
                    "query": "Yunara",
                    "source_types": ["reddit_thread", "youtube_vod", "tftable_stats", "discord"],
                },
            })
            self.assertFalse(result["isError"])
            self.assertEqual(result["structuredContent"]["query"], "Yunara")
            self.assertGreater(result["structuredContent"]["total_items"], 0)
            self.assertEqual(
                [entry["status"] for entry in result["structuredContent"]["source_coverage"]],
                ["matched", "no_matches", "no_matches", "source_unavailable"],
            )

    async def test_mcp_production_startup_refuses_sqlite_fallback(self):
        with patch.dict(os.environ, {"TACTICIAN_ENV": "production", "TACTICIAN_DATABASE_URL": ""}):
            with self.assertRaisesRegex(RuntimeError, "TACTICIAN_DATABASE_URL is required"):
                async with lifespan(mcp):
                    pass

    def test_compose_never_publishes_mcp_on_a_public_interface(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        mcp_service = compose.split("  tactician-mcp:", 1)[1]
        self.assertIn('"127.0.0.1:8001:8001"', mcp_service)
        self.assertIn(".env.mcp.production", mcp_service)
        self.assertNotIn("TACTICIAN_API_TOKEN", mcp_service)
        self.assertNotIn("tunnel_id", mcp_service)


if __name__ == "__main__":
    unittest.main()
