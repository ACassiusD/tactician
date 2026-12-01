"""Keep the private GPT Action contract narrow and in sync with the live API."""

import json
import unittest
from pathlib import Path

from tactician.api import BundleRequest, app


SCHEMA_PATH = Path(__file__).parents[1] / "integrations/chatgpt_action.openapi.json"


class ChatGPTActionContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema_text = SCHEMA_PATH.read_text(encoding="utf-8")
        cls.schema = json.loads(cls.schema_text)

    def test_exposes_only_the_authenticated_bundle_operation(self):
        schema = self.schema
        self.assertEqual(schema["openapi"], "3.1.0")
        self.assertEqual(schema["servers"], [{"url": "https://tactician.example.com"}])
        self.assertEqual(set(schema["paths"]), {"/evidence/bundle"})
        self.assertEqual(set(schema["paths"]["/evidence/bundle"]), {"post"})
        operation = schema["paths"]["/evidence/bundle"]["post"]
        self.assertEqual(operation["security"], [{"BearerAuth": []}])
        self.assertEqual(
            schema["components"]["securitySchemes"]["BearerAuth"],
            {"type": "http", "scheme": "bearer"},
        )
        self.assertNotIn("Bearer ", self.schema_text)
        self.assertNotIn("TACTICIAN_DATABASE_URL", self.schema_text)

    def test_request_fields_and_limits_track_bundle_request(self):
        contract = self.schema["components"]["schemas"]["EvidenceBundleRequest"]
        live = app.openapi()["components"]["schemas"]["BundleRequest"]
        self.assertEqual(set(contract["properties"]), set(BundleRequest.model_fields))
        self.assertEqual(contract["required"], live["required"])
        self.assertFalse(contract["additionalProperties"])
        for name in ("query", "per_source_limit", "max_age_days", "source_types"):
            declared = contract["properties"][name]
            actual = live["properties"][name]
            actual = next((part for part in actual.get("anyOf", []) if part.get("type") != "null"), actual)
            for constraint in ("type", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum", "default"):
                if constraint in actual:
                    self.assertEqual(declared.get(constraint), actual[constraint], (name, constraint))
        self.assertEqual(contract["properties"]["since"]["format"], "date-time")

    def test_response_contract_keeps_full_evidence_items(self):
        operation = self.schema["paths"]["/evidence/bundle"]["post"]
        self.assertEqual(
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/EvidenceBundleRequest",
        )
        response = operation["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertTrue(response["additionalProperties"])
        self.assertTrue(response["properties"]["groups"]["items"]["additionalProperties"])
        self.assertTrue(response["properties"]["groups"]["items"]["properties"]["items"]["items"]["additionalProperties"])
        self.assertTrue({"query", "answer_status", "filters", "total_items", "groups"} <= set(response["properties"]))
        self.assertIn("source_coverage", response["required"])
        coverage = response["properties"]["source_coverage"]
        self.assertEqual(coverage["items"]["properties"]["status"]["enum"],
                         ["matched", "no_matches", "source_unavailable"])


if __name__ == "__main__":
    unittest.main()
