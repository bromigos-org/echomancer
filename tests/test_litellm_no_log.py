import json
import re
import threading
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from os import environ
from pathlib import Path
from typing import ClassVar, Protocol, override

import pytest

_ = environ.setdefault("ECHOMANCER_TOKEN", "memory-access")
_ = environ.setdefault("ECHOMANCER_READ_OPERATOR_TOKEN", "read-operator-token")
_ = environ.setdefault("ECHOMANCER_EXPORT_OPERATOR_TOKEN", "export-operator-token")
_ = environ.setdefault("ECHOMANCER_WRITE_OPERATOR_TOKEN", "write-operator-token")
_ = environ.setdefault("ECHOMANCER_ADMIN_OPERATOR_TOKEN", "admin-operator-token")
_ = environ.setdefault("NEO4J_URI", "bolt://neo4j.local:7687")
_ = environ.setdefault("NEO4J_PASSWORD", "inert-password")
_ = environ.setdefault("LITELLM_BASE_URL", "http://litellm.local/v1")
_ = environ.setdefault("LITELLM_API_KEY", "inert-litellm-key")

from neo4j_agent_memory.llm.types import ChatMessage  # noqa: E402
from pydantic import TypeAdapter  # noqa: E402

from echomancer.models import JsonObject  # noqa: E402
from echomancer.query_router import LiteLLMQueryRouter  # noqa: E402
from echomancer.sdk_client import (  # noqa: E402
    build_memory_settings,
    fact_extraction_extra_body,
    litellm_extra_body,
)
from echomancer.settings import Settings  # noqa: E402

_JSON_OBJECT: TypeAdapter[JsonObject] = TypeAdapter(JsonObject)


class _EmbedOne(Protocol):
    async def embed_one(self, text: str) -> list[float]: ...


class _Complete(Protocol):
    async def complete(self, messages: Sequence[ChatMessage]) -> object: ...


_SRC = Path(__file__).resolve().parents[1] / "src" / "echomancer"


class _CaptureHandler(BaseHTTPRequestHandler):
    """A local OpenAI-compatible endpoint that records request bodies."""

    bodies: ClassVar[list[tuple[str, JsonObject]]] = []

    @override
    def log_message(self, format: str, *args: object) -> None:
        _ = (format, args)

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = _JSON_OBJECT.validate_json(self.rfile.read(length) or b"{}")
        self.bodies.append((self.path, body))
        if self.path.endswith("/embeddings"):
            payload: dict[str, object] = {
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.0] * 4}],
                "model": "m",
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            }
        else:
            payload = {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "single_hop"},
                        "finish_reason": "stop",
                    },
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        _ = self.wfile.write(data)


@pytest.fixture
def capture_base_url() -> Iterator[str]:
    _CaptureHandler.bodies.clear()
    server = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _settings(base_url: str, *, no_log: bool) -> Settings:
    return Settings(
        litellm_base_url=base_url,
        litellm_api_key="inert-key",
        echomancer_llm="openai/m",
        echomancer_embedding="local-embed",
        echomancer_embedding_dimensions=4,
        echomancer_litellm_no_log=no_log,
    )


def test_extra_body_is_none_unless_no_log_is_enabled() -> None:
    assert litellm_extra_body(_settings("http://x/v1", no_log=False)) is None
    assert litellm_extra_body(_settings("http://x/v1", no_log=True)) == {
        "no-log": True,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("no_log", [True, False])
async def test_every_litellm_path_carries_no_log_only_when_enabled(
    capture_base_url: str,
    no_log: bool,
) -> None:
    # Given: the SDK embedding and LLM providers plus a ECHOMANCER structured-call
    # client, all pointed at a local OpenAI-compatible capture endpoint.
    settings = _settings(capture_base_url, no_log=no_log)
    memory = build_memory_settings(settings)
    router = LiteLLMQueryRouter(
        model=settings.echomancer_llm,
        base_url=settings.litellm_base_url,
        api_key=settings.litellm_api_key,
        extra_body=litellm_extra_body(settings),
    )

    # MemorySettings types its providers as Any.
    embedding: _EmbedOne = memory.embedding  # pyright: ignore[reportAny]
    llm: _Complete = memory.llm  # pyright: ignore[reportAny]

    # When: each one makes its request.
    _ = await embedding.embed_one("hello")
    _ = await llm.complete([ChatMessage(role="user", content="hi")])
    _ = await router.classify("when did it happen?")

    # Then: no-log is in every body with the flag on and in none with it off.
    paths = [path for path, _ in _CaptureHandler.bodies]
    assert paths == ["/v1/embeddings", "/v1/chat/completions", "/v1/chat/completions"]
    for _, body in _CaptureHandler.bodies:
        assert ("no-log" in body) is no_log
        if no_log:
            assert body["no-log"] is True


def test_every_openai_call_site_forwards_extra_body() -> None:
    # Guard for future call sites: each chat/structured-output request in the
    # package must pass extra_body, or ECHOMANCER_LITELLM_NO_LOG silently misses it.
    call = re.compile(r"completions\.(?:create|parse)\(")
    missing: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        text = path.read_text()
        calls = len(call.findall(text))
        forwards = text.count("extra_body=")
        if calls > forwards:
            missing.append(f"{path.name}: {calls} calls, {forwards} extra_body")
    assert missing == []


def test_extraction_extra_body_adds_thinking_off_only_when_asked() -> None:
    base = _settings("http://x/v1", no_log=False)
    assert fact_extraction_extra_body(base) is None
    with_no_log = _settings("http://x/v1", no_log=True)
    assert fact_extraction_extra_body(with_no_log) == {"no-log": True}
    thinking_off = base.model_copy(
        update={"echomancer_fact_extraction_disable_thinking": True},
    )
    assert fact_extraction_extra_body(thinking_off) == {
        "chat_template_kwargs": {"enable_thinking": False},
    }
    both = with_no_log.model_copy(
        update={"echomancer_fact_extraction_disable_thinking": True},
    )
    assert fact_extraction_extra_body(both) == {
        "no-log": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    # The shared body (embeddings, every other chat call) never gets it.
    assert litellm_extra_body(both) == {"no-log": True}
