import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tactician.api import app, create_app
from tactician.db import connect as db_connect


class ApiAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        database = Path(self.temp_dir.name) / "api-test.sqlite"

        @contextmanager
        def test_connection():
            with db_connect(path=database) as connection:
                yield connection

        self.connection_patch = patch("tactician.api.connect", test_connection)
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        self.environment_patch = patch.dict(
            os.environ,
            {
                "TACTICIAN_API_TOKEN": "test-api-token",
                "TACTICIAN_ENV": "development",
                "TACTICIAN_DATABASE_URL": "",
            },
        )
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)

    def test_health_is_unauthenticated_and_does_not_disclose_database_details(self):
        with TestClient(app) as client:
            response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_retrieval_routes_reject_missing_and_invalid_tokens(self):
        requests = [
            ("GET", "/sources", None),
            ("POST", "/ask", {"question": "Dragon alternatives"}),
            ("POST", "/evidence/bundle", {"query": "Dragon alternatives"}),
        ]
        with TestClient(app) as client:
            for method, path, body in requests:
                with self.subTest(path=path, token="missing"):
                    response = client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["www-authenticate"], "Bearer")
                with self.subTest(path=path, token="invalid"):
                    response = client.request(
                        method,
                        path,
                        json=body,
                        headers={"Authorization": "Bearer wrong-token"},
                    )
                    self.assertEqual(response.status_code, 401)
                    self.assertNotIn("test-api-token", response.text)

    def test_valid_token_can_retrieve_evidence_bundle(self):
        with TestClient(app) as client:
            response = client.post(
                "/evidence/bundle",
                json={"query": "Dragon alternatives"},
                headers={"Authorization": "Bearer test-api-token"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer_status"], "insufficient_evidence")

    def test_openapi_describes_bearer_authentication(self):
        schema = app.openapi()

        self.assertEqual(
            schema["components"]["securitySchemes"]["BearerAuth"]["scheme"], "bearer"
        )
        self.assertEqual(
            schema["paths"]["/evidence/bundle"]["post"]["security"],
            [{"BearerAuth": []}],
        )

    def test_startup_requires_api_token(self):
        with patch.dict(os.environ, {"TACTICIAN_API_TOKEN": "", "TACTICIAN_ENV": "development"}):
            with self.assertRaisesRegex(RuntimeError, "TACTICIAN_API_TOKEN is required"):
                with TestClient(app):
                    pass

    def test_production_startup_refuses_missing_postgres_url(self):
        with patch.dict(
            os.environ,
            {
                "TACTICIAN_API_TOKEN": "test-api-token",
                "TACTICIAN_ENV": "production",
                "TACTICIAN_DATABASE_URL": "",
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "TACTICIAN_DATABASE_URL is required"):
                with TestClient(app):
                    pass

    def test_production_does_not_register_public_api_docs(self):
        with patch.dict(
            os.environ,
            {
                "TACTICIAN_ENV": "production",
                "TACTICIAN_API_TOKEN": "test-api-token",
                "TACTICIAN_DATABASE_URL": "",
            },
        ):
            production_app = create_app()

        paths = {route.path for route in production_app.routes}
        self.assertNotIn("/docs", paths)
        self.assertNotIn("/redoc", paths)
        self.assertNotIn("/openapi.json", paths)
        self.assertIn("/health", paths)
        with patch.dict(
            os.environ,
            {
                "TACTICIAN_ENV": "production",
                "TACTICIAN_API_TOKEN": "test-api-token",
                "TACTICIAN_DATABASE_URL": "",
            },
        ), patch("tactician.api.require_postgres_database_url"):
            with TestClient(production_app) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/docs").status_code, 404)
                self.assertEqual(client.get("/redoc").status_code, 404)
                self.assertEqual(client.get("/openapi.json").status_code, 404)


if __name__ == "__main__":
    unittest.main()
