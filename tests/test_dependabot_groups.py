"""Dependabot's uv minor/patch updates come in small groups that cover the lock.

Until 2026-12-28 every minor and patch update of the uv ecosystem went into one
group, ``uv-minor-and-patch``. Two scheduled runs in a row failed part way
through it, so the group is split by the first character of the package name.
Dependabot puts a dependency into the first group whose patterns match it
("If a dependency matches more than one rule, it's included in the first group
that it matches": GitHub's Dependabot options reference, "groups", read
2026-12-28 from github/docs main,
content/code-security/reference/supply-chain-security/dependabot-options-reference.md);
these tests keep the split groups disjoint, keep every package of uv.lock in
exactly one of them, and keep the rest of the configuration as it was.

The standalone command reads the block YAML subset used by this file.
Pytest compares its result with PyYAML, which is already installed by CI.
"""

import fnmatch
import json
import re
import subprocess
import sys
import tomllib
from collections import deque
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / ".github" / "dependabot.yml"
LOCK = ROOT / "uv.lock"
SPLIT_PREFIX = "uv-minor-and-patch-"
FIRST_CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"
SCHEDULE = {
    "interval": "weekly",
    "day": "monday",
    "time": "06:00",
    "timezone": "America/Los_Angeles",
}

type Obj = dict[str, object]


def _scalar(value: str) -> object:
    if value.startswith("[") and value.endswith("]"):
        return [_scalar(item.strip()) for item in value[1:-1].split(",")]
    if value.startswith('"') or value.isdecimal():
        return cast("object", json.loads(value))
    assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_/-]*", value), value
    return value


def _block(lines: deque[tuple[int, str]], indent: int) -> object:
    # The only block sequence is the list of update mappings.
    if lines and lines[0] == (indent, "-"):
        entries: list[object] = []
        while lines and lines[0] == (indent, "-"):
            _ = lines.popleft()
            assert lines
            assert lines[0][0] == indent + 2
            entries.append(_block(lines, indent + 2))
        return entries

    mapping: Obj = {}
    while lines and lines[0][0] == indent:
        _, line = lines.popleft()
        match = re.fullmatch(r"([a-z][a-z0-9-]*):(?: (.+))?", line)
        assert match is not None, line
        key, value = match.groups()
        assert key not in mapping, f"Duplicate key: {key}"
        if value is None:
            assert lines, line
            assert lines[0][0] == indent + 2, line
            mapping[key] = _block(lines, indent + 2)
        else:
            mapping[key] = _scalar(value)
    return mapping


def _config() -> Obj:
    lines: deque[tuple[int, str]] = deque()
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        content = line.lstrip(" ")
        if not content or content.startswith("#"):
            continue
        indent = len(line) - len(content)
        if content.startswith("- "):
            lines.append((indent, "-"))
            lines.append((indent + 2, content[2:]))
        else:
            lines.append((indent, content))
    loaded = _block(lines, 0)
    assert not lines, lines[0]
    assert isinstance(loaded, dict)
    return cast("Obj", loaded)


def _updates() -> list[Obj]:
    updates = _config()["updates"]
    assert isinstance(updates, list)
    return [cast("Obj", u) for u in cast("list[object]", updates)]


def _entry(ecosystem: str) -> Obj:
    found = [u for u in _updates() if u["package-ecosystem"] == ecosystem]
    assert len(found) == 1, ecosystem
    return found[0]


def _groups(ecosystem: str) -> dict[str, Obj]:
    groups = _entry(ecosystem)["groups"]
    assert isinstance(groups, dict)
    return cast("dict[str, Obj]", groups)


def _split_groups() -> dict[str, list[str]]:
    split: dict[str, list[str]] = {}
    for name, group in _groups("uv").items():
        if name.startswith(SPLIT_PREFIX):
            patterns = group["patterns"]
            assert isinstance(patterns, list)
            split[name] = [str(p) for p in cast("list[object]", patterns)]
    return split


def _locked_packages() -> list[str]:
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8"))
    packages = cast("list[Obj]", lock["package"])
    # The project itself is in the lock as an editable source; it is not a
    # dependency Dependabot updates.
    return [
        str(p["name"])
        for p in packages
        if "editable" not in cast("Obj", p.get("source", {}))
    ]


