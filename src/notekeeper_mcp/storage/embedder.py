"""Async client for the OpenAI-compatible `/v1/embeddings` server (`:6970`).

The nomic-embed-text-v1.5 prefixes live here and nowhere else: chunks for storage
and user queries need different prefixes, and retrieval degrades badly without them.
"""

from collections.abc import Iterator, Sequence

import httpx

from notekeeper_core.models import ToolError, ToolErrorCode

DOCUMENT_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "
EMBED_MODEL = "nomic-embed-text-v1.5"
EMBEDDING_DIM = 768
EMBED_BATCH_SIZE = 64
# Error bodies can be a whole HTML page; keep them out of tool output and logs.
_ERROR_BODY_LIMIT = 200


class EmbeddingClient:
    """Stateless HTTP client. Pass `transport` to intercept requests in tests.

    `api_key` goes out as `Authorization: Bearer` only when set: a local llama.cpp
    server neither needs nor expects the header. `model` is the server's model name or
    alias; it must still produce `EMBEDDING_DIM`-dimensional vectors.
    """

    def __init__(
        self,
        embed_url: str,
        timeout_sec: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        api_key: str = "",
        model: str = EMBED_MODEL,
    ) -> None:
        self._embed_url = embed_url
        self._timeout = httpx.Timeout(timeout_sec)
        self._transport = transport
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._model = model

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed chunk texts for storage. Empty input never touches the network."""
        vectors: list[list[float]] = []
        if not texts:
            return vectors
        async with self._client() as client:
            for batch in _batches(texts, EMBED_BATCH_SIZE):
                vectors.extend(await self._request(client, batch, DOCUMENT_PREFIX))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """Embed a user search query: always a single text, always the query prefix."""
        async with self._client() as client:
            vectors = await self._request(client, [text], QUERY_PREFIX)
        return vectors[0]

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout, transport=self._transport, headers=self._headers
        )

    async def _request(
        self, client: httpx.AsyncClient, texts: Sequence[str], prefix: str
    ) -> list[list[float]]:
        try:
            response = await client.post(
                self._embed_url,
                json={"model": self._model, "input": [f"{prefix}{text}" for text in texts]},
            )
        except httpx.HTTPError as exc:
            # Server down, timeout or bad protocol: a `ToolError` like every other failed
            # exchange. Callers key on it to skip one file and keep the service up.
            detail = str(exc) or type(exc).__name__  # a read timeout has an empty message
            raise ToolError(
                f"Embedding request failed: {detail}", code=ToolErrorCode.UNEXPECTED
            ) from exc
        if response.status_code != 200:
            raise ToolError(
                f"Embedding request failed with HTTP {response.status_code}: "
                f"{response.text[:_ERROR_BODY_LIMIT]}",
                code=ToolErrorCode.UNEXPECTED,
            )
        return _parse_vectors(response, len(texts))


def _batches(texts: Sequence[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(texts), size):
        yield list(texts[start : start + size])


def _parse_vectors(response: httpx.Response, expected: int) -> list[list[float]]:
    """Validate the response body at the HTTP boundary, not at the call site."""
    try:
        vectors = [
            [float(value) for value in item["embedding"]] for item in response.json()["data"]
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolError("Malformed embedding response.", code=ToolErrorCode.UNEXPECTED) from exc
    if len(vectors) != expected:
        raise ToolError(
            f"Embedding response length mismatch: got {len(vectors)}, expected {expected}.",
            code=ToolErrorCode.UNEXPECTED,
        )
    for vector in vectors:
        if len(vector) != EMBEDDING_DIM:
            raise ToolError(
                f"Unexpected embedding dimension {len(vector)}, expected {EMBEDDING_DIM}.",
                code=ToolErrorCode.UNEXPECTED,
            )
    return vectors
