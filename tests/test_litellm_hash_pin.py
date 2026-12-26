"""litellm is installed only at one exact version, verified by sha256 hash.

litellm reaches the runtime through ``neo4j-agent-memory[litellm]``, whose extra
leaves it unversioned. pyproject.toml pins it exactly, uv.lock records the
sha256 of every artifact of that release (``uv sync --locked`` checks them), and
requirements.txt (``uv export``) carries the same hashes for
``pip install --require-hashes``. These tests keep the three in step.
"""

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import cast

# Standard library only, so the file also runs offline as
# ``python3 tests/test_litellm_hash_pin.py``, with no virtualenv or download.
ROOT = Path(__file__).resolve().parent.parent
SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
# PEP 508 name, optional extras, then the version specifiers up to any marker.
_NAME = r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*"
_EXTRAS_AND_SPECS = r"(?:\[(?P<extras>[^\]]*)\])?\s*(?P<specs>[^;]*)"
REQUIREMENT = re.compile(_NAME + _EXTRAS_AND_SPECS)
SPECIFIER = re.compile(r"^(?P<op>===|==|!=|~=|<=|>=|<|>)\s*(?P<version>\S+)$")


class Requirement:
    """The parts of a PEP 508 requirement these checks read."""

    def __init__(self, text: str) -> None:
        match = REQUIREMENT.match(text)
        assert match, f"not a requirement: {text!r}"
        self.name: str = re.sub(r"[-_.]+", "-", match["name"]).lower()
        self.extras: set[str] = {
            e.strip() for e in (match["extras"] or "").split(",") if e.strip()
        }
        self.specifiers: list[tuple[str, str]] = []
        for raw in match["specs"].split(","):
            if not raw.strip():
                continue
            spec = SPECIFIER.match(raw.strip())
            assert spec, f"bad specifier {raw!r} in {text!r}"
            self.specifiers.append((spec["op"], spec["version"]))


def _pyproject_deps() -> list[Requirement]:
    data = cast(
        "dict[str, dict[str, list[str]]]",
        tomllib.loads((ROOT / "pyproject.toml").read_text()),
    )
    return [Requirement(dep) for dep in data["project"]["dependencies"]]


def _declared(name: str) -> Requirement:
    matches = [req for req in _pyproject_deps() if req.name == name]
    assert len(matches) == 1, f"{name} must be declared exactly once"
    return matches[0]


EXACT_VERSION = re.compile(r"^\d+(?:\.\d+)*$")


def exact_pin(req: Requirement) -> str | None:
    """The version ``req`` pins with a single ``==``, or None if it floats."""
    if len(req.specifiers) != 1:
        return None
    operator, version = req.specifiers[0]
    if operator != "==" or not EXACT_VERSION.match(version):
        return None
    return version


def _pinned_version(name: str) -> str:
    version = exact_pin(_declared(name))
    assert version, f"{name} must be pinned with one exact ==, not a range"
    return version


def _lock_package(name: str) -> dict[str, object]:
    lock = cast(
        "dict[str, list[dict[str, object]]]",
        tomllib.loads((ROOT / "uv.lock").read_text()),
    )
    matches = [pkg for pkg in lock["package"] if pkg["name"] == name]
    assert len(matches) == 1, f"uv.lock must hold exactly one {name}"
    return matches[0]


def _lock_hashes(name: str) -> set[str]:
    pkg = _lock_package(name)
    artifacts = cast("list[dict[str, str]]", pkg.get("wheels", []))
    if "sdist" in pkg:
        artifacts = [*artifacts, cast("dict[str, str]", pkg["sdist"])]
    return {artifact["hash"] for artifact in artifacts}


