"""ECHOMANCER pins the SDK's pre-0.7 write behaviour.

neo4j-agent-memory 0.7 turned ingest-time entity resolution on by default,
added one-time backfills that run on the first connect, and added schema
objects that connect() creates. ECHOMANCER keeps all three off until a
separate, tested change turns resolution on.
"""

from typing import TYPE_CHECKING, cast

import neo4j_agent_memory
import pytest
from neo4j_agent_memory.graph import queries
from neo4j_agent_memory.graph.schema import SchemaManager

from echomancer.sdk_client import (
    SDK_SCHEMA_ADDED_AFTER_0_5,
    PinnedSchemaManager,
    build_memory_settings,
)
from echomancer.settings import Settings

if TYPE_CHECKING:
    from neo4j_agent_memory.graph.client import Neo4jClient


NON_SECRET_TOKEN = "memory-token-sentinel"
NON_SECRET_READ_OPERATOR_TOKEN = "read-operator-token"
NON_SECRET_EXPORT_OPERATOR_TOKEN = "export-operator-token"
NON_SECRET_WRITE_OPERATOR_TOKEN = "write-operator-token"
NON_SECRET_ADMIN_OPERATOR_TOKEN = "admin-operator-token"
NON_SECRET_PASSWORD = "neo4j-password-sentinel"
NON_SECRET_API_KEY = "litellm-api-key-sentinel"


def sentinel_settings(
    neo4j_uri: str = "bolt://neo4j.local:7687",
    neo4j_username: str = "neo4j",
    neo4j_password: str = NON_SECRET_PASSWORD,
) -> Settings:
    return Settings(
        echomancer_token=NON_SECRET_TOKEN,
        echomancer_read_operator_token=NON_SECRET_READ_OPERATOR_TOKEN,
        echomancer_export_operator_token=NON_SECRET_EXPORT_OPERATOR_TOKEN,
        echomancer_write_operator_token=NON_SECRET_WRITE_OPERATOR_TOKEN,
        echomancer_admin_operator_token=NON_SECRET_ADMIN_OPERATOR_TOKEN,
        neo4j_uri=neo4j_uri,
        neo4j_username=neo4j_username,
        neo4j_password=neo4j_password,
        litellm_base_url="http://litellm.local/v1",
        litellm_api_key=NON_SECRET_API_KEY,
    )


def test_memory_settings_turn_resolution_and_backfills_off() -> None:
    sdk_settings = build_memory_settings(sentinel_settings())

    assert sdk_settings.resolution.resolve_on_ingest is False
    assert sdk_settings.schema_config.backfill_relation_types is False


def test_sdk_defaults_would_turn_them_on() -> None:
    # Guards the pin: if the SDK defaults ever flip back, the explicit
    # settings above are still the ones that decide.
    defaults = neo4j_agent_memory.MemorySettings()

    assert defaults.resolution.resolve_on_ingest is True
    assert defaults.schema_config.backfill_relation_types is True


def test_memory_client_connect_builds_the_pinned_schema_manager() -> None:
    # MemoryClient.connect() looks SchemaManager up in the package namespace.
    assert neo4j_agent_memory.SchemaManager is PinnedSchemaManager


class RecordingClient:
    """Stands in for Neo4jClient: nothing exists, every write is recorded."""

    def __init__(self) -> None:
        self.writes: list[str] = []

    async def check_constraint_exists(self, _name: str) -> bool:
        return False

    async def check_index_exists(self, _name: str) -> bool:
        return False

    async def execute_read(self, _query: str) -> list[dict[str, object]]:
        return []

    async def execute_write(self, query: str) -> list[dict[str, object]]:
        self.writes.append(query)
        return []


async def _schema_writes(manager_type: type[SchemaManager]) -> list[str]:
    client = RecordingClient()
    manager = manager_type(
        cast("Neo4jClient", cast("object", client)),
        backfill_relation_types=False,
    )
    await manager.setup_all()
    return client.writes


@pytest.mark.anyio
async def test_pinned_schema_setup_skips_post_0_5_objects_and_backfills() -> None:
    writes = await _schema_writes(PinnedSchemaManager)
    joined = "\n".join(writes)

    for name in SDK_SCHEMA_ADDED_AFTER_0_5:
        assert name not in joined, name
    assert queries.BACKFILL_RELATION_TYPE not in writes
    assert queries.BACKFILL_ENTITY_KEYS not in writes
    assert "SchemaMigration" not in joined
    # The 0.5.0 schema is still created.
    assert "entity_id" in joined
    assert "entity_name_idx" in joined
    assert "fact_embedding_idx" in joined


@pytest.mark.anyio
async def test_stock_schema_setup_creates_every_skipped_object() -> None:
    # Keeps SDK_SCHEMA_ADDED_AFTER_0_5 honest: each name is one the SDK
    # really creates, so a renamed index cannot slip past the pin.
    joined = "\n".join(await _schema_writes(SchemaManager))

    for name in SDK_SCHEMA_ADDED_AFTER_0_5:
        assert name in joined, name
