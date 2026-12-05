from __future__ import annotations

import unittest

from trainingos.providers import (
    ChatMessage,
    ChatRequest,
    EmbeddingRequest,
    FakeChatProvider,
    FakeEmbeddingProvider,
)


class ProviderContractTests(unittest.TestCase):
    def test_fake_chat_provider_is_deterministic_and_records_requests(self) -> None:
        provider = FakeChatProvider("local answer")
        request = ChatRequest(
            messages=(ChatMessage(role="user", content="How was the week?"),)
        )

        response = provider.complete(request)

        self.assertEqual("local answer", response.message.content)
        self.assertEqual("fake", response.metadata.provider)
        self.assertEqual("fake-chat", response.metadata.model)
        self.assertEqual("stop", response.finish_reason)
        self.assertEqual([request], provider.requests)
        self.assertGreater(response.usage.input_tokens or 0, 0)

    def test_fake_embedding_provider_returns_stable_dimensions(self) -> None:
        provider = FakeEmbeddingProvider(dimensions=3)

        response = provider.embed(EmbeddingRequest(inputs=("easy run", "long run")))

        self.assertEqual(2, len(response.vectors))
        self.assertEqual((3, 3), tuple(len(vector) for vector in response.vectors))
        self.assertEqual("fake-embedding", response.metadata.model)


if __name__ == "__main__":
    unittest.main()