def _requirements_entries() -> list[tuple[str, str, set[str]]]:
    """Parse requirements.txt into ``(name, requirement line, hashes)``."""
    text = (ROOT / "requirements.txt").read_text()
    entries: list[tuple[str, str, set[str]]] = []
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        lines = [
            line.strip().removesuffix("\\").strip()
            for line in block.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if not lines:
            continue
        head, *rest = lines
        hashes = {
            line.removeprefix("--hash=") for line in rest if line.startswith("--hash=")
        }
        entries.append((Requirement(head).name, head, hashes))
    return entries


def test_litellm_is_pinned_exactly_in_pyproject() -> None:
    req = _declared("litellm")
    assert len(req.specifiers) == 1, req.specifiers
    operator, version = req.specifiers[0]
    assert operator == "==", f"litellm pinned with {operator}, not =="
    assert exact_pin(req) == version, f"litellm=={version} is not one release"


def test_neo4j_agent_memory_carrying_litellm_is_pinned_exactly() -> None:
    req = _declared("neo4j-agent-memory")
    assert "litellm" in req.extras, req.extras
    assert len(req.specifiers) == 1, req.specifiers
    operator, version = req.specifiers[0]
    assert operator == "==", f"neo4j-agent-memory pinned with {operator}, not =="
    assert exact_pin(req) == version, version


FLOATING = [
    "litellm",
    "litellm>=1.111.1",
    "litellm~=1.111",
    "litellm==1.*",
    "litellm===1.111.1",
    "litellm==1.111.1,!=1.111.2",
    "litellm<2",
]


def test_exact_pin_refuses_every_floating_form() -> None:
    # The pin checks above rest on exact_pin; show it says no to each way a
    # requirement can float, and yes to the one exact form.
    for line in FLOATING:
        assert exact_pin(Requirement(line)) is None, line
    assert exact_pin(Requirement("litellm==1.111.1")) == "1.111.1"


def test_lock_holds_the_pinned_litellm_with_sha256_hashes() -> None:
    pkg = _lock_package("litellm")
    assert pkg["version"] == _pinned_version("litellm")
    assert pkg["source"] == {"registry": "https://pypi.org/simple"}
    hashes = _lock_hashes("litellm")
    assert hashes, "uv.lock must record litellm's artifact hashes"
    assert all(SHA256.match(h) for h in hashes), hashes


def test_requirements_litellm_line_is_exact_and_hashed_like_the_lock() -> None:
    litellm = [(h, x) for name, h, x in _requirements_entries() if name == "litellm"]
    assert len(litellm) == 1, "requirements.txt must list litellm exactly once"
    head, hashes = litellm[0]
    assert head == f"litellm=={_pinned_version('litellm')}"
    assert hashes == _lock_hashes("litellm")


def test_every_requirement_is_exact_and_hashed() -> None:
    # pip's --require-hashes refuses the whole file if any line lacks a hash.
    entries = _requirements_entries()
    assert entries
    for name, head, hashes in entries:
        operators = [op for op, _ in Requirement(head).specifiers]
        assert operators == ["=="], f"{name}: {head}"
        assert hashes, f"{name} has no --hash"
        assert all(SHA256.match(h) for h in hashes), name


EXPORT_ARGS = [
    "export",
    "--frozen",
    "--no-dev",
    "--no-emit-project",
    "--format",
    "requirements.txt",
    "-o",
    "requirements.txt",
]


def test_requirements_is_the_current_export_of_the_lock() -> None:
    # Hashes for pip users go stale the moment uv.lock moves without a re-export.
    # ``uv export --frozen`` reads only uv.lock: no network, no interpreter.
    # Render to stdout, not over the tracked file, and compare below the header,
    # whose command line names the output path only when -o is given.
    uv = shutil.which("uv")
    assert uv, "uv must be on PATH (CI runs pytest through uv run)"
    result = subprocess.run(  # noqa: S603 -- fixed argv, uv from PATH
        [uv, *EXPORT_ARGS[:-2], "--quiet"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        env={"UV_OFFLINE": "1", "PATH": str(Path(uv).parent)},
    )
    header = (
        "# This file was autogenerated by uv via the following command:\n"
        f"#    uv {' '.join(EXPORT_ARGS)}\n"
    )
    exported = result.stdout.split("\n", 2)[2]
    current = (ROOT / "requirements.txt").read_text()
    assert current == header + exported, (
        "requirements.txt is stale: run uv " + " ".join(EXPORT_ARGS)
    )


if __name__ == "__main__":
    for test in [
        test_litellm_is_pinned_exactly_in_pyproject,
        test_neo4j_agent_memory_carrying_litellm_is_pinned_exactly,
        test_exact_pin_refuses_every_floating_form,
        test_lock_holds_the_pinned_litellm_with_sha256_hashes,
        test_requirements_litellm_line_is_exact_and_hashed_like_the_lock,
        test_every_requirement_is_exact_and_hashed,
    ]:
        test()
        _ = sys.stdout.write(f"ok {test.__name__}\n")
