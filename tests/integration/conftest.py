from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from prism.api.app import app
from prism.api.deps import get_use_case
from prism.application.chat_completion import ChatCompletionUseCase
from prism.application.ports import ProviderCompletion
from prism.domain.value_objects import Usage


class FakeProviderPort:
    """Stands in for a real upstream in integration tests: no mock-provider
    process needs to be running for these tests to pass."""

    def __init__(self):
        self.calls: list[dict] = []

    async def complete(self, *, provider, model, messages):
        self.calls.append({"provider": provider, "model": model, "messages": messages})
        return ProviderCompletion(
            raw_body={
                "id": "chatcmpl-fake0001",
                "object": "chat.completion",
                "created": 0,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hello from fake provider"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
            usage=Usage(prompt_tokens=5, completion_tokens=3, total_tokens=8),
        )


@pytest.fixture
def fake_provider() -> FakeProviderPort:
    return FakeProviderPort()


@pytest.fixture
def client(fake_provider: FakeProviderPort):
    with TestClient(app) as test_client:
        gateway_config = app.state.gateway_config
        fake_use_case = ChatCompletionUseCase(gateway_config, fake_provider)
        app.dependency_overrides[get_use_case] = lambda: fake_use_case
        yield test_client
        app.dependency_overrides.clear()
