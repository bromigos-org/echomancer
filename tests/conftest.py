"""Opt the test suite out of the auto-loaded default config.

ECHOMANCER auto-loads ``configs/default.yaml`` (the Run 18 stack) when
``ECHOMANCER_CONFIG_FILE`` is unset, so out of the box it runs its best config.
Tests exercise features in isolation over the safe code-default baseline, so
disable the auto-load here (empty string = opt out). A test that needs a config
sets ``ECHOMANCER_CONFIG_FILE`` itself.
"""

from os import environ

import pytest

# Settings with no default. Set them before any test module builds its
# settings, so every fixture shares one tenant id and one pair of models.
_ = environ.setdefault("ECHOMANCER_TENANT_ID", "acme")
_ = environ.setdefault("ECHOMANCER_LLM", "openai/gpt-4o-mini")
_ = environ.setdefault("ECHOMANCER_EMBEDDING", "text-embedding-3-small")
_ = environ.setdefault("ECHOMANCER_EMBEDDING_DIMENSIONS", "1536")


@pytest.fixture(autouse=True)
def _no_default_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ECHOMANCER_CONFIG_FILE", "")
