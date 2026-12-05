from __future__ import annotations

import io
import json
import socket
import unittest
import urllib.error
from unittest.mock import Mock, patch

from trainingos.providers import (
	ChatMessage,
	ChatRequest,
	OpenRouterChatProvider,
	ProviderError,
	ProviderErrorCategory,
	check_openrouter_health,
)


_API_KEY = "sk-or-test-secret"
_PRIVATE_PROMPT = "private training note about an injury"


class OpenRouterChatProviderTests(unittest.TestCase):
	def setUp(self) -> None:
		self.provider = OpenRouterChatProvider(
			api_key=_API_KEY,
			model="google/gemini-3.1-flash-lite",
			timeout_seconds=12.5,
		)
		self.request = ChatRequest(
			messages=(
				ChatMessage(role="system", content="Use local evidence carefully."),
				ChatMessage(role="user", content=_PRIVATE_PROMPT),
			)
		)

	def test_completion_maps_openrouter_response_into_shared_chat_types(self) -> None:
		response_body = {
			"id": "gen-test-correlation-id",
			"provider": "Google AI Studio",
			"model": "google/gemini-3.1-flash-lite-2026-05-07",
			"choices": [
				{
					"message": {"role": "assistant", "content": "Take an easy day."},
					"finish_reason": "stop",
				}
			],
			"usage": {"prompt_tokens": 240, "completion_tokens": 12},
		}
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			return_value=_http_response(response_body),
		) as urlopen:
			result = self.provider.complete(self.request)

		self.assertEqual("assistant", result.message.role)
		self.assertEqual("Take an easy day.", result.message.content)
		self.assertEqual("openrouter", result.metadata.provider)
		self.assertEqual("google/gemini-3.1-flash-lite-2026-05-07", result.metadata.model)
		self.assertEqual("gen-test-correlation-id", result.metadata.correlation_id)
		self.assertEqual(240, result.usage.input_tokens)
		self.assertEqual(12, result.usage.output_tokens)
		self.assertEqual("stop", result.finish_reason)
		urlopen.assert_called_once()

	def test_request_uses_chat_completions_mapping_and_finite_timeout(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			return_value=_http_response(_success_payload()),
		) as urlopen:
			self.provider.complete(self.request)

		request = urlopen.call_args.args[0]
		self.assertEqual(
			"https://openrouter.ai/api/v1/chat/completions",
			request.full_url,
		)
		self.assertEqual("Bearer " + _API_KEY, request.get_header("Authorization"))
		self.assertEqual("application/json", request.get_header("Content-type"))
		self.assertEqual(12.5, urlopen.call_args.kwargs["timeout"])
		payload = json.loads(request.data.decode("utf-8"))
		self.assertEqual("google/gemini-3.1-flash-lite", payload["model"])
		self.assertEqual(
			[
				{"role": "system", "content": "Use local evidence carefully."},
				{"role": "user", "content": _PRIVATE_PROMPT},
			],
			payload["messages"],
		)
		self.assertFalse(payload["stream"])
		self.assertNotIn("provider", payload)

	def test_authentication_error_does_not_expose_key_or_prompt(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=urllib.error.HTTPError(
				"https://openrouter.ai/api/v1/chat/completions",
				401,
				"Unauthorized",
				{},
				io.BytesIO((_API_KEY + _PRIVATE_PROMPT).encode("utf-8")),
			),
		):
			with self.assertRaises(ProviderError) as raised:
				self.provider.complete(self.request)

		self.assertEqual(ProviderErrorCategory.AUTHENTICATION, raised.exception.category)
		self.assertNotIn(_API_KEY, str(raised.exception))
		self.assertNotIn(_PRIVATE_PROMPT, str(raised.exception))

	def test_rate_limit_maps_to_rate_limit_category(self) -> None:
		self._assert_http_error_category(429, ProviderErrorCategory.RATE_LIMIT)

	def test_timeout_maps_to_timeout_category(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=socket.timeout("request timed out"),
		):
			self._assert_provider_error(ProviderErrorCategory.TIMEOUT)

	def test_network_failure_maps_to_provider_unavailable(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=urllib.error.URLError("connection refused"),
		):
			self._assert_provider_error(ProviderErrorCategory.PROVIDER_UNAVAILABLE)

	def test_malformed_json_maps_to_malformed_response(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			return_value=_raw_http_response(b"not-json"),
		):
			self._assert_provider_error(ProviderErrorCategory.MALFORMED_RESPONSE)

	def test_missing_response_content_maps_to_malformed_response(self) -> None:
		for payload in (
			{},
			{"choices": []},
			{"choices": [{"message": {"role": "assistant", "content": None}}]},
		):
			with self.subTest(payload=payload):
				with patch(
					"trainingos.providers.urllib.request.urlopen",
					return_value=_http_response(payload),
				):
					self._assert_provider_error(ProviderErrorCategory.MALFORMED_RESPONSE)

	def test_health_check_reports_invalid_credentials_without_raising(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=urllib.error.HTTPError(
				"https://openrouter.ai/api/v1/key",
				401,
				"Unauthorized",
				{},
				io.BytesIO(_API_KEY.encode("utf-8")),
			),
		):
			health = check_openrouter_health(
				api_key=_API_KEY,
				chat_model="google/gemini-3.1-flash-lite",
				timeout_seconds=4.0,
			)

		self.assertFalse(health.available)
		self.assertEqual("google/gemini-3.1-flash-lite", health.chat_model)
		self.assertIn("authentication", health.error.lower())
		self.assertNotIn(_API_KEY, health.error)

	def test_health_check_reports_network_unavailable_without_raising(self) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=urllib.error.URLError("connection refused"),
		):
			health = check_openrouter_health(
				api_key=_API_KEY,
				chat_model="google/gemini-3.1-flash-lite",
				timeout_seconds=4.0,
			)

		self.assertFalse(health.available)
		self.assertIn("not reachable", health.error)
		self.assertNotIn(_API_KEY, health.error)

	def _assert_http_error_category(
		self,
		status_code: int,
		expected_category: ProviderErrorCategory,
	) -> None:
		with patch(
			"trainingos.providers.urllib.request.urlopen",
			side_effect=urllib.error.HTTPError(
				"https://openrouter.ai/api/v1/chat/completions",
				status_code,
				"request rejected",
				{},
				io.BytesIO(b"provider detail that may contain sensitive data"),
			),
		):
			self._assert_provider_error(expected_category)

	def _assert_provider_error(self, expected_category: ProviderErrorCategory) -> None:
		with self.assertRaises(ProviderError) as raised:
			self.provider.complete(self.request)
		self.assertEqual(expected_category, raised.exception.category)
		self.assertNotIn(_API_KEY, str(raised.exception))
		self.assertNotIn(_PRIVATE_PROMPT, str(raised.exception))


def _success_payload() -> dict[str, object]:
	return {
		"id": "gen-test-id",
		"model": "google/gemini-3.1-flash-lite",
		"choices": [
			{
				"message": {"role": "assistant", "content": "ok"},
				"finish_reason": "stop",
			}
		],
		"usage": {"prompt_tokens": 1, "completion_tokens": 1},
	}


def _http_response(payload: dict[str, object]):
	return _raw_http_response(json.dumps(payload).encode("utf-8"))


def _raw_http_response(payload: bytes):
	response = Mock()
	response.__enter__ = Mock(return_value=response)
	response.__exit__ = Mock(return_value=None)
	response.read.return_value = payload
	return response


if __name__ == "__main__":
	unittest.main()