def test_block_yaml_matches_standalone_reader() -> None:
    import yaml  # noqa: PLC0415 -- only the pytest cross-check needs PyYAML

    source = CONFIG.read_text(encoding="utf-8")
    assert yaml.safe_load(source) == _config()


def test_config_has_three_ecosystems() -> None:
    config = _config()
    assert config["version"] == 2
    ecosystems = [u["package-ecosystem"] for u in _updates()]
    assert ecosystems == ["uv", "docker", "github-actions"]


def test_single_group_replaced_by_smaller_groups() -> None:
    groups = _groups("uv")
    assert "uv-minor-and-patch" not in groups
    split = _split_groups()
    assert len(split) >= 2
    for name in split:
        assert set(groups[name]) == {"applies-to", "update-types", "patterns"}
        assert groups[name]["applies-to"] == "version-updates"
        assert groups[name]["update-types"] == ["minor", "patch"]


def test_split_groups_do_not_overlap() -> None:
    owners: dict[str, list[str]] = {}
    for name, patterns in _split_groups().items():
        for pattern in patterns:
            assert len(pattern) == 2, pattern
            assert pattern.endswith("*"), pattern
            owners.setdefault(pattern[0], []).append(name)
    assert sorted(owners) == sorted(FIRST_CHARS)
    shared = {char: names for char, names in owners.items() if len(names) > 1}
    assert shared == {}


def _group_sizes() -> dict[str, int]:
    # The single group had no patterns, so it took every locked package; each
    # of them must now match exactly one split group.
    packages = _locked_packages()
    assert len(packages) > 40
    split = _split_groups()
    sizes = dict.fromkeys(split, 0)
    for package in packages:
        matches = [
            name
            for name, patterns in split.items()
            if any(fnmatch.fnmatchcase(package, p) for p in patterns)
        ]
        assert len(matches) == 1, (package, matches)
        sizes[matches[0]] += 1
    return sizes


def test_split_groups_covers_every_locked_package_once() -> None:
    sizes = _group_sizes()
    assert all(0 < size < 40 for size in sizes.values()), sizes


def test_schedule_and_eligibility_unchanged() -> None:
    for ecosystem in ("uv", "docker", "github-actions"):
        entry = _entry(ecosystem)
        assert entry["directory"] == "/"
        assert entry["schedule"] == SCHEDULE
        assert entry["open-pull-requests-limit"] == 5
        assert entry["commit-message"] == {"prefix": "chore(deps)"}
        assert set(entry) == {
            "package-ecosystem",
            "directory",
            "schedule",
            "open-pull-requests-limit",
            "commit-message",
            "groups",
        }
    assert _groups("uv")["uv-security"] == {
        "applies-to": "security-updates",
        "patterns": ["*"],
    }
    assert set(_groups("uv")) == {"uv-security", *_split_groups()}
    for ecosystem in ("docker", "github-actions"):
        assert _groups(ecosystem) == {
            f"{ecosystem}-minor-and-patch": {
                "applies-to": "version-updates",
                "update-types": ["minor", "patch"],
            },
            f"{ecosystem}-security": {
                "applies-to": "security-updates",
                "patterns": ["*"],
            },
        }


def test_standalone_without_site_packages() -> None:
    result = subprocess.run(  # noqa: S603 -- fixed argv and checkout path
        [sys.executable, "-I", "-S", str(Path(__file__).resolve())],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "ok test_schedule_and_eligibility_unchanged" in result.stdout


if __name__ == "__main__":
    for test in [
        test_config_has_three_ecosystems,
        test_single_group_replaced_by_smaller_groups,
        test_split_groups_do_not_overlap,
        test_split_groups_covers_every_locked_package_once,
        test_schedule_and_eligibility_unchanged,
    ]:
        test()
        _ = sys.stdout.write(f"ok {test.__name__}\n")
    sizes = _group_sizes()
    _ = sys.stdout.write(
        f"each of {sum(sizes.values())} locked packages is in exactly one group: "
        + ", ".join(f"{name} {size}" for name, size in sizes.items())
        + "\n"
    )
