"""The embedding call (#1948), through ``httpx.MockTransport`` on ``embeddings._http_client``.

Every other test replaces ``embeddings.embed`` with the fake in ``conftest.py``; ``embed`` is
imported here by name, before any fixture runs, so this file holds the real one. Nothing reaches
the network.
"""

import json
import logging
import math

import httpx
import pytest

from backend import embeddings
from backend.config import settings
from backend.embeddings import EmbeddingRefused, EmbeddingUnavailable, embed

KEY = "requesty-key-that-must-never-be-logged"
SECRET_TEXT = "the text of a Thing that must never be logged"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "REQUESTY_API_KEY", KEY)


@pytest.fixture()
def transport(monkeypatch):
    """Install a handler and collect every request it saw."""
    seen: list[httpx.Request] = []

    def install(handler):
        def recording(request):
            seen.append(request)
            return handler(request)

        monkeypatch.setattr(embeddings, "_http_client", lambda: httpx.Client(transport=httpx.MockTransport(recording)))
        return seen

    return install


def test_the_texts_are_sent_to_the_model_and_come_back_in_order_as_unit_vectors(transport):
    seen = transport(
        lambda request: httpx.Response(
            200,
            json={"data": [{"index": 1, "embedding": [0.0, 2.0]}, {"index": 0, "embedding": [3.0, 4.0]}]},
        )
    )

    vectors = embed(["first", "second"])

    assert vectors == [[0.6, 0.8], [0.0, 1.0]]
    assert all(math.isclose(sum(x * x for x in v), 1.0) for v in vectors)
    assert [str(request.url) for request in seen] == ["https://router.requesty.ai/v1/embeddings"]
    assert json.loads(seen[0].content) == {"model": "openai/text-embedding-3-small", "input": ["first", "second"]}
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"


def test_without_a_key_nothing_is_sent(transport, monkeypatch):
    monkeypatch.setattr(settings, "REQUESTY_API_KEY", "")
    seen = transport(lambda request: httpx.Response(200, json={"data": []}))

    with pytest.raises(EmbeddingUnavailable):
        embed([SECRET_TEXT])

    assert seen == []


def _timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(402, json={"error": SECRET_TEXT}),
        lambda request: httpx.Response(503, json={"error": SECRET_TEXT}),
        _timeout,
        lambda request: httpx.Response(200, content=b"not json"),
        lambda request: httpx.Response(200, json={"data": []}),
    ],
    ids=["spend-limit", "unavailable", "timeout", "not-json", "wrong-count"],
)
def test_a_failed_call_is_unavailable_and_logs_neither_the_key_nor_the_text(transport, caplog, handler):
    transport(handler)

    with caplog.at_level(logging.DEBUG), pytest.raises(EmbeddingUnavailable) as exc_info:
        embed([SECRET_TEXT])

    assert not isinstance(exc_info.value, EmbeddingRefused)
    assert caplog.records
    assert KEY not in caplog.text
    assert SECRET_TEXT not in caplog.text


def test_a_400_is_a_refusal_and_logs_neither_the_key_nor_the_text(transport, caplog):
    transport(lambda request: httpx.Response(400, json={"error": SECRET_TEXT}))

    with caplog.at_level(logging.DEBUG), pytest.raises(EmbeddingRefused):
        embed([SECRET_TEXT])

    assert caplog.records
    assert KEY not in caplog.text
    assert SECRET_TEXT not in caplog.text
