# Development & contributing

## Setup

ECHOMANCER targets **Python 3.13** and uses [uv](https://docs.astral.sh/uv/).
`.python-version` pins uv (locally and in CI) to 3.13, the runtime image's
interpreter; without it uv resolves the newest CPython, and dependencies without
wheels for it (e.g. `fastuuid` on 3.15) fail to build.

```bash
uv sync                 # install runtime + dev dependencies from uv.lock
uv run pytest -q        # about 600 tests, under half a minute
```

There is no Makefile — every task is a `uv run` command.

## The four CI gates — run all four before pushing

CI (`.github/workflows/ci.yml`) runs these in order, then builds the Docker
image. **All four must pass.** They are independent — `ruff check` passing does
**not** mean `ruff format --check` passes (lint rules vs. code formatting are
separate gates, and this has bitten PRs before):

```bash
uv run ruff check            # 1. lint
uv run ruff format --check   # 2. formatting  (SEPARATE from ruff check)
uv run basedpyright          # 3. types — must be 0 errors / 0 warnings
uv run pytest -q             # 4. tests
```

One-liner before every push:

```bash
uv run ruff check && uv run ruff format --check && uv run basedpyright && uv run pytest -q
```

To auto-fix the first two: `uv run ruff check --fix` and `uv run ruff format`.

## Tests

`uv run pytest -q` runs the full suite green with no extra environment. Running a
**single file in isolation** may fail on the required operator tokens (the suite
relies on them being present); supply them for isolated runs:

```bash
ECHOMANCER_READ_OPERATOR_TOKEN=x ECHOMANCER_EXPORT_OPERATOR_TOKEN=x \
ECHOMANCER_WRITE_OPERATOR_TOKEN=x ECHOMANCER_ADMIN_OPERATOR_TOKEN=x \
  uv run pytest tests/test_long_term_context.py -q
```

`tests/test_records_neo4j.py` runs the typed-record store and the privacy
erasure of records against a real Neo4j. It is skipped unless
`ECHOMANCER_TEST_NEO4J_URI` is set; CI's `neo4j` job runs it against a
`neo4j:5.26` service container. Locally:

```bash
docker run -d --rm --name echomancer-test-neo4j -p 127.0.0.1:7687:7687 \
  -e NEO4J_AUTH=neo4j/test-password neo4j:5.26
ECHOMANCER_TEST_NEO4J_URI=bolt://127.0.0.1:7687 \
ECHOMANCER_TEST_NEO4J_PASSWORD=test-password \
  uv run pytest -q tests/test_records_neo4j.py
docker stop echomancer-test-neo4j
```

Each test writes under its own random tenant and deletes it afterwards.

`tests/conftest.py` opts the suite out of the auto-loaded default config so tests
exercise features over the clean, code-default baseline; a test that needs a
config sets `ECHOMANCER_CONFIG_FILE` itself.

## Hash-pinned litellm

litellm reaches the runtime through `neo4j-agent-memory[litellm]`, whose extra
leaves it unversioned. To keep a new or tampered upload from being installed
silently, it is pinned in three places that must agree:

- `pyproject.toml` declares `litellm==<version>`, an exact pin with no range;
- `uv.lock` records the sha256 of every litellm artifact, and `uv sync --locked`
  (CI and the Docker image) refuses a download whose hash differs;
- `requirements.txt`, exported from the lock, carries the same
  `--hash=sha256:` lines for `pip install --require-hashes -r requirements.txt`.

`tests/test_litellm_hash_pin.py` fails when they drift. It uses only the
standard library, so it also runs offline without a virtualenv:
`python3 tests/test_litellm_hash_pin.py`. To move litellm to a
new version, after reading its release notes:

```bash
# edit the litellm==<version> line in pyproject.toml, then
uv lock
uv export --frozen --no-dev --no-emit-project --format requirements.txt -o requirements.txt
uv run pytest -q tests/test_litellm_hash_pin.py
```

Run the same `uv export` after any change to `uv.lock` so `requirements.txt`
stays current for pip users; under pytest the test file also re-runs that export
offline and fails when `requirements.txt` differs from it.

## Running ECHOMANCER locally

ECHOMANCER needs Neo4j and an OpenAI-compatible LLM + embedding endpoint. This
repo's [`compose.yaml`](../compose.yaml) brings both Neo4j and ECHOMANCER up; see
[getting-started.md](getting-started.md). The sibling
[`echomancer-bench`](https://github.com/bromigos-org/echomancer-bench) harness ships
a build-from-source variant in `stack/compose.yaml`. For a production-shaped
setup, see [operations.md](operations.md).

## Adding a feature

ECHOMANCER's read/write quality features follow one pattern — the reason changes
compose cleanly and stay measurable:

1. **Add a flag, default-off, in `settings.py`** (`echomancer_x_enabled: bool = False`).
   Off must be **byte-identical** to the prior behavior.
2. **Wire it in gated**, in the write path (`fact_extraction`/`entity_graph`/…) or
   read path (`context_assembly`/`backend`/a new module like `reranker.py` or
   `sufficiency.py` — mirror an existing one). Read-path features that make an LLM
   call must **degrade gracefully** (fall back to the simpler path, log a warning,
   never block the read).
3. **Route it, don't stack it.** Features that only help some queries belong in the
   route table (`query_router` / `RouteDecision`), not enabled globally —
   enabling every good feature at once *regressed* the score (see the composition
   principle in [CAPABILITIES.md](CAPABILITIES.md)).
4. **Test it** — a pure unit test for any algebra, a gating test (off = no-op), and
   an end-to-end test through the read/write path. Keep basedpyright at 0 warnings.
5. **Measure it** before claiming anything (below), and document it in
   [CAPABILITIES.md](CAPABILITIES.md) + [configuration.md](configuration.md).
6. If it ships to the preferred config, add it to `configs/default.yaml`; either
   way it gets a `configs/runs/runN.yaml`.

## Measuring a change

Quality is measured, not asserted. Run the change through
[`echomancer-bench`](https://github.com/bromigos-org/echomancer-bench) on LOCOMO or
LongMemEval with the official judges, flag-gated and A/B'd against the frozen
gate, and record the result — **kept and rejected alike** — in
[BENCHMARKS.md](BENCHMARKS.md). Guardrails learned the hard way:

- **Measure at comparable n and judge/protocol** before any "beats X" claim (a
  subset headline that looks like a win can vanish at full scale).
- **Watch the noise floor** — small deltas on a saturated benchmark are noise.
- **Report negative results.** The record keeps rejected features (recall filter,
  bridge traversal, coverage budget, entity-grouped rendering) on purpose.

## Conventions

- **Formatting & types are enforced** — `ruff format` and `basedpyright` in strict
  mode (0 warnings). Fully type-annotated; no implicit `Any`.
- **Docstrings explain *why*.** Match the surrounding code's density and idiom;
  cite the paper or the measured finding behind a non-obvious choice.
- **Safe by default.** New features are flags, off in code, byte-identical when
  off. Nothing that costs money or latency (extraction, LLM read steps) is on in
  code; a config file turns it on. The shipped `configs/default.yaml`, loaded
  unless `ECHOMANCER_CONFIG_FILE` says otherwise, turns on fact extraction, the
  entity graph, adaptive routing and Chain-of-Note, which call the configured
  chat model.
- **Redaction and scope are non-negotiable.** Anything reaching a prompt is
  scope-re-checked and redacted; provenance and hidden reasoning never leak into
  recall.

## Pull requests

- Branch off `main`.
- All four gates green locally first.
- **Docs are part of done** — update the README and the relevant `docs/` page in
  the same PR as the change.

## Project layout

See [architecture.md](architecture.md) for the layer diagram and the full module
map (gateway → policy → orchestration → SDK/store).
