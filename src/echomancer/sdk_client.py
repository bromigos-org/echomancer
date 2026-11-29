"""Structural typing and construction for the neo4j-agent-memory client.

Everything ECHOMANCER assumes about the SDK client lives here: the protocol
shapes of the short-term/long-term/reasoning surfaces and the optional
capability protocols probed with ``isinstance`` at call time, plus the
builders that map ECHOMANCER :class:`~echomancer.settings.Settings` onto SDK
configuration and the small handle helpers (graph write access, embedding,
graph export conversion) that adapt SDK objects for the backend.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import (
    Final,
    Literal,
    Protocol,
    Self,
    TypedDict,
    cast,
    override,
    runtime_checkable,
)
from uuid import UUID

import neo4j_agent_memory
from neo4j_agent_memory import MemoryConfig, MemorySettings, Neo4jConfig
from neo4j_agent_memory.config.settings import ResolutionConfig, SchemaConfig
from neo4j_agent_memory.graph.schema import SchemaManager
from neo4j_agent_memory.llm.adapters.litellm import (
    LiteLLMEmbeddingProvider,
    LiteLLMProvider,
)
from neo4j_agent_memory.memory.long_term import EntityType
from neo4j_agent_memory.memory.reasoning import ReasoningStep as SdkReasoningStep
from neo4j_agent_memory.memory.reasoning import ReasoningTrace as SdkReasoningTrace
from neo4j_agent_memory.memory.reasoning import ToolCall, ToolCallStatus, ToolStats
from neo4j_agent_memory.schema.models import EntityRef
from pydantic import SecretStr

from echomancer.backend_protocols import BackendCapabilityUnavailable
from echomancer.json_redaction import json_object, redacted_object
from echomancer.models import (
    EntityRecord,
    FactRecord,
    GraphExportNode,
    GraphExportRelationship,
    GraphExportRequest,
    GraphExportResponse,
    JsonObject,
    JsonValue,
    PreferenceRecord,
)
from echomancer.settings import Settings

_MEMORY_WRITE_UNAVAILABLE_DETAIL: Final[str] = "SDK graph writes are unavailable."


class MemoryConfigKwargs(TypedDict, total=False):
    multi_tenant: bool
    write_mode: Literal["sync", "buffered"]
    max_pending: int
    conversation_ttl_days: int | None
    audit_read: bool
    fact_deduplication_enabled: bool
    trace_embedding_enabled: bool


class MemoryClientFactory(Protocol):
    def __call__(self, settings: MemorySettings) -> "MemoryClientContext": ...


class ShortTermMemory(Protocol):
    async def add_message(  # noqa: PLR0913
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_identifier: str,
        metadata: dict[str, str],
        extract_entities: bool,
        extract_relations: bool,
    ) -> object: ...

    async def get_context(
        self,
        query: str,
        *,
        session_id: str,
        max_messages: int,
        metadata_filters: dict[str, str],
    ) -> str: ...


class LongTermFactMemory(Protocol):
    async def search_entities(
        self,
        query: str,
        *,
        entity_types: list[EntityType | str] | None = None,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> object: ...

    async def search_facts(
        self,
        query: str,
        *,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> object: ...

    async def search_preferences(
        self,
        query: str,
        *,
        category: str | None = None,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> object: ...

    async def add_entity(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        name: str,
        entity_type: EntityType | str,
        *,
        subtype: str | None = None,
        description: str | None = None,
        aliases: list[str] | None = None,
        attributes: JsonObject | None = None,
        resolve: bool = True,
        generate_embedding: bool = True,
        deduplicate: bool = True,
        geocode: bool = True,
        enrich: bool = True,
        coordinates: tuple[float, float] | None = None,
        metadata: JsonObject | None = None,
    ) -> object: ...

    async def add_fact(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        subject: str,
        predicate: str,
        obj: str,
        *,
        confidence: float = 1.0,
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        generate_embedding: bool = True,
        metadata: JsonObject | None = None,
    ) -> object: ...

    async def add_preference(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        category: str,
        preference: str,
        *,
        context: str | None = None,
        confidence: float = 1.0,
        generate_embedding: bool = True,
        metadata: JsonObject | None = None,
        user_identifier: str | None = None,
        applies_to: object | None = None,
    ) -> object: ...

    async def get_context(self, query: str, *, max_items: int) -> str: ...


class LongTermMemory(Protocol):
    async def search_entities(
        self,
        query: str,
        *,
        entity_types: list[EntityType | str] | None = None,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> list[EntityRecord]: ...

    async def search_facts(
        self,
        query: str,
        *,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> list[FactRecord]: ...

    async def search_preferences(
        self,
        query: str,
        *,
        category: str | None = None,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> list[PreferenceRecord]: ...

    async def add_entity(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        name: str,
        entity_type: EntityType | str,
        *,
        subtype: str | None = None,
        description: str | None = None,
        aliases: list[str] | None = None,
        attributes: JsonObject | None = None,
        resolve: bool = True,
        generate_embedding: bool = True,
        deduplicate: bool = True,
        geocode: bool = True,
        enrich: bool = True,
        coordinates: tuple[float, float] | None = None,
        metadata: JsonObject | None = None,
    ) -> EntityRecord: ...

    async def add_fact(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        subject: str,
        predicate: str,
        obj: str,
        *,
        confidence: float = 1.0,
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        generate_embedding: bool = True,
        metadata: JsonObject | None = None,
    ) -> FactRecord: ...

    async def add_preference(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        category: str,
        preference: str,
        *,
        context: str | None = None,
        confidence: float = 1.0,
        generate_embedding: bool = True,
        metadata: JsonObject | None = None,
        user_identifier: str | None = None,
        applies_to: object | None = None,
    ) -> PreferenceRecord: ...

    async def get_preferences_for(
        self,
        user_identifier: str,
        *,
        applies_to: object | None = None,
        active_only: bool = True,
        as_of: datetime | None = None,
    ) -> list[PreferenceRecord]: ...

    async def get_facts_about(
        self,
        subject: str,
        *,
        limit: int = 100,
    ) -> list[FactRecord]: ...

    async def link_entity_to_message(  # noqa: PLR0913 - Mirrors SDK API.
        self,
        entity: EntityRecord | UUID,
        message_id: UUID | str,
        *,
        confidence: float = 1.0,
        start_pos: int | None = None,
        end_pos: int | None = None,
        context: str | None = None,
    ) -> bool: ...

    async def link_entity_to_extractor(
        self,
        entity: EntityRecord | UUID,
        extractor_name: str,
        *,
        confidence: float = 1.0,
        extraction_time_ms: float | None = None,
    ) -> bool: ...

    async def get_context(self, query: str, *, max_items: int) -> str: ...


class ReasoningMemory(Protocol):
    async def get_context(self, query: str, *, max_traces: int) -> str: ...
    async def start_trace(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        session_id: str,
        task: str,
        *,
        generate_embedding: bool,
        metadata: JsonObject | None,
        triggered_by_message_id: str | None,
        user_identifier: str,
    ) -> SdkReasoningTrace: ...
    async def add_step(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        trace_id: UUID,
        *,
        thought: None,
        action: str | None,
        observation: str | None,
        generate_embedding: bool,
        metadata: JsonObject | None,
    ) -> SdkReasoningStep: ...
    async def record_tool_call(  # noqa: PLR0913 - Mirrors neo4j-agent-memory SDK API.
        self,
        step_id: UUID,
        tool_name: str,
        arguments: JsonObject,
        *,
        result: JsonValue | None,
        status: ToolCallStatus,
        duration_ms: int | None,
        error: str | None,
        message_id: str | None,
        touched_entities: list[EntityRef],
    ) -> ToolCall: ...
    async def complete_trace(
        self,
        trace_id: UUID,
        *,
        outcome: str | None,
        success: bool | None,
        generate_step_embeddings: bool,
    ) -> SdkReasoningTrace: ...
    async def list_traces(
        self,
        *,
        session_id: str | None = None,
        success_only: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SdkReasoningTrace]: ...
    async def get_trace(self, trace_id: UUID | str) -> SdkReasoningTrace | None: ...
    async def get_trace_with_steps(
        self,
        trace_id: UUID,
    ) -> SdkReasoningTrace | None: ...
    async def get_similar_traces(
        self,
        task: str,
        *,
        limit: int = 5,
        success_only: bool = True,
        threshold: float = 0.7,
    ) -> list[SdkReasoningTrace]: ...
    async def search_steps(
        self,
        query: str,
        *,
        limit: int = 10,
        success_only: bool = True,
        threshold: float = 0.7,
    ) -> Sequence[object]: ...
    async def get_tool_stats(
        self,
        tool_name: str | None = None,
    ) -> list[ToolStats]: ...


class CypherQuery(Protocol):
    async def cypher(
        self,
        query: str,
        params: dict[str, JsonValue] | None = None,
    ) -> list[JsonObject]: ...


class MemoryClientContext(Protocol):
    @property
    def short_term(self) -> ShortTermMemory: ...
    @property
    def long_term(self) -> LongTermFactMemory: ...
    @property
    def reasoning(self) -> ReasoningMemory: ...
    @property
    def query(self) -> CypherQuery: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None: ...


@runtime_checkable
class StatsCapableMemoryClient(Protocol):
    def get_stats(self) -> Awaitable[object]: ...


@runtime_checkable
class BufferFlushCapableMemoryClient(Protocol):
    def flush(self) -> Awaitable[object]: ...


@runtime_checkable
class BufferPendingCapableMemoryClient(Protocol):
    def wait_for_pending(self) -> Awaitable[object]: ...


@runtime_checkable
class BufferErrorCapableMemoryClient(Protocol):
    @property
    def write_errors(self) -> Sequence[object]: ...


class GraphNodeLike(Protocol):
    id: str
    labels: Sequence[str]
    properties: object


class GraphRelationshipLike(Protocol):
    id: str
    type: str
    from_node: str
    to_node: str
    properties: object


class MemoryGraphLike(Protocol):
    nodes: Sequence[GraphNodeLike]
    relationships: Sequence[GraphRelationshipLike]
    metadata: object


@runtime_checkable
class GraphCapableMemoryClient(Protocol):
    def get_graph(
        self,
        *,
        memory_types: list[Literal["short_term", "long_term", "reasoning"]] | None,
        session_id: str | None,
        include_embeddings: bool,
        limit: int,
    ) -> Awaitable[MemoryGraphLike]: ...


@runtime_checkable
class GraphWriteQuery(Protocol):
    def execute_write(
        self,
        query: str,
        parameters: dict[str, JsonValue] | None = None,
    ) -> Awaitable[list[JsonObject]]: ...


@runtime_checkable
class TextEmbedder(Protocol):
    def embed(self, text: str) -> Awaitable[list[float]]: ...


_EMBEDDING_MAX_CHARS: Final[int] = 30_000


class _TruncatingEmbedding(LiteLLMEmbeddingProvider):
    """LiteLLMEmbeddingProvider that pre-truncates texts to 30 000 chars.

    Some hosted embedding models reject inputs over 8 192 tokens. LiteLLM's
    ``truncate`` kwarg is silently dropped for the
    ``openai`` provider prefix, so we pre-truncate at the character level
    (30 000 chars ≈ 7 500 tokens at ~4 chars/token, safely under the limit).
    Inheriting from LiteLLMEmbeddingProvider ensures isinstance checks against
    the EmbeddingProvider Protocol pass across all Python 3.12+ versions.
    """

    @override
    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return await super().embed([t[:_EMBEDDING_MAX_CHARS] for t in texts])

    @override
    async def embed_one(self, text: str) -> list[float]:
        return await super().embed_one(text[:_EMBEDDING_MAX_CHARS])


def litellm_extra_body(settings: Settings) -> JsonObject | None:
    """Extra JSON for the body of every LiteLLM request; None adds nothing."""
    if settings.echomancer_litellm_no_log:
        return {"no-log": True}
    return None


def fact_extraction_extra_body(settings: Settings) -> JsonObject | None:
    """Extra JSON for the extraction call: no-log plus, when asked, thinking off.

    ``ECHOMANCER_FACT_EXTRACTION_DISABLE_THINKING`` adds the vLLM chat-template
    switch ``chat_template_kwargs.enable_thinking=false`` to this one call, so a
    hybrid-reasoning model answers the structured output directly instead of
    spending the completion budget on reasoning. Both flags off returns None,
    so the request body is byte-identical.
    """
    body = litellm_extra_body(settings)
    if not settings.echomancer_fact_extraction_disable_thinking:
        return body
    return {**(body or {}), "chat_template_kwargs": {"enable_thinking": False}}


# Entity resolution stays off on purpose, and the SDK may not migrate the graph
# on connect. neo4j-agent-memory 0.7 turned ingest-time entity resolution on
# by default (merged entities, alias lists, pending SAME_AS edges) and added
# one-time backfills that rewrite existing RELATED_TO edges and :Entity lookup
# keys on the first connect. ECHOMANCER keeps its pre-0.7 write behaviour
# until a separate, tested change turns resolution on. Both values are pinned
# here, not left to SDK defaults; tests/test_sdk_write_behaviour.py proves it.
RESOLVE_ON_INGEST: Final[bool] = False
BACKFILL_RELATION_TYPES: Final[bool] = False

# Schema objects the SDK's connect() creates that 0.5.0 did not: the 0.7
# entity-resolution blocking indexes and the ontology store's constraints and
# index. With resolution off nothing reads them, so PinnedSchemaManager skips
# them and the production graph keeps the 0.5.0 schema.
SDK_SCHEMA_ADDED_AFTER_0_5: Final[frozenset[str]] = frozenset(
    {
        "entity_name_key_idx",
        "entity_name_key_text_idx",
        "entity_surface_keys_idx",
        "ontology_id",
        "ontology_lock_id",
        "ontology_name_idx",
        "ontology_version_id",
    }
)


class PinnedSchemaManager(SchemaManager):
    """The SDK schema setup without the objects added after 0.5.0."""

    @override
    async def _create_constraint(
        self,
        constraint_name: str,
        label: str,
        property_name: str,
    ) -> None:
        if constraint_name in SDK_SCHEMA_ADDED_AFTER_0_5:
            return
        await super()._create_constraint(constraint_name, label, property_name)

    @override
    async def _create_index(
        self,
        index_name: str,
        label: str,
        property_name: str,
        *,
        text: bool = False,
    ) -> None:
        if index_name in SDK_SCHEMA_ADDED_AFTER_0_5:
            return
        await super()._create_index(index_name, label, property_name, text=text)


def pin_sdk_schema_manager() -> None:
    """Make ``MemoryClient.connect()`` build :class:`PinnedSchemaManager`.

    The SDK has no setting for which indexes connect() creates: it builds the
    ``SchemaManager`` named in the ``neo4j_agent_memory`` package namespace.
    Rebinding that name is the only seam, so this runs once at import and
    covers every client in the process.
    """
    neo4j_agent_memory.SchemaManager = PinnedSchemaManager


pin_sdk_schema_manager()


def build_memory_settings(settings: Settings) -> MemorySettings:
    return MemorySettings(
        backend="bolt",
        neo4j=Neo4jConfig(
            uri=settings.neo4j_uri,
            username=settings.neo4j_username,
            password=SecretStr(settings.neo4j_password),
            max_connection_pool_size=settings.neo4j_max_connection_pool_size,
        ),
        # The SDK drops None-valued extra kwargs, so with no-log off its
        # LiteLLM calls are unchanged.
        llm=LiteLLMProvider(
            settings.echomancer_llm,
            api_base=settings.litellm_base_url,
            api_key=settings.litellm_api_key,
            extra_body=litellm_extra_body(settings),
        ),
        embedding=_TruncatingEmbedding(
            litellm_embedding_model(settings.echomancer_embedding),
            dimensions=settings.echomancer_embedding_dimensions,
            api_base=settings.litellm_base_url,
            api_key=settings.litellm_api_key,
            extra_body=litellm_extra_body(settings),
        ),
        memory=build_memory_config(settings),
        resolution=ResolutionConfig(resolve_on_ingest=RESOLVE_ON_INGEST),
        schema_config=SchemaConfig(backfill_relation_types=BACKFILL_RELATION_TYPES),
    )


def build_memory_config(settings: Settings) -> MemoryConfig:
    config = MemoryConfigKwargs(multi_tenant=True)
    supported_fields = MemoryConfig.model_fields
    if "write_mode" in supported_fields:
        config["write_mode"] = settings.echomancer_write_mode
    if "max_pending" in supported_fields:
        config["max_pending"] = settings.echomancer_max_pending
    if "conversation_ttl_days" in supported_fields:
        config["conversation_ttl_days"] = settings.echomancer_conversation_ttl_days
    if "audit_read" in supported_fields:
        config["audit_read"] = settings.echomancer_audit_read
    if "fact_deduplication_enabled" in supported_fields:
        config["fact_deduplication_enabled"] = (
            settings.echomancer_fact_deduplication_enabled
        )
    if "trace_embedding_enabled" in supported_fields:
        config["trace_embedding_enabled"] = settings.echomancer_trace_embedding_enabled
    return MemoryConfig(**config)


def litellm_embedding_model(model: str) -> str:
    if "/" in model:
        return model
    return f"openai/{model}"


def memory_client_context(client: object) -> MemoryClientContext:
    return cast("MemoryClientContext", client)


class SharedMemoryClient:
    """One connected SDK client per process, borrowed by every request.

    ``MemoryClient`` is built to be opened once: ``connect()`` creates a Neo4j
    driver (its own connection pool), runs the SDK's schema setup (about 34
    ``CREATE ... IF NOT EXISTS`` / ``SHOW`` queries) and validates the vector
    index, and ``close()`` tears the driver down again. Opening one per request
    paid all of that on every read and write and never reused a pooled
    connection. This holder opens the client on first use (or at startup via
    :meth:`acquire`), hands the same connected client to every borrower, and
    closes it once at shutdown.

    A failed open is not cached: the next borrower retries, as a per-request
    client would have. The SDK's memory surfaces keep no per-call state, so
    concurrent requests share the client the way they share its driver pool.
    """

    def __init__(self, open_client: Callable[[], MemoryClientContext]) -> None:
        self._open_client: Callable[[], MemoryClientContext] = open_client
        self._context: MemoryClientContext | None = None
        self._client: MemoryClientContext | None = None
        self._lock: asyncio.Lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def acquire(self) -> MemoryClientContext:
        """Return the connected client, opening it if this is the first use."""
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is None:
                context = self._open_client()
                self._client = await context.__aenter__()
                self._context = context
            return self._client

    def borrow(self) -> MemoryClientContext:
        """An ``async with`` handle that yields the shared client, never closing it."""
        # Typed as the client because ``async with`` yields the shared client
        # itself; call sites stay ``async with self._memory_client() as client``.
        handle = cast("object", _BorrowedMemoryClient(self))
        return cast("MemoryClientContext", handle)

    async def close(self) -> None:
        """Close the shared client (process shutdown); a later borrow reopens."""
        async with self._lock:
            context = self._context
            self._context = None
            self._client = None
        if context is not None:
            await context.__aexit__(None, None, None)


class _BorrowedMemoryClient:
    def __init__(self, shared: SharedMemoryClient) -> None:
        self._shared: SharedMemoryClient = shared

    async def __aenter__(self) -> MemoryClientContext:
        return await self._shared.acquire()

    async def __aexit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)


def graph_write_query(client: MemoryClientContext) -> GraphWriteQuery:
    """Acquire the graph write handle used by memory update and delete.

    The runtime-protocol ``isinstance`` check alone is too strict for the
    installed SDK: since Python 3.12 it resolves members with
    ``inspect.getattr_static``, and ``neo4j-agent-memory==0.5.0`` returns a
    ``client.graph`` proxy that forwards ``execute_write`` to the same driver
    the read routes use only through dynamic ``__getattr__`` delegation. Fall
    back to a duck-typed check so that proxy stays usable.
    """
    graph: object = getattr(client, "graph", None)
    if isinstance(graph, GraphWriteQuery):
        return graph
    execute_write: object = getattr(graph, "execute_write", None)
    if graph is not None and callable(execute_write):
        return cast("GraphWriteQuery", graph)
    raise BackendCapabilityUnavailable(_MEMORY_WRITE_UNAVAILABLE_DETAIL)


async def memory_embedding(
    client: MemoryClientContext,
    text: str,
) -> list[JsonValue] | None:
    embedder: object = getattr(client.long_term, "embedder", None)
    if not isinstance(embedder, TextEmbedder):
        return None
    return [float(item) for item in await embedder.embed(text)]


def graph_export_response(
    request: GraphExportRequest,
    graph: MemoryGraphLike,
) -> GraphExportResponse:
    return GraphExportResponse(
        scope=request.scope,
        nodes=[_graph_export_node(node) for node in graph.nodes],
        relationships=[
            _graph_export_relationship(relationship)
            for relationship in graph.relationships
        ],
        metadata=redacted_object(json_object(graph.metadata)),
    )


def _graph_export_node(node: GraphNodeLike) -> GraphExportNode:
    return GraphExportNode(
        id=node.id,
        labels=list(node.labels),
        properties=redacted_object(json_object(node.properties)),
    )


def _graph_export_relationship(
    relationship: GraphRelationshipLike,
) -> GraphExportRelationship:
    return GraphExportRelationship(
        id=relationship.id,
        type=relationship.type,
        from_node=relationship.from_node,
        to_node=relationship.to_node,
        properties=redacted_object(json_object(relationship.properties)),
    )
