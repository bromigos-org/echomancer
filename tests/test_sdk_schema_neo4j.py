"""The SDK's connect() against a real Neo4j leaves the 0.5.0 schema alone.

Skipped unless ``ECHOMANCER_TEST_NEO4J_URI`` names a Neo4j the suite may write
to; CI's ``neo4j`` job starts one. Connecting runs the SDK's schema setup with
ECHOMANCER's settings, then checks that none of the objects the SDK added
after 0.5.0 exist and that no first-connect backfill ran.
"""

from os import environ
from typing import LiteralString

import pytest
from neo4j_agent_memory import MemoryClient
from neo4j_agent_memory.config.settings import Neo4jConfig
from neo4j_agent_memory.graph.client import Neo4jClient
from pydantic import SecretStr

from echomancer.sdk_client import SDK_SCHEMA_ADDED_AFTER_0_5, build_memory_settings
from echomancer.settings import Settings

_URI = environ.get("ECHOMANCER_TEST_NEO4J_URI", "")
_USER = environ.get("ECHOMANCER_TEST_NEO4J_USERNAME", "neo4j")
_PASSWORD = environ.get("ECHOMANCER_TEST_NEO4J_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not _URI,
    reason="set ECHOMANCER_TEST_NEO4J_URI to run against a real Neo4j",
)

NON_SECRET_TOKEN = "memory-token-sentinel"
NON_SECRET_API_KEY = "litellm-api-key-sentinel"


async def _read(query: LiteralString) -> list[dict[str, object]]:
    client = Neo4jClient(
        Neo4jConfig(uri=_URI, username=_USER, password=SecretStr(_PASSWORD)),
    )
    await client.connect()
    try:
        return await client.execute_read(query)
    finally:
        await client.close()


async def _names(query: LiteralString) -> set[str]:
    return {str(row["name"]) for row in await _read(query)}


@pytest.mark.anyio
async def test_connect_creates_only_the_0_5_schema_and_runs_no_backfill() -> None:
    # Operator tokens and LiteLLM are never contacted: connect() only builds
    # the embedder and extractor.
    settings = Settings(
        echomancer_token=NON_SECRET_TOKEN,
        echomancer_read_operator_token=NON_SECRET_TOKEN,
        echomancer_export_operator_token=NON_SECRET_TOKEN,
        echomancer_write_operator_token=NON_SECRET_TOKEN,
        echomancer_admin_operator_token=NON_SECRET_TOKEN,
        neo4j_uri=_URI,
        neo4j_username=_USER,
        neo4j_password=_PASSWORD,
        litellm_base_url="http://litellm.local/v1",
        litellm_api_key=NON_SECRET_API_KEY,
    )

    async with MemoryClient(build_memory_settings(settings)):
        pass

    constraints = await _names("SHOW CONSTRAINTS YIELD name")
    indexes = await _names("SHOW INDEXES YIELD name")

    # The 0.5.0 schema is there, so connect() really ran its setup.
    assert "entity_id" in constraints
    assert "entity_name_idx" in indexes
    assert not (constraints | indexes) & SDK_SCHEMA_ADDED_AFTER_0_5
    markers = await _read("MATCH (m:SchemaMigration) RETURN count(m) AS n")
    assert markers == [{"n": 0}]
