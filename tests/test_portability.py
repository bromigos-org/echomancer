import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from os import environ
from typing import TYPE_CHECKING, cast

import pytest

_ = environ.setdefault("ECHOMANCER_TOKEN", "test-token")
_ = environ.setdefault("ECHOMANCER_TENANT_ID", "acme")
_ = environ.setdefault("ECHOMANCER_READ_OPERATOR_TOKEN", "read-operator-token")
_ = environ.setdefault("ECHOMANCER_EXPORT_OPERATOR_TOKEN", "export-operator-token")
_ = environ.setdefault("ECHOMANCER_WRITE_OPERATOR_TOKEN", "write-operator-token")
_ = environ.setdefault("ECHOMANCER_ADMIN_OPERATOR_TOKEN", "admin-operator-token")
_ = environ.setdefault("NEO4J_URI", "bolt://neo4j.example.test:7687")
_ = environ.setdefault("NEO4J_PASSWORD", "test-password")
_ = environ.setdefault("LITELLM_BASE_URL", "http://litellm.example.test:4000/v1")
_ = environ.setdefault("LITELLM_API_KEY", "test-litellm-key")

from fastapi.testclient import TestClient  # noqa: E402

from echomancer.backend import BackendRequestError  # noqa: E402
from echomancer.main import create_app  # noqa: E402
from echomancer.models import (  # noqa: E402
    MemoryAddRequest,
    MemoryAddResponse,
    MemoryAddResult,
    MemoryExportResponse,
    MemoryImportResponse,
    MemoryListRequest,
    MemoryListResponse,
    MemoryRecord,
)
from echomancer.portability import (  # noqa: E402
    FORMAT_NAME,
    PortableFormatError,
    parse,
    render,
)
from echomancer.settings import Settings  # noqa: E402

if TYPE_CHECKING:
    from echomancer.backend import MemoryBackend

_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def _record(number: int, content: str) -> MemoryRecord:
    return MemoryRecord(
        memory_id=f"00000000-0000-0000-0000-{number:012d}",
        content=content,
        metadata={"topic": "prefs"},
        created_at="2026-12-01T10:00:00+00:00",
    )


def test_markdown_round_trip_keeps_each_memory_on_its_own_bullet() -> None:
    # Given: two memories, one with a line break in it.
    records = [_record(1, "Prefers metric units"), _record(2, "Works in\nPython")]
    # When: they are rendered as Markdown and read back.
    text = render("markdown", records, now=_NOW)
    parsed = parse("markdown", text)
    # Then: one bullet each, and the heading and intro line are not memories.
    assert "- Works in Python" in text
    assert [item.content for item in parsed.items] == [
        "Prefers metric units",
        "Works in Python",
    ]


def test_markdown_reads_another_assistants_pasted_memories() -> None:
    # Given: the kind of text a memory export from another assistant gives.
    text = (
        "## What I know about you\n\n"
        "1. Lives in a small town and works remotely.\n"
        "2) Prefers short answers\n"
        "   with code first.\n"
        "* Prefers short answers\n"
        "• Uses Neovim\n"
        "A plain line is one memory too.\n"
    )
    # When: it is read as Markdown.
    parsed = parse("markdown", text)
    # Then: numbered, starred and dotted items each become one, continuations
    # join, and the repeated item is skipped once.
    assert [item.content for item in parsed.items] == [
        "Lives in a small town and works remotely.",
        "Prefers short answers with code first.",
        "Prefers short answers",
        "Uses Neovim",
        "A plain line is one memory too.",
    ]
    assert parsed.skipped == 0
    assert len(parse("markdown", "- a\n- A\n").items) == 1


def test_mcp_memory_round_trip_and_its_entities_and_relations() -> None:
    # Given: an MCP reference memory server file with an entity and a relation.
    text = "\n".join(
        [
            json.dumps(
                {
                    "type": "entity",
                    "name": "Ada",
                    "entityType": "person",
                    "observations": ["Leads the data team", ""],
                },
            ),
            json.dumps(
                {
                    "type": "relation",
                    "from": "Ada",
                    "to": "Data team",
                    "relationType": "works_at",
                },
            ),
            json.dumps({"type": "unknown"}),
        ],
    )
    # When: it is read.
    parsed = parse("mcp-memory", text)
    # Then: observations and relations become sentences; blanks are skipped.
    assert [item.content for item in parsed.items] == [
        "Ada: Leads the data team",
        "Ada works at Data team",
    ]
    assert parsed.items[0].metadata == {"entity": "Ada", "entity_type": "person"}
    assert parsed.skipped == 2
    # And: our own export in that format reads back as the same memories.
    exported = render("mcp-memory", [_record(1, "Prefers tea")])
    assert json.loads(exported)["name"] == "user"
    assert [item.content for item in parse("mcp-memory", exported).items] == [
        "Prefers tea",
    ]


def test_echomancer_jsonl_is_lossless_and_checks_its_header() -> None:
    # Given: two memories exported in ECHOMANCER's own format.
    text = render("echomancer-jsonl", [_record(1, "a"), _record(2, "b")], now=_NOW)
    rows = [json.loads(line) for line in text.splitlines()]
    assert rows[0] == {
        "type": "header",
        "format": FORMAT_NAME,
        "exported_at": _NOW.isoformat(),
        "count": 2,
    }
    # When: it is read back.
    parsed = parse("echomancer-jsonl", text)
    # Then: ids and times travel as provenance metadata.
    assert parsed.items[0].metadata == {
        "topic": "prefs",
        "original_id": "00000000-0000-0000-0000-000000000001",
        "original_created_at": "2026-12-01T10:00:00+00:00",
    }
    with pytest.raises(PortableFormatError, match="not a JSON object"):
        _ = parse("echomancer-jsonl", "{broken")
    with pytest.raises(PortableFormatError, match="not echomancer"):
        _ = parse("echomancer-jsonl", json.dumps({"type": "header", "format": "x"}))


