from collections.abc import Sequence

from echomancer.models import JsonValue

type CypherParameters = dict[str, JsonValue]


def vector_parameter(vector: Sequence[float]) -> list[JsonValue]:
    return list(vector)
