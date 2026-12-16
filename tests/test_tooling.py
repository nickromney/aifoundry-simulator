"""The prereqs script and make help."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
VERIFY_MK = (REPO_ROOT / "skills/verify-aifoundry-simulator/verify.mk").read_text(encoding="utf-8")

REQUIRED = ["docker", "uv"]
OPTIONAL = ["curl", "jq", "bats", "gitleaks", "go", "gofmt", "lefthook", "python3", "shellcheck", "terraform"]
DEFAULT_IMAGES = "echo PYTHON_BUILD_IMAGE: dhi.io/python:3.13"
PUBLIC_IMAGES = "echo PYTHON_BUILD_IMAGE: python:3.13-slim"


def docker(info="echo 29.0.0", compose="exit 0", buildx="exit 0", config=PUBLIC_IMAGES) -> str:
    return (
        f'case "$1 ${{2:-}}" in "info "*) {info} ;; "compose config") {config} ;; '
        f'"compose "*) {compose} ;; "buildx "*) {buildx} ;; esac'
    )


@pytest.fixture
def prereqs(tmp_path):
    """Run prereqs.sh with a PATH that holds nothing but stub tools; None leaves a tool out."""

    def run(stubs: dict[str, str | None] | None = None, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        bodies: dict[str, str | None] = {**dict.fromkeys(REQUIRED + OPTIONAL, "exit 0"), "docker": docker()}
        bodies.update(stubs or {})
        path = tmp_path / "bin"
        path.mkdir(exist_ok=True)
        for name, body in bodies.items():
            stub = path / name
            stub.unlink(missing_ok=True)
            if body == "exit 0":
                stub.symlink_to("/usr/bin/true")  # macOS is slow to run a newly written script
            elif body is not None:
                stub.write_text(f"#!/bin/bash\n{body}\n")
                stub.chmod(0o755)
        return subprocess.run(
            ["/bin/bash", str(REPO_ROOT / "scripts" / "prereqs.sh"), *args],
            env={"PATH": str(path), "HOME": str(tmp_path), **env},
            text=True,
            capture_output=True,
            check=False,
        )

    return run


def test_prereqs_pass_when_everything_is_present(prereqs):
    result = prereqs()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not re.search("FAIL|WARN", result.stdout)
    assert result.stderr == ""
    for name in [*REQUIRED, "docker compose", "docker buildx", "docker daemon", *OPTIONAL]:
        assert f"OK   {name}\n" in result.stdout


@pytest.mark.parametrize("body", [None, "exit 1"], ids=["missing", "broken"])
@pytest.mark.parametrize("tool", REQUIRED)
def test_prereqs_fail_without_a_required_tool(prereqs, tool, body):
    result = prereqs({tool: body})
    assert result.returncode == 1
    assert f"FAIL {tool} " in result.stdout
    assert f"  {tool}: https://" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize("body", [None, "exit 1"], ids=["missing", "broken"])
@pytest.mark.parametrize("tool", OPTIONAL)
def test_prereqs_only_warn_without_an_optional_tool(prereqs, tool, body):
    result = prereqs({tool: body})
    assert result.returncode == 0
    assert f"WARN {tool} " in result.stdout


def test_prereqs_report_every_problem_at_once_with_no_tools_at_all(prereqs):
    result = prereqs(dict.fromkeys(REQUIRED + OPTIONAL))
    assert result.returncode == 1
    assert result.stderr == ""
    assert re.findall(r"^FAIL (\S+)", result.stdout, re.M) == REQUIRED
    assert re.findall(r"^WARN (\S+)", result.stdout, re.M) == OPTIONAL


@pytest.mark.parametrize(
    ("part", "stub"),
    [
        ("compose", docker(compose="exit 1")),
        ("buildx", docker(buildx="exit 1")),
        ("daemon", docker(info="exit 1")),
        # With no daemon, docker can print an empty version and still succeed.
        ("daemon", docker(info="echo")),
    ],
)
def test_prereqs_fail_without_part_of_docker(prereqs, part, stub):
    result = prereqs({"docker": stub})
    assert result.returncode == 1
    assert re.findall(r"^FAIL docker (\w+)", result.stdout, re.M) == [part]


def test_prereqs_hints_use_an_installed_manager(prereqs):
    missing = {"uv": None, "bats": None, "gofmt": None}
    output = prereqs({**missing, "brew": "exit 0"}).stdout
    assert "uv: brew install uv" in output
    assert "brew install bats-core" in output
    assert "brew install go\n" in output
    output = prereqs({**missing, "brew": "exit 0", "mise": "exit 0"}).stdout
    assert "uv: mise use --global uv" in output


@pytest.mark.parametrize(
    ("images", "docker_config", "warns"),
    [
        (DEFAULT_IMAGES, None, True),
        (DEFAULT_IMAGES, '{"auths": {"ghcr.io": {"auth": "c2VjcmV0"}}}', True),
        (DEFAULT_IMAGES, '{"auths": {"dhi.io": {"auth": "c2VjcmV0"}}}', False),
        (PUBLIC_IMAGES, None, False),
    ],
)
def test_prereqs_warn_when_the_base_images_need_a_login(prereqs, tmp_path, images, docker_config, warns):
    if docker_config is not None:
        (tmp_path / "config.json").write_text(docker_config)
    result = prereqs({"docker": docker(config=images)}, DOCKER_CONFIG=str(tmp_path))
    assert result.returncode == 0
    assert ("WARN dhi.io login" in result.stdout) is warns
    assert "c2VjcmV0" not in result.stdout + result.stderr


def test_prereqs_arguments(prereqs):
    assert "Usage:" in prereqs(None, "--help").stdout
    assert prereqs(None, "--nope").returncode == 2


def test_prereqs_cover_every_tool_the_gate_needs():
    match = re.search(r"for tool in ([^;]+); do", MAKEFILE)
    assert match
    assert set(match[1].split()) <= {*REQUIRED, *OPTIONAL}


def make(*args: str) -> subprocess.CompletedProcess[str]:
    # Not MAKEFLAGS and friends: these tests may themselves run under make.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("MAKE", "MFLAGS"))}
    return subprocess.run(["make", *args], cwd=REPO_ROOT, env=env, text=True, capture_output=True, check=False)


def test_help_is_the_default_and_lists_every_target():
    result = make()
    assert result.returncode == 0, result.stderr
    assert result.stdout == make("help").stdout
    targets = re.findall(r"^([a-z0-9-]+):(?!=)", MAKEFILE + VERIFY_MK, re.M)
    assert sorted(re.findall(r"^  ([a-z0-9-]+) ", result.stdout, re.M)) == sorted(targets)
    phony = " ".join(re.findall(r"^\.PHONY: (.*)$", MAKEFILE + VERIFY_MK, re.M)).split()
    assert sorted(phony) == sorted(targets)


def test_help_sorts_targets_within_each_section():
    sections = re.findall(r"^(\S.*):\n((?:  .*\n)+)", make("help").stdout, re.M)
    assert len(sections) == MAKEFILE.count("\n##@ ")
    for title, lines in sections:
        names = [line.split()[0] for line in lines.splitlines()]
        assert names == sorted(names), title


def test_unknown_target_points_to_help():
    result = make("no-such-target")
    assert result.returncode != 0
    assert "make help" in result.stderr


def test_journey_example_pins_the_locked_openai_client():
    """examples/journey builds its own image; its SDK is the one tests/test_openai_sdk.py drives."""
    locked = re.search(r'^name = "openai"\nversion = "([^"]+)"', (REPO_ROOT / "uv.lock").read_text(), re.MULTILINE)
    pinned = re.search(
        r"^openai==([^\s\\]+)", (REPO_ROOT / "examples/journey/requirements.txt").read_text(), re.MULTILINE
    )
    assert locked and pinned
    assert pinned[1] == locked[1]