@dataclass(slots=True)
class PortabilityBackend:
    """Just the list and add surface the portability routes use."""

    stored: list[MemoryRecord] = field(default_factory=list)
    added: list[MemoryAddRequest] = field(default_factory=list)
    listed: list[MemoryListRequest] = field(default_factory=list)
    refuse: str | None = None

    async def list_memories(self, request: MemoryListRequest) -> MemoryListResponse:
        self.listed.append(request)
        start = (request.page - 1) * request.page_size
        return MemoryListResponse(
            results=self.stored[start : start + request.page_size],
            total=len(self.stored),
            page=request.page,
            page_size=request.page_size,
        )

    async def add_memories(self, request: MemoryAddRequest) -> MemoryAddResponse:
        if self.refuse and request.content == self.refuse:
            raise BackendRequestError(detail="refused")
        self.added.append(request)
        return MemoryAddResponse(
            results=[
                MemoryAddResult(
                    memory_id=f"new-{len(self.added)}",
                    content=request.content or "",
                    event="ADD",
                ),
            ],
        )

    async def shutdown(self) -> None:
        return


def _client(backend: PortabilityBackend) -> TestClient:
    return TestClient(
        create_app(
            settings_factory=Settings,
            backend=cast("MemoryBackend", cast("object", backend)),
        ),
    )


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {environ['ECHOMANCER_TOKEN']}"}


def _scope(tenant: str | None = None) -> dict[str, str]:
    return {
        "tenant_id": tenant or environ["ECHOMANCER_TENANT_ID"],
        "space_id": "personal",
        "agent_id": "vector",
        "session_id": "import",
        "user_id": "person-1",
        "visibility": "private_user",
    }


def test_export_reads_every_page_up_to_the_limit() -> None:
    # Given: 450 stored memories.
    backend = PortabilityBackend(
        stored=[_record(n, f"memory {n}") for n in range(450)],
    )
    client = _client(backend)
    # When: they are exported as Markdown with a limit of 300.
    response = client.post(
        "/v1/memories/export",
        headers=_auth(),
        json={"scope": _scope(), "format": "markdown", "limit": 300},
    )
    # Then: two pages are read, 300 come back, and the rest is said to exist.
    assert response.status_code == 200, response.text
    body = MemoryExportResponse.model_validate_json(response.text)
    assert (body.count, body.total, body.truncated) == (300, 450, True)
    assert body.media_type == "text/markdown"
    assert body.content.count("\n- ") == 300
    assert [request.page for request in backend.listed] == [1, 2]
    # And: the whole set fits under the default limit.
    whole = MemoryExportResponse.model_validate_json(
        client.post(
            "/v1/memories/export",
            headers=_auth(),
            json={"scope": _scope()},
        ).text,
    )
    assert (whole.count, whole.truncated) == (450, False)


def test_import_is_a_dry_run_first_then_writes_verbatim_with_provenance() -> None:
    # Given: pasted memories from another assistant.
    backend = PortabilityBackend(refuse="Third")
    client = _client(backend)
    payload = {
        "scope": _scope(),
        "content": "- First\n- Second\n- Third\n",
        "source": "claude",
    }
    # When: it is imported without saying dry_run.
    preview = client.post("/v1/memories/import", headers=_auth(), json=payload)
    # Then: nothing is written, and what would be is shown.
    assert preview.status_code == 200, preview.text
    shown = MemoryImportResponse.model_validate_json(preview.text)
    assert (shown.dry_run, shown.count) == (True, 3)
    assert backend.added == []
    # When: it is imported for real.
    done = MemoryImportResponse.model_validate_json(
        client.post(
            "/v1/memories/import",
            headers=_auth(),
            json=payload | {"dry_run": False},
        ).text,
    )
    # Then: each is one verbatim add stamped with its source; a refusal is listed.
    assert [request.content for request in backend.added] == ["First", "Second"]
    assert all(request.infer is False for request in backend.added)
    assert backend.added[0].metadata == {
        "imported": True,
        "import_source": "claude",
        "import_format": "markdown",
    }
    assert (done.count, done.failed) == (2, ["Third: refused"])
    assert done.items[0].memory_id == "new-1"


def test_import_drops_scope_keys_from_metadata_and_refuses_bad_input() -> None:
    backend = PortabilityBackend()
    client = _client(backend)
    line = {
        "type": "memory",
        "content": "x",
        "metadata": {"user_id": "someone-else", "topic": "t"},
    }
    body = MemoryImportResponse.model_validate_json(
        client.post(
            "/v1/memories/import",
            headers=_auth(),
            json={
                "scope": _scope(),
                "format": "echomancer-jsonl",
                "content": json.dumps(line),
            },
        ).text,
    )
    assert body.items[0].metadata["topic"] == "t"
    assert "user_id" not in body.items[0].metadata
    bad = client.post(
        "/v1/memories/import",
        headers=_auth(),
        json={"scope": _scope(), "format": "mcp-memory", "content": "nope"},
    )
    assert bad.status_code == 400
    other = client.post(
        "/v1/memories/export",
        headers=_auth(),
        json={"scope": _scope("another-tenant")},
    )
    assert other.status_code == 403
    unsigned = client.post("/v1/memories/export", json={"scope": _scope()})
    assert unsigned.status_code == 401
