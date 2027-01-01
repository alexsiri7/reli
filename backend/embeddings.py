"""The one model call Reli makes (#1948): text in, vectors out, for search by meaning.

No text generation, no ranking by a chat model, nothing else. Nothing here is persisted, and the
key is read from settings and never logged: a failure is reported by its status code or exception
class, never by the request or the response, which carry the text of Things.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence

import httpx

from .config import settings

logger = logging.getLogger(__name__)

EMBEDDINGS_URL = "https://router.requesty.ai/v1/embeddings"

# A constant rather than a setting: the pre-v4 configuration set EMBEDDING_MODEL without the
# provider prefix Requesty now requires, and a leftover value must not be able to override this.
EMBEDDING_MODEL = "openai/text-embedding-3-small"

# text-embedding-3-small accepts at most 8191 tokens per text. Every token is at least one UTF-8
# byte, so 8000 bytes stays under that in any script; a character bound would not, since emoji and
# many scripts cost several tokens a character.
MAX_INPUT_BYTES = 8_000

# How many texts go in one request: a request may carry at most 300,000 tokens in all, and 32 texts
# at the byte bound stay under that.
BATCH_SIZE = 32

_TIMEOUT_SECONDS = 10.0


class EmbeddingUnavailable(RuntimeError):
    """No vectors this time: the key is unset or the service did not answer usably."""


class EmbeddingRefused(EmbeddingUnavailable):
    """The service answered 400: it will not take these texts, however often they are sent."""


def _http_client() -> httpx.Client:
    """The single place an ``httpx.Client`` is built, so tests have one transport to replace.

    ``trust_env=False`` keeps proxy environment variables from routing the text of Things anywhere
    but the embedding service.
    """
    return httpx.Client(timeout=_TIMEOUT_SECONDS, trust_env=False)


def _unavailable(reason: str) -> EmbeddingUnavailable:
    logger.warning("embedding service unavailable: %s", reason)
    return EmbeddingUnavailable(reason)


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else vector


def embed(texts: Sequence[str]) -> list[list[float]]:
    """One unit vector per text, in the order given, so cosine similarity is a dot product.

    Raises:
        EmbeddingRefused: the service answered HTTP 400 and will not take these texts.
        EmbeddingUnavailable: no key is set (and no request was made), or the service failed
            or answered with something other than one vector per text.
    """
    if not texts:
        return []
    if not settings.REQUESTY_API_KEY:
        raise _unavailable("REQUESTY_API_KEY is not set")

    try:
        with _http_client() as client:
            response = client.post(
                EMBEDDINGS_URL,
                json={"model": EMBEDDING_MODEL, "input": list(texts)},
                headers={"Authorization": f"Bearer {settings.REQUESTY_API_KEY}"},
            )
    except httpx.HTTPError as error:
        raise _unavailable(type(error).__name__) from None

    if response.status_code == 400:
        logger.warning("embedding service refused the request: HTTP 400")
        raise EmbeddingRefused("HTTP 400")
    if response.status_code >= 400:
        raise _unavailable(f"HTTP {response.status_code}")

    try:
        data = sorted(response.json()["data"], key=lambda item: item["index"])
        vectors = [[float(x) for x in item["embedding"]] for item in data]
    except (ValueError, KeyError, TypeError):
        raise _unavailable("malformed response") from None
    if len(vectors) != len(texts):
        raise _unavailable("malformed response")

    return [_unit(vector) for vector in vectors]
