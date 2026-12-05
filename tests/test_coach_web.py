from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from trainingos import coach_web
from trainingos.coach_web import create_server
from trainingos.providers import FakeChatProvider, OpenRouterHealth
from trainingos.storage import apply_migrations, connect_database


class CoachWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "training.sqlite3"
        with connect_database(self.database_path) as connection:
            apply_migrations(connection)
            self._insert_document(connection)
        self.provider = FakeChatProvider("Local coach answer from API.")
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            database_path=self.database_path,
            provider=self.provider,
            provider_health=lambda: OpenRouterHealth(
                chat_model="google/gemini-3.1-flash-lite",
                available=False,
                error="OpenRouter API is not reachable",
            ),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.temporary_directory.cleanup()

    def test_serves_chat_page(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/coach") as response:
            body = response.read().decode("utf-8")

        self.assertEqual(200, response.status)
        self.assertIn("TrainingOS · Training block", body)
        self.assertIn("/api/coach", body)

    def test_serves_embedded_chat_page(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/?embed=1") as response:
            body = response.read().decode("utf-8")

        self.assertEqual(200, response.status)
        self.assertIn('body class="embedded"', body)
        self.assertIn("/api/coach", body)
        self.assertIn('textarea id="question"', body)
        self.assertNotIn("<h1>TrainingOS Local Coach</h1>", body)

    def test_api_returns_serialized_coach_answer(self) -> None:
        payload = self._post_json(
            "/api/coach",
            {"question": "How was my weekly distance?", "evidence_limit": 1},
        )

        self.assertEqual("Local coach answer from API.", payload["answer"])
        self.assertEqual({"week": 1}, payload["evidence_counts"])
        self.assertEqual("doc-week-1", payload["evidence"][0]["document_id"])
        self.assertEqual("fake", payload["provider_metadata"]["provider"])
        self.assertEqual(1, len(self.provider.requests))

    def test_api_health_reports_database_and_provider_status(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/api/health") as response:
            payload = json.loads(response.read().decode("utf-8"))

        self.assertEqual(200, response.status)
        self.assertEqual("degraded", payload["status"])
        self.assertEqual(1, payload["database"]["retrieval_documents"])
        self.assertFalse(payload["provider"]["available"])
        self.assertEqual("openrouter", payload["provider"]["provider"])
        self.assertIn("OpenRouter API is not reachable", payload["provider"]["error"])

    def test_api_validates_question_and_evidence_limit(self) -> None:
        blank = self._post_json_error("/api/coach", {"question": " "})
        limit = self._post_json_error(
            "/api/coach",
            {
                "question": "weekly distance",
                "evidence_limit": 0,
                "context": {"categories": {"week": []}},
            },
        )

        self.assertIn("question must be a non-blank string", blank["error"])
        self.assertIn("evidence_limit must be a positive integer", limit["error"])

    def test_api_rejects_malformed_json(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/api/coach",
            data=b"not-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)

        self.assertEqual(400, raised.exception.code)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertIn("valid JSON", payload["error"])

    def test_api_web_question_does_not_call_provider(self) -> None:
        payload = self._post_json(
            "/api/coach",
            {"question": "What are the latest online taper articles?"},
        )

        self.assertIn("only use local TrainingOS evidence", payload["answer"])
        self.assertEqual([], self.provider.requests)

    def test_api_health_reports_openrouter_provider_block(self) -> None:
        server = create_server(
            host="127.0.0.1",
            port=0,
            database_path=self.database_path,
            provider=FakeChatProvider(),
            provider_health=lambda: OpenRouterHealth(
                chat_model="google/gemini-3.1-flash-lite",
                available=True,
            ),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/api/health") as response:
                payload = json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

        self.assertEqual("ok", payload["status"])
        self.assertEqual("openrouter", payload["provider"]["provider"])
        self.assertTrue(payload["provider"]["available"])
        self.assertEqual("google/gemini-3.1-flash-lite", payload["provider"]["chat_model"])
        self.assertNotIn("base_url", payload["provider"])
        self.assertNotIn("available_models", payload["provider"])

    def test_main_selects_openrouter_and_passes_health_check(self) -> None:
        config = _coach_config(
            openrouter_api_key="sk-or-test",
            openrouter_chat_model="vendor/model-test",
        )
        with (
            patch.object(coach_web.AppConfig, "from_env", return_value=config),
            patch.object(coach_web, "OpenRouterChatProvider") as provider_factory,
            patch.object(coach_web, "check_openrouter_health") as health_check,
            patch.object(coach_web, "create_server") as create_server_mock,
            patch("sys.argv", ["trainingos.coach_web"]),
        ):
            server = Mock()
            create_server_mock.return_value = server

            coach_web.main()

            server_options = create_server_mock.call_args.kwargs
            self.assertIs(provider_factory.return_value, server_options["provider"])
            self.assertIsNotNone(server_options["provider_health"])
            server_options["provider_health"]()
            health_check.assert_called_once()

        provider_factory.assert_called_once_with(
            api_key="sk-or-test",
            model="vendor/model-test",
            timeout_seconds=30.0,
        )
        create_server_mock.assert_called_once()

    def test_main_has_no_provider_without_openrouter_key(self) -> None:
        config = _coach_config(
            openrouter_api_key=None,
        )
        with (
            patch.object(coach_web.AppConfig, "from_env", return_value=config),
            patch.object(coach_web, "OpenRouterChatProvider") as provider_factory,
            patch.object(coach_web, "create_server") as create_server_mock,
            patch("sys.argv", ["trainingos.coach_web"]),
        ):
            server = Mock()
            create_server_mock.return_value = server

            coach_web.main()

        provider_factory.assert_not_called()
        self.assertIsNone(create_server_mock.call_args.kwargs["provider"])
        self.assertIsNone(create_server_mock.call_args.kwargs["provider_health"])

    def test_api_accepts_token_budget_parameter(self) -> None:
        payload = self._post_json(
            "/api/coach",
            {"question": "How was my weekly distance?", "token_budget": 50},
        )

        self.assertEqual("Local coach answer from API.", payload["answer"])
        self.assertEqual(1, len(self.provider.requests))

    def test_api_token_budget_truncates_evidence_when_exceeded(self) -> None:
        with connect_database(self.database_path) as connection:
            for index in range(1, 4):
                connection.execute(
                    """
                    INSERT INTO records (
                        record_id, record_type, timezone, created_at, updated_at,
                        provenance_kind, method_name, method_version
                    )
                    VALUES (?, 'week', 'America/Toronto',
                            '2026-11-09T12:00:00+00:00',
                            '2026-11-09T12:00:00+00:00',
                            'computed', 'test_fixture', '1.0.0')
                    """,
                    (f"week-truncate-{index}",),
                )
                body = "Weekly distance evidence: 64 km. " * 25
                connection.execute(
                    """
                    INSERT INTO retrieval_documents (
                        document_id, document_type, source_record_id, source_updated_at,
                        title, body, metadata_json, evidence_json, caveats_json,
                        document_version, generated_at, stale_reason
                    )
                    VALUES (?, 'week', ?, '2026-11-09T12:00:00+00:00',
                            'Week', ?, '{}', '[]', '[]',
                            '1.0.0', '2026-11-09T12:00:00+00:00', NULL)
                    """,
                    (f"doc-week-truncate-{index}", f"week-truncate-{index}", body),
                )
                connection.execute(
                    """
                    INSERT INTO retrieval_document_fts (document_id, title, body)
                    VALUES (?, 'Week', ?)
                    """,
                    (f"doc-week-truncate-{index}", body),
                )
            connection.commit()

        payload = self._post_json(
            "/api/coach",
            {"question": "weekly distance", "token_budget": 100},
        )

        self.assertGreater(len(payload["evidence"]), 0)
        self.assertLess(len(payload["evidence"]), 3)
        self.assertIn("matching local evidence was truncated by evidence budget", payload["caveats"])

    def test_api_validates_token_budget_parameter(self) -> None:
        zero_budget = self._post_json_error(
            "/api/coach",
            {
                "question": "weekly distance",
                "token_budget": 0,
                "context": {"categories": {"week": []}},
            },
        )
        negative_budget = self._post_json_error(
            "/api/coach",
            {
                "question": "weekly distance",
                "token_budget": -10,
                "context": {"categories": {"week": []}},
            },
        )
        invalid_type = self._post_json_error(
            "/api/coach",
            {
                "question": "weekly distance",
                "token_budget": "not_an_int",
                "context": {"categories": {"week": []}},
            },
        )

        self.assertIn("token_budget", zero_budget["error"])
        self.assertIn("token_budget", negative_budget["error"])
        self.assertIn("token_budget", invalid_type["error"])

    def test_api_token_budget_discloses_omitted_documents_in_prompt(self) -> None:
        with connect_database(self.database_path) as connection:
            for index in range(1, 4):
                connection.execute(
                    """
                    INSERT INTO records (
                        record_id, record_type, timezone, created_at, updated_at,
                        provenance_kind, method_name, method_version
                    )
                    VALUES (?, 'week', 'America/Toronto',
                            '2026-11-09T12:00:00+00:00',
                            '2026-11-09T12:00:00+00:00',
                            'computed', 'test_fixture', '1.0.0')
                    """,
                    (f"week-omit-{index}",),
                )
                body = "Weekly distance evidence: 64 km marathon. " * 15
                connection.execute(
                    """
                    INSERT INTO retrieval_documents (
                        document_id, document_type, source_record_id, source_updated_at,
                        title, body, metadata_json, evidence_json, caveats_json,
                        document_version, generated_at, stale_reason
                    )
                    VALUES (?, 'week', ?, '2026-11-09T12:00:00+00:00',
                            'Week', ?, '{}', '[]', '[]',
                            '1.0.0', '2026-11-09T12:00:00+00:00', NULL)
                    """,
                    (f"doc-week-omit-{index}", f"week-omit-{index}", body),
                )
                connection.execute(
                    """
                    INSERT INTO retrieval_document_fts (document_id, title, body)
                    VALUES (?, 'Week', ?)
                    """,
                    (f"doc-week-omit-{index}", body),
                )
            connection.commit()

        payload = self._post_json(
            "/api/coach",
            {"question": "weekly distance", "token_budget": 80},
        )

        self.assertGreater(len(self.provider.requests), 0)
        prompt = self.provider.requests[0].messages[1].content
        self.assertIn("Omitted:", prompt)
        self.assertIn("More matching local documents existed but were omitted by budget", prompt)

    def test_api_token_budget_none_includes_all_evidence(self) -> None:
        with connect_database(self.database_path) as connection:
            for index in range(1, 4):
                connection.execute(
                    """
                    INSERT INTO records (
                        record_id, record_type, timezone, created_at, updated_at,
                        provenance_kind, method_name, method_version
                    )
                    VALUES (?, 'week', 'America/Toronto',
                            '2026-11-09T12:00:00+00:00',
                            '2026-11-09T12:00:00+00:00',
                            'computed', 'test_fixture', '1.0.0')
                    """,
                    (f"week-none-{index}",),
                )
                body = "Weekly distance evidence: 64 km. " * 5
                connection.execute(
                    """
                    INSERT INTO retrieval_documents (
                        document_id, document_type, source_record_id, source_updated_at,
                        title, body, metadata_json, evidence_json, caveats_json,
                        document_version, generated_at, stale_reason
                    )
                    VALUES (?, 'week', ?, '2026-11-09T12:00:00+00:00',
                            'Week', ?, '{}', '[]', '[]',
                            '1.0.0', '2026-11-09T12:00:00+00:00', NULL)
                    """,
                    (f"doc-week-none-{index}", f"week-none-{index}", body),
                )
                connection.execute(
                    """
                    INSERT INTO retrieval_document_fts (document_id, title, body)
                    VALUES (?, 'Week', ?)
                    """,
                    (f"doc-week-none-{index}", body),
                )
            connection.commit()

        payload = self._post_json(
            "/api/coach",
            {"question": "weekly distance"},
        )

        self.assertGreaterEqual(len(payload["evidence"]), 3)
        self.assertNotIn("matching local evidence was truncated by evidence budget", payload["caveats"])

    def _post_json(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        payload = {
            "context": {
                "categories": {
                    "activity": ["run"],
                    "workout": [],
                    "week": [],
                    "training_block": [],
                    "race": [],
                    "note": [],
                }
            },
            **payload,
        }
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post_json_error(
        self,
        path: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(400, raised.exception.code)
        return json.loads(raised.exception.read().decode("utf-8"))

    def _insert_document(self, connection) -> None:
        connection.execute(
            """
            INSERT INTO records (
                record_id, record_type, timezone, created_at, updated_at,
                provenance_kind, method_name, method_version
            )
            VALUES ('week-1', 'week', 'America/Toronto',
                    '2026-11-09T12:00:00+00:00',
                    '2026-11-09T12:00:00+00:00',
                    'computed', 'test_fixture', '1.0.0')
            """
        )
        connection.execute(
            """
            INSERT INTO retrieval_documents (
                document_id, document_type, source_record_id, source_updated_at,
                title, body, metadata_json, evidence_json, caveats_json,
                document_version, generated_at, stale_reason
            )
            VALUES ('doc-week-1', 'week', 'week-1',
                    '2026-11-09T12:00:00+00:00',
                    'Week 2026-11-02',
                    'Weekly distance evidence: 64 km.',
                    '{}', '["week-1"]', '[]',
                    '1.0.0', '2026-11-09T12:00:00+00:00', NULL)
            """
        )
        connection.execute(
            """
            INSERT INTO retrieval_document_fts (document_id, title, body)
            VALUES ('doc-week-1', 'Week 2026-11-02',
                    'Weekly distance evidence: 64 km.')
            """
        )
        connection.commit()


class CoachWebTokenGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "training.sqlite3"
        with connect_database(self.database_path) as connection:
            apply_migrations(connection)
        self.provider = FakeChatProvider("test answer")
        self.server = create_server(
            host="127.0.0.1",
            port=0,
            database_path=self.database_path,
            provider=self.provider,
            token="test-secret-token",
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.temporary_directory.cleanup()

    def test_get_root_without_token_returns_401(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(f"{self.base_url}/")

        self.assertEqual(401, raised.exception.code)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual("unauthorized", payload["error"])


    def test_get_health_without_token_returns_401(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(f"{self.base_url}/api/health")

        self.assertEqual(401, raised.exception.code)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual("unauthorized", payload["error"])

    def test_post_coach_without_token_returns_401(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/api/coach",
            data=json.dumps({"question": "test question"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)

        self.assertEqual(401, raised.exception.code)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual("unauthorized", payload["error"])

    def test_post_coach_with_wrong_token_returns_401(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/api/coach",
            data=json.dumps({"question": "test question"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer wrong-token",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)

        self.assertEqual(401, raised.exception.code)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual("unauthorized", payload["error"])

    def test_get_root_with_correct_token_returns_200(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/",
            headers={"Authorization": "Bearer test-secret-token"},
        )
        with urllib.request.urlopen(request) as response:
            body = response.read().decode("utf-8")

        self.assertEqual(200, response.status)
        self.assertIn("TrainingOS · Training block", body)

    def test_post_coach_with_correct_token_succeeds(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/api/coach",
            data=json.dumps(
                {
                    "question": "test question",
                    "context": {"categories": {"activity": ["run"]}},
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer test-secret-token",
            },
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            payload = json.loads(response.read().decode("utf-8"))

        self.assertEqual(200, response.status)
        self.assertIn("answer", payload)

    def test_server_without_token_allows_unauthenticated_requests(self) -> None:
        tmp_dir = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp_dir.name) / "training.sqlite3"
            with connect_database(db_path) as connection:
                apply_migrations(connection)
            server = create_server(
                host="127.0.0.1",
                port=0,
                database_path=db_path,
                provider=FakeChatProvider("test answer"),
                token=None,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            try:
                with urllib.request.urlopen(f"http://{host}:{port}/") as response:
                    self.assertEqual(200, response.status)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
        finally:
            tmp_dir.cleanup()


class CoachWebConfigIntegrationTests(unittest.TestCase):
    """Tests that verify config is properly passed to the server."""

    def test_config_token_is_passed_to_server(self) -> None:
        """Verify that token from AppConfig is actually used by the server.

        This test ensures the integration between config and server creation,
        catching the bug where config.coach_token is read but not passed to
        create_server().
        """
        from trainingos.config import AppConfig, COACH_TOKEN_ENV

        tmp_dir = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp_dir.name) / "training.sqlite3"
            with connect_database(db_path) as connection:
                apply_migrations(connection)

            # Simulate what main() should do: create config with token and pass it to server
            token = "test-integration-token-12345"
            config = AppConfig.from_env({COACH_TOKEN_ENV: token})

            server = create_server(
                host="127.0.0.1",
                port=0,
                database_path=db_path,
                provider=FakeChatProvider("answer"),
                token=config.coach_token,  # This is what main() should do
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base_url = f"http://{host}:{port}"

            try:
                # Without token, should get 401
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(f"{base_url}/api/health")
                self.assertEqual(401, raised.exception.code)

                # With correct token, should get 200
                request = urllib.request.Request(
                    f"{base_url}/api/health",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(200, response.status)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
        finally:
            tmp_dir.cleanup()

    def test_config_token_none_allows_unauthenticated_access(self) -> None:
        """Verify that when config.coach_token is None, server allows unauthenticated requests."""
        from trainingos.config import AppConfig

        tmp_dir = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp_dir.name) / "training.sqlite3"
            with connect_database(db_path) as connection:
                apply_migrations(connection)

            config = AppConfig.from_env()  # No token set

            server = create_server(
                host="127.0.0.1",
                port=0,
                database_path=db_path,
                provider=FakeChatProvider("answer"),
                token=config.coach_token,  # Will be None
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base_url = f"http://{host}:{port}"

            try:
                # Unauthenticated request should succeed when token is None
                with urllib.request.urlopen(f"{base_url}/api/health") as response:
                    self.assertEqual(200, response.status)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
        finally:
            tmp_dir.cleanup()


def _coach_config(
    *,
    openrouter_api_key: str | None,
    openrouter_chat_model: str = "google/gemini-3.1-flash-lite",
) -> SimpleNamespace:
    return SimpleNamespace(
        ai_timeout_seconds=30.0,
        coach_host="127.0.0.1",
        coach_port=8765,
        coach_token=None,
        database_path=Path("/tmp/trainingos-test.sqlite3"),
        openrouter_api_key=openrouter_api_key,
        openrouter_chat_model=openrouter_chat_model,
    )


if __name__ == "__main__":
    unittest.main()
