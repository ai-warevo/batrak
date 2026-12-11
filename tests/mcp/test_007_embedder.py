"""Unit tests for the embedding client (task 007). No network: `httpx.MockTransport`."""

import json

import httpx
import pytest

from notekeeper_core.models import ToolError, ToolErrorCode
from notekeeper_mcp.storage.embedder import EMBED_BATCH_SIZE, EMBEDDING_DIM, EmbeddingClient

EMBED_URL = "http://127.0.0.1:6970/v1/embeddings"


def _vector(seed: float = 0.1) -> list[float]:
    return [seed] * EMBEDDING_DIM


def _response(count: int) -> httpx.Response:
    return httpx.Response(
        200, json={"data": [{"embedding": _vector(), "index": i} for i in range(count)]}
    )


def _recording(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _response(len(json.loads(request.content)["input"]))

    return httpx.MockTransport(handler)


def _payload(request: httpx.Request) -> dict[str, object]:
    payload: dict[str, object] = json.loads(request.content)
    return payload


def _client(transport: httpx.AsyncBaseTransport) -> EmbeddingClient:
    return EmbeddingClient(EMBED_URL, transport=transport)


async def test_embed_documents_sends_document_prefix() -> None:
    requests: list[httpx.Request] = []
    vectors = await _client(_recording(requests)).embed_documents(["hello"])
    assert vectors == [_vector()]
    assert str(requests[0].url) == EMBED_URL
    payload = _payload(requests[0])
    assert payload["input"] == ["search_document: hello"]
    assert payload["model"] == "nomic-embed-text-v1.5"


async def test_embed_query_sends_query_prefix() -> None:
    requests: list[httpx.Request] = []
    vector = await _client(_recording(requests)).embed_query("q")
    assert vector == _vector()
    assert _payload(requests[0])["input"] == ["search_query: q"]


async def test_empty_document_batch_skips_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    client = _client(httpx.MockTransport(handler))
    assert await client.embed_documents([]) == []


async def test_batches_are_split_at_64() -> None:
    requests: list[httpx.Request] = []
    vectors = await _client(_recording(requests)).embed_documents([f"t{i}" for i in range(130)])
    assert len(vectors) == 130
    sizes = [len(json.loads(request.content)["input"]) for request in requests]
    assert sizes == [EMBED_BATCH_SIZE, EMBED_BATCH_SIZE, 2]


async def test_non_200_raises_tool_error() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(ToolError) as excinfo:
        await _client(transport).embed_documents(["x"])
    assert excinfo.value.code == ToolErrorCode.UNEXPECTED
    assert "HTTP 500" in excinfo.value.message


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (httpx.ConnectError("connection refused"), "connection refused"),
        (httpx.ReadTimeout(""), "ReadTimeout"),  # a real read timeout carries an empty message
    ],
)
async def test_transport_failure_raises_tool_error(error: httpx.HTTPError, detail: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(ToolError, match="Embedding request failed") as excinfo:
        await _client(httpx.MockTransport(handler)).embed_documents(["x"])

    assert excinfo.value.message == f"Embedding request failed: {detail}"
    assert excinfo.value.code == ToolErrorCode.UNEXPECTED


async def test_length_mismatch_raises() -> None:
    transport = httpx.MockTransport(lambda request: _response(1))
    with pytest.raises(ToolError, match="length mismatch"):
        await _client(transport).embed_documents(["a", "b"])


async def test_wrong_dimension_raises() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": [{"embedding": [0.5] * 512}]})
    )
    with pytest.raises(ToolError, match=r"512.*768"):
        await _client(transport).embed_query("q")


async def test_error_message_is_truncated() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="x" * 5000))
    with pytest.raises(ToolError) as excinfo:
        await _client(transport).embed_documents(["x"])
    assert excinfo.value.message.count("x") == 200
    assert len(excinfo.value.message) < 300


async def test_malformed_body_raises_tool_error() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": [{"nope": 1}]})
    )
    with pytest.raises(ToolError, match="Malformed embedding response"):
        await _client(transport).embed_documents(["x"])


# --- external API: auth header and model name -----------------------------------------------------


async def test_no_authorization_header_without_an_api_key() -> None:
    requests: list[httpx.Request] = []
    await _client(_recording(requests)).embed_query("q")
    assert "authorization" not in requests[0].headers


async def test_api_key_is_sent_as_a_bearer_token() -> None:
    requests: list[httpx.Request] = []
    client = EmbeddingClient(
        EMBED_URL, transport=_recording(requests), api_key="sk-example-not-real"
    )
    await client.embed_documents(["hello"])
    await client.embed_query("q")  # the same header on every request, both prefixes
    assert [request.headers["authorization"] for request in requests] == [
        "Bearer sk-example-not-real",
        "Bearer sk-example-not-real",
    ]


async def test_model_name_is_configurable() -> None:
    requests: list[httpx.Request] = []
    client = EmbeddingClient(
        EMBED_URL, transport=_recording(requests), model="text-embedding-3-small"
    )
    await client.embed_query("q")
    assert _payload(requests[0])["model"] == "text-embedding-3-small"
