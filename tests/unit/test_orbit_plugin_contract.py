"""Offline contract tests for ORBIT's multi-host plugin bundle and Starter Pack."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.v0_tools import TOOL_SCHEMAS

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_ROOT = ROOT / "orbit-plugin"
SKILL_PATH = PLUGIN_ROOT / "skills" / "orbit-review" / "SKILL.md"
STARTER_PACK_PATH = PLUGIN_ROOT / "STARTER_PACK.md"
EXPECTED_ENDPOINT = "https://35-209-139-82.sslip.io/mcp"
EXPECTED_BRIEF_URL = "https://35-209-139-82.sslip.io/brief/CORE/2026-W12"

PLUGIN_MANIFESTS = (
    PLUGIN_ROOT / "plugin.json",
    PLUGIN_ROOT / "marketplace.json",
    PLUGIN_ROOT / "mcp.json",
    PLUGIN_ROOT / ".claude-plugin" / "plugin.json",
    PLUGIN_ROOT / ".claude-plugin" / "marketplace.json",
    PLUGIN_ROOT / ".mcp.json",
    PLUGIN_ROOT / ".codex-plugin" / "plugin.json",
)

ROOT_MARKETPLACE_MANIFESTS = (
    ROOT / ".github" / "plugin" / "marketplace.json",
    ROOT / ".claude-plugin" / "marketplace.json",
    ROOT / ".agents" / "plugins" / "marketplace.json",
)

ALL_MANIFESTS = PLUGIN_MANIFESTS + ROOT_MARKETPLACE_MANIFESTS

SECRET_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bATATT[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
)
BEARER_PATTERN = re.compile(r"Bearer\s+([^\s\"'`]+)")


def _expected_version() -> str:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(pyproject["project"]["version"])


def _load_json(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"Missing manifest: {path.relative_to(ROOT)}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Manifest must be a JSON object: {path.relative_to(ROOT)}"
    return data


def _extract_relative_paths(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    if isinstance(value, dict) and isinstance(value.get("path"), str):
        return [value["path"]]
    return []


def _parse_frontmatter(markdown: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", markdown, flags=re.DOTALL)
    assert match is not None, "SKILL.md must begin with YAML frontmatter delimited by ---"
    raw_frontmatter, body = match.groups()
    fields: dict[str, str] = {}
    current_key: str | None = None
    buffer: list[str] = []

    def _flush() -> None:
        if current_key is not None:
            raw_val = " ".join(part.strip() for part in buffer).strip()
            if (raw_val.startswith('"') and raw_val.endswith('"')) or (
                raw_val.startswith("'") and raw_val.endswith("'")
            ):
                raw_val = raw_val[1:-1]
            fields[current_key] = raw_val

    for line in raw_frontmatter.splitlines():
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")) and ":" in line:
            _flush()
            key, rest = line.split(":", 1)
            current_key = key.strip()
            rest = rest.strip()
            buffer = [] if rest in {">", "|", ">-", "|-"} else [rest]
        elif current_key is not None:
            buffer.append(line.strip())
    _flush()
    return fields, body


def _parse_available_tools_section(body: str) -> set[str]:
    section_match = re.search(
        r"^## Available Tools\s*\n(.*?)(?=^## |\Z)",
        body,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert section_match is not None, "SKILL.md must define a '## Available Tools' section"
    section = section_match.group(1)
    tools: set[str] = set()
    for line in section.splitlines():
        row_match = re.match(r"^\|\s*`([a-z0-9_]+)`\s*\|", line.strip())
        if row_match:
            tools.add(row_match.group(1))
    return tools


@pytest.mark.parametrize("manifest_path", ALL_MANIFESTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_manifest_is_valid_json_and_resolves_relative_paths(manifest_path: Path) -> None:
    data = _load_json(manifest_path)
    base_dir = ROOT if manifest_path in ROOT_MARKETPLACE_MANIFESTS else PLUGIN_ROOT

    for field in ("skills", "mcpServers"):
        if field in data and not isinstance(data[field], dict):
            paths = _extract_relative_paths(data[field])
            assert paths, f"{manifest_path.relative_to(ROOT)} field {field!r} must contain path(s)"
            for rel in paths:
                resolved = (base_dir / rel).resolve()
                assert resolved.is_relative_to(ROOT), f"Path escapes repo root: {rel!r}"
                assert resolved.exists(), (
                    f"{manifest_path.relative_to(ROOT)} references missing {field} path {rel!r}"
                )

    plugins = data.get("plugins")
    if plugins is not None:
        assert isinstance(plugins, list) and plugins, (
            f"Marketplace {manifest_path.relative_to(ROOT)} must list at least one plugin"
        )
        for entry in plugins:
            assert isinstance(entry, dict)
            source_paths = _extract_relative_paths(entry.get("source"))
            assert source_paths, (
                f"{manifest_path.relative_to(ROOT)} plugin {entry.get('name')!r} missing local source path"
            )
            for rel in source_paths:
                resolved = (base_dir / rel).resolve()
                assert resolved.is_relative_to(ROOT), f"Source escapes repo root: {rel!r}"
                assert resolved.exists(), (
                    f"{manifest_path.relative_to(ROOT)} references missing source {rel!r}"
                )


def test_plugin_metadata_and_version_alignment() -> None:
    expected_version = _expected_version()
    for path in (
        PLUGIN_ROOT / "plugin.json",
        PLUGIN_ROOT / ".claude-plugin" / "plugin.json",
        PLUGIN_ROOT / ".codex-plugin" / "plugin.json",
    ):
        manifest = _load_json(path)
        assert manifest.get("name") == "orbit"
        assert manifest.get("version") == expected_version

    for path in (
        PLUGIN_ROOT / "marketplace.json",
        PLUGIN_ROOT / ".claude-plugin" / "marketplace.json",
        *ROOT_MARKETPLACE_MANIFESTS,
    ):
        marketplace = _load_json(path)
        entries = [row for row in marketplace.get("plugins", []) if row.get("name") == "orbit"]
        assert len(entries) == 1, f"Expected single 'orbit' entry in {path.relative_to(ROOT)}"
        if "version" in entries[0]:
            assert entries[0]["version"] == expected_version


def test_agent_plugins_and_claude_mcp_manifests() -> None:
    plugin_json = _load_json(PLUGIN_ROOT / "plugin.json")
    assert plugin_json.get("$schema") == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"

    marketplace_json = _load_json(PLUGIN_ROOT / "marketplace.json")
    assert (
        marketplace_json.get("$schema")
        == "https://agent-plugins.org/schemas/1.0.0/marketplace.schema.json"
    )

    mcp_json = _load_json(PLUGIN_ROOT / "mcp.json")
    assert mcp_json.get("$schema") == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    orbit_ap = mcp_json.get("mcpServers", {}).get("orbit", {})
    assert orbit_ap.get("type") == "streamable-http"
    assert orbit_ap.get("url") == EXPECTED_ENDPOINT
    assert orbit_ap.get("headers") == {"Authorization": "Bearer ${ORBIT_REVIEWER_TOKEN}"}

    claude_mcp = _load_json(PLUGIN_ROOT / ".mcp.json")
    orbit_claude = claude_mcp.get("mcpServers", {}).get("orbit", {})
    assert orbit_claude.get("type") == "http"
    assert orbit_claude.get("url") == EXPECTED_ENDPOINT
    assert orbit_claude.get("headers") == {"Authorization": "Bearer ${ORBIT_REVIEWER_TOKEN}"}
    assert "bearer_token_env_var" not in orbit_claude


def test_codex_manifest_layout_and_relative_paths() -> None:
    codex_dir = PLUGIN_ROOT / ".codex-plugin"
    assert codex_dir.is_dir(), "Missing orbit-plugin/.codex-plugin/"
    assert sorted(p.name for p in codex_dir.iterdir()) == ["plugin.json"]

    codex_manifest = _load_json(codex_dir / "plugin.json")
    skills_paths = _extract_relative_paths(codex_manifest.get("skills"))
    assert skills_paths, "Codex plugin.json must declare ./skills/ relative path"
    assert all(path.startswith("./") for path in skills_paths)
    assert "mcpServers" not in codex_manifest


def test_skill_frontmatter_limit_and_exact_tool_parity() -> None:
    assert SKILL_PATH.is_file(), "Missing orbit-plugin/skills/orbit-review/SKILL.md"
    content = SKILL_PATH.read_text(encoding="utf-8")
    frontmatter, body = _parse_frontmatter(content)

    assert frontmatter.get("name") == "orbit-review"
    description = frontmatter.get("description", "")
    assert 0 < len(description) <= 1024

    documented_tools = _parse_available_tools_section(body)
    expected_tools = {schema["name"] for schema in TOOL_SCHEMAS}
    assert len(expected_tools) == 8
    assert documented_tools == expected_tools

    for required_term in (
        "get_review_summary",
        "compare_review_periods",
        "unable_to_reassess",
        "get_finding_evidence",
        "investigate_delivery_question",
        "confirmed_by_human",
        "idempotency_key",
        "S-005",
    ):
        assert required_term in body, f"SKILL.md missing required guardrail term {required_term!r}"


def test_starter_pack_covers_labs_codex_auth_and_curl_fallback() -> None:
    assert STARTER_PACK_PATH.is_file(), "Missing orbit-plugin/STARTER_PACK.md"
    content = STARTER_PACK_PATH.read_text(encoding="utf-8")
    for expected in (
        "acme-org",
        "CORE",
        "2026-W11",
        "2026-W12",
        "ORBIT-XB-02",
        "ORBIT_REVIEWER_TOKEN",
        "seed_demo_store.py",
        "codex mcp add",
        "--bearer-token-env-var ORBIT_REVIEWER_TOKEN",
        'default_tools_approval_mode = "writes"',
        "shadow_orbit.v0_mcp_server",
        "unable_to_reassess",
        EXPECTED_BRIEF_URL,
        "curl",
    ):
        assert expected in content, f"STARTER_PACK.md missing expected section/token {expected!r}"


def test_zero_hardcoded_secrets_across_plugin_and_starter_pack() -> None:
    targets = [*ALL_MANIFESTS, SKILL_PATH, STARTER_PACK_PATH]
    for path in targets:
        assert path.is_file(), f"Missing deliverable for secret scan: {path.relative_to(ROOT)}"
        text = path.read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            assert pattern.search(text) is None, (
                f"Potential hardcoded secret matched in {path.relative_to(ROOT)}"
            )
        for token in BEARER_PATTERN.findall(text):
            assert token in {"${ORBIT_REVIEWER_TOKEN}", "$ORBIT_REVIEWER_TOKEN"}, (
                f"Unexpected Bearer credential literal {token!r} in {path.relative_to(ROOT)}"
            )
