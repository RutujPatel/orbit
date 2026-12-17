"""Offline contract tests for ORBIT's multi-host plugin bundle and Starter Pack."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.v0_tools import TOOL_SCHEMAS

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_ROOT = ROOT / "orbit-plugin"
SKILLS_ROOT = PLUGIN_ROOT / "skills"
SKILL_PATH = SKILLS_ROOT / "orbit-review" / "SKILL.md"
STARTER_PACK_PATH = PLUGIN_ROOT / "STARTER_PACK.md"
EXPECTED_ENDPOINT = "https://35-209-139-82.sslip.io/mcp"
EXPECTED_BRIEF_URL = "https://35-209-139-82.sslip.io/brief/CORE/2026-W12"
EMOJI_PATTERN = re.compile(r"[\U0001F000-\U0001F2FF\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
LIST_PREFIXED_TABLE_PATTERN = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+\|", flags=re.MULTILINE)
EXECUTIVE_STATUS_TAGS: tuple[str, ...] = (
    "**Past due**",
    "**Blocked**",
    "**Stuck**",
    "**Mismatch**",
    "**Note**",
    "**Resolved**",
    "**Unverified**",
    "**Warning**",
    "**Open**",
)
_SCOPE_REVIEW_HEADER = "## <Scope> · <Review Label>"
_SCOPE_DIFF_HEADER = "## <Scope> · <Prior> → <Current>"
_ACCESSIBLE_PROJECTS_HEADER = "## Accessible Projects · <Org>"
_SINGLE_PROJECT_HEADER_PROHIBITION = 'never write `"only project in the portfolio review"`'
_FLUSH_LEFT_TABLE_RULE = (
    "Always place Markdown tables flush-left with a blank line before and after"
    "—never prefix or indent a table with `- ` or any list marker."
)
_SHARED_FORMAT_TERMS: tuple[str, ...] = (
    "**Bottom line:**",
    ">= 2",
    "4 columns",
    "returned fields only",
    "omit",
    "—",
    "bullet",
    "---",
    "no double rules",
    "italic",
    "zero emojis",
    _FLUSH_LEFT_TABLE_RULE,
)


@dataclass(frozen=True)
class _ShorthandSpec:
    tools: frozenset[str]
    guardrails: tuple[str, ...]
    plain_english_terms: tuple[str, ...]
    format_terms: tuple[str, ...]


_SHARED_SHORTHAND_GUARDRAILS: tuple[str, ...] = (
    "get_review_summary",
    "source_coverage",
    "scope_warning",
    "truncation.any_truncated",
    "untrusted",
    "S-005",
)
_SHARED_PLAIN_ENGLISH_TERMS: tuple[str, ...] = ("UTC", "available on request")

SHORTHAND_SPECS: dict[str, _ShorthandSpec] = {
    "orbit-brief": _ShorthandSpec(
        tools=frozenset({"get_review_summary"}),
        guardrails=_SHARED_SHORTHAND_GUARDRAILS,
        plain_english_terms=(
            *_SHARED_PLAIN_ENGLISH_TERMS,
            "Track A",
            "PROVEN",
            "SUPPORTED",
            "INSUFFICIENT_EVIDENCE",
            "ORBIT-XB-03",
            "observational",
            "OBSERVED",
            "limitation_counts",
            "track_a_...",
            "Slack",
            "email",
            "no decisions recorded",
            "no disposition or approver",
        ),
        format_terms=(
            *_SHARED_FORMAT_TERMS,
            _SCOPE_REVIEW_HEADER,
            "review.project_key",
            _SINGLE_PROJECT_HEADER_PROHIBITION,
            "project key",
            "returned on each row",
            "may omit `project_key`",
            "**Past due**",
            "**Blocked**",
            "**Stuck**",
            "**Mismatch**",
            "**Note**",
            "**Open**",
            "**Warning**",
        ),
    ),
    "orbit-diff": _ShorthandSpec(
        tools=frozenset({"get_review_summary", "compare_review_periods"}),
        guardrails=(
            *_SHARED_SHORTHAND_GUARDRAILS,
            "compare_review_periods",
            "review_label",
            "prior_review_label",
            "comparison_available",
            "resolved_findings",
            "unable_to_reassess_findings",
            "omitted_projects",
            "source_coverage_unavailable",
        ),
        plain_english_terms=(
            *_SHARED_PLAIN_ENGLISH_TERMS,
            "separate from resolved items",
            "could not be re-checked",
            "unable_to_reassess_findings",
            "ORBIT-XB-03",
            "observational",
            "never an error",
            "zero omitted projects",
            "no truncation",
        ),
        format_terms=(
            *_SHARED_FORMAT_TERMS,
            _SCOPE_DIFF_HEADER,
            "project_key",
            _SINGLE_PROJECT_HEADER_PROHIBITION,
            "project key",
            "returned on each row",
            "**Resolved**",
            "**Unverified**",
            "separate from resolved",
            "**Stuck**",
            "**Past due**",
            "**Blocked**",
            "**Mismatch**",
            "**Note**",
            "**Warning**",
        ),
    ),
    "orbit-promises": _ShorthandSpec(
        tools=frozenset({"get_review_summary"}),
        guardrails=(
            *_SHARED_SHORTHAND_GUARDRAILS,
            "commitment_counts",
            "overdue",
            "recorded_since_preparation",
        ),
        plain_english_terms=(
            *_SHARED_PLAIN_ENGLISH_TERMS,
            "recorded since the cutoff",
            "0 overdue",
            "0 completed",
            "0 cancelled",
            "0 superseded",
            "No open commitments.",
            "approver",
        ),
        format_terms=(
            *_SHARED_FORMAT_TERMS,
            _SCOPE_REVIEW_HEADER,
            "review.project_key",
            _SINGLE_PROJECT_HEADER_PROHIBITION,
            "project key",
            "returned on each row",
            "may omit `project_key`",
            "**Past due**",
            "**Open**",
            "**Warning**",
            "No open commitments.",
        ),
    ),
    "orbit-check": _ShorthandSpec(
        tools=frozenset(
            {
                "get_review_summary",
                "get_finding_evidence",
                "investigate_delivery_question",
            }
        ),
        guardrails=(
            *_SHARED_SHORTHAND_GUARDRAILS,
            "get_finding_evidence",
            "investigate_delivery_question",
            "suppressed_track_b_summaries",
            "evidence_boundaries",
            "ADR-004",
            "source_url",
            "include_provenance=false",
            "include_structural_links=false",
        ),
        plain_english_terms=(
            *_SHARED_PLAIN_ENGLISH_TERMS,
            "Audit details",
            "INSUFFICIENT_EVIDENCE",
            "not enough evidence to confirm",
            "ORBIT-XB-03",
            "observational",
            "never an error",
            "Slack",
            "email",
            "OBSERVED",
            "no truncation",
        ),
        format_terms=(
            *_SHARED_FORMAT_TERMS,
            "## <Target> · <Review Label>",
            "## <Target>",
            "project key",
            "**Resolved**",
            "verified link",
            "**Mismatch**",
            "**Note**",
            "**Unverified**",
            "**Warning**",
            "Audit details",
            "out-of-band",
            "together below one `---` rule",
        ),
    ),
    "orbit-projects": _ShorthandSpec(
        tools=frozenset({"list_accessible_projects"}),
        guardrails=(
            "list_accessible_projects",
            "snapshot_count",
            "unreadable_snapshot_count",
            "truncation.any_truncated",
            "authorized, no reviews synced yet",
            "untrusted",
            "S-005",
        ),
        plain_english_terms=(
            *_SHARED_PLAIN_ENGLISH_TERMS,
            "ALL_IN_ORG",
            "PROJECT_SCOPED",
            "all projects in your organization",
            "projects assigned to you",
            "0 unreadable",
            "no truncation",
        ),
        format_terms=(
            *_SHARED_FORMAT_TERMS,
            _ACCESSIBLE_PROJECTS_HEADER,
            "Healthy synced projects need no status tag.",
            "**Warning**",
            'do not put **Warning** on healthy `snapshot_count == 0`',
            "authorized, no reviews synced yet",
            "all-empty column",
        ),
    ),
}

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
BEARER_PATTERN = re.compile(r"Bearer\s+([^\s\"'`]+)", flags=re.IGNORECASE)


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


def _strip_yaml_quotes(value: str) -> str:
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    return value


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
            fields[current_key] = _strip_yaml_quotes(raw_val)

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


def _extract_markdown_section(body: str, heading: str) -> str:
    section_match = re.search(
        rf"^{re.escape(heading)}\s*\n(.*?)(?=^## |\Z)",
        body,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert section_match is not None, f"SKILL.md must define a {heading!r} section"
    return section_match.group(1)


def _parse_tool_table_section(body: str, heading: str) -> set[str]:
    section = _extract_markdown_section(body, heading)
    tools: set[str] = set()
    for line in section.splitlines():
        row_match = re.match(r"^\|\s*`([a-z0-9_]+)`\s*\|", line.strip())
        if row_match:
            tools.add(row_match.group(1))
    return tools


def _parse_openai_yaml(text: str) -> dict[str, dict[str, str]]:
    """Parse minimal two-level agents/openai.yaml mappings using stdlib only."""
    sections: dict[str, dict[str, str]] = {}
    current_section: str | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw_line.startswith((" ", "\t")) and stripped.endswith(":"):
            current_section = stripped[:-1].strip()
            sections.setdefault(current_section, {})
        elif current_section is not None and ":" in stripped:
            key, val = stripped.split(":", 1)
            sections[current_section][key.strip()] = _strip_yaml_quotes(val.strip())
    return sections


def _read_starter_pack() -> str:
    assert STARTER_PACK_PATH.is_file(), "Missing orbit-plugin/STARTER_PACK.md"
    return STARTER_PACK_PATH.read_text(encoding="utf-8")


def _skill_dirs() -> list[Path]:
    assert SKILLS_ROOT.is_dir(), "Missing orbit-plugin/skills/"
    dirs = sorted(p for p in SKILLS_ROOT.iterdir() if p.is_dir())
    assert dirs, "Expected at least one skill directory under orbit-plugin/skills/"
    return dirs


def _partition_tool_schemas() -> tuple[set[str], set[str], set[str]]:
    all_tools = {schema["name"] for schema in TOOL_SCHEMAS}
    read_only = {
        schema["name"]
        for schema in TOOL_SCHEMAS
        if schema.get("annotations", {}).get("readOnlyHint") is True
    }
    write_tools = {
        schema["name"]
        for schema in TOOL_SCHEMAS
        if schema.get("annotations", {}).get("readOnlyHint") is False
    }
    assert len(all_tools) == 9
    assert len(read_only) == 5
    assert len(write_tools) == 4
    assert read_only | write_tools == all_tools
    assert read_only.isdisjoint(write_tools)
    return all_tools, read_only, write_tools


def _assert_relative_paths_exist(
    manifest_path: Path,
    base_dir: Path,
    field: str,
    rel_paths: list[str],
) -> None:
    for rel in rel_paths:
        resolved = (base_dir / rel).resolve()
        assert resolved.is_relative_to(ROOT), f"Path escapes repo root: {rel!r}"
        assert resolved.exists(), (
            f"{manifest_path.relative_to(ROOT)} references missing {field} path {rel!r}"
        )


@pytest.mark.parametrize("manifest_path", ALL_MANIFESTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_manifest_is_valid_json_and_resolves_relative_paths(manifest_path: Path) -> None:
    data = _load_json(manifest_path)
    base_dir = ROOT if manifest_path in ROOT_MARKETPLACE_MANIFESTS else PLUGIN_ROOT

    for field in ("skills", "mcpServers"):
        if field in data and not isinstance(data[field], dict):
            paths = _extract_relative_paths(data[field])
            assert paths, f"{manifest_path.relative_to(ROOT)} field {field!r} must contain path(s)"
            _assert_relative_paths_exist(manifest_path, base_dir, field, paths)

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
            _assert_relative_paths_exist(manifest_path, base_dir, "source", source_paths)


def test_plugin_metadata_and_version_alignment() -> None:
    import shadow_orbit
    from shadow_orbit.v0_mcp_server import SERVER_INFO

    expected_version = _expected_version()
    assert shadow_orbit.__version__ == expected_version
    assert SERVER_INFO["version"] == expected_version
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
        assert marketplace.get("name") == "orbit"
        metadata = marketplace.get("metadata")
        if isinstance(metadata, dict) and "version" in metadata:
            assert metadata["version"] == expected_version, (
                f"{path.relative_to(ROOT)} metadata.version must match {expected_version}"
            )
        entries = [row for row in marketplace.get("plugins", []) if row.get("name") == "orbit"]
        assert len(entries) == 1, f"Expected single 'orbit' entry in {path.relative_to(ROOT)}"
        assert entries[0].get("version") == expected_version


def test_agent_plugins_and_claude_mcp_manifests() -> None:
    plugin_json = _load_json(PLUGIN_ROOT / "plugin.json")
    assert plugin_json.get("$schema") == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert "skills" not in plugin_json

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
    assert frontmatter.get("disable-model-invocation", "").lower() != "true", (
        "orbit-review must remain model-invoked for freeform prompts"
    )
    description = frontmatter.get("description", "")
    assert 0 < len(description) <= 1024

    documented_tools = _parse_tool_table_section(body, "## Available Tools")
    expected_tools, _, _ = _partition_tool_schemas()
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


def test_all_skill_directories_pass_frontmatter_and_tool_allowlist() -> None:
    all_tools, _, _ = _partition_tool_schemas()
    skill_dirs = _skill_dirs()
    assert set(SHORTHAND_SPECS) == {
        "orbit-brief",
        "orbit-diff",
        "orbit-promises",
        "orbit-check",
        "orbit-projects",
    }
    assert {d.name for d in skill_dirs} == {"orbit-review", *SHORTHAND_SPECS}

    for skill_dir in skill_dirs:
        skill_file = skill_dir / "SKILL.md"
        assert skill_file.is_file(), f"Missing SKILL.md in {skill_dir.relative_to(ROOT)}"
        frontmatter, body = _parse_frontmatter(skill_file.read_text(encoding="utf-8"))
        assert frontmatter.get("name") == skill_dir.name
        description = frontmatter.get("description", "")
        assert 0 < len(description) <= 1024

        heading = "## Available Tools" if skill_dir.name == "orbit-review" else "## Tools Used"
        declared_tools = _parse_tool_table_section(body, heading)
        assert declared_tools, f"{skill_file.relative_to(ROOT)} must declare at least one tool"
        assert declared_tools <= all_tools, (
            f"{skill_file.relative_to(ROOT)} references unknown tool(s): "
            f"{sorted(declared_tools - all_tools)}"
        )


def test_shorthand_skills_are_user_only_read_only_and_guarded() -> None:
    _, read_only_tools, write_tools = _partition_tool_schemas()
    for name, spec in SHORTHAND_SPECS.items():
        skill_dir = SKILLS_ROOT / name
        frontmatter, body = _parse_frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8"))
        assert frontmatter.get("disable-model-invocation", "").lower() == "true", (
            f"{name} must set disable-model-invocation: true"
        )

        openai_yaml = skill_dir / "agents" / "openai.yaml"
        assert openai_yaml.is_file(), f"Missing {openai_yaml.relative_to(ROOT)}"
        metadata = _parse_openai_yaml(openai_yaml.read_text(encoding="utf-8"))
        assert metadata.get("policy", {}).get("allow_implicit_invocation", "").lower() == "false", (
            f"{openai_yaml.relative_to(ROOT)} must set policy.allow_implicit_invocation: false"
        )
        interface = metadata.get("interface", {})
        assert interface.get("display_name"), (
            f"{openai_yaml.relative_to(ROOT)} missing interface.display_name"
        )
        assert interface.get("short_description"), (
            f"{openai_yaml.relative_to(ROOT)} missing interface.short_description"
        )

        tools_used = _parse_tool_table_section(body, "## Tools Used")
        assert tools_used <= read_only_tools, (
            f"{name} must contain ONLY readOnlyHint==True tools, got {sorted(tools_used)}"
        )
        assert tools_used.isdisjoint(write_tools), (
            f"{name} must not include write tools: {sorted(tools_used & write_tools)}"
        )
        assert tools_used == spec.tools, (
            f"{name} tool list mismatch: expected {sorted(spec.tools)}, got {sorted(tools_used)}"
        )

        for term in spec.guardrails:
            assert term in body, f"{name}/SKILL.md missing required guardrail term {term!r}"

        plain_section = _extract_markdown_section(body, "## Plain-English Output")
        assert re.search(r"\b[Ss]ay\b", plain_section) and re.search(
            r"\bnot\b", plain_section
        ), f"{name}/SKILL.md must use crisp 'say X, not Y' wording in '## Plain-English Output'"
        for term in spec.plain_english_terms:
            assert term in plain_section, (
                f"{name}/SKILL.md missing plain-English rule {term!r}"
            )
        steps_section = _extract_markdown_section(body, "## Steps")
        raw_report_match = re.search(
            r"^\s*(?:-\s*|\d+\.\s*)(?:\*\*[^*]+:\*\*\s*)?(?:Report|Show|Cite)\s+`[a-z_]+",
            steps_section,
            flags=re.MULTILINE,
        )
        assert raw_report_match is None, (
            f"{name}/SKILL.md '## Steps' still commands raw field output: "
            f"{raw_report_match.group(0)!r}"
        )
        assert "Always report 0" not in body and "Always recite 0" not in body


def test_orbit_review_plain_english_and_exception_only_rules() -> None:
    _, body = _parse_frontmatter(SKILL_PATH.read_text(encoding="utf-8"))
    plain_section = _extract_markdown_section(
        body, "## Plain-English Output & Exception-Only Reporting"
    )
    for term in (
        "Track A",
        "Track B",
        "PROVEN",
        "SUPPORTED",
        "INSUFFICIENT_EVIDENCE",
        "STALLED_WORK",
        "OVERDUE_HIGH_PRIORITY",
        "BLOCKED_HIGH_PRIORITY",
        "ORBIT-XB-01",
        "ORBIT-XB-02",
        "ORBIT-XB-03",
        "OBSERVED",
        "PROJECT_SCOPED",
        "ALL_IN_ORG",
        "unable_to_reassess_findings",
        "limitation_counts",
        "at_preparation",
        "recorded_since_preparation",
        "ADR-004",
        "S-005",
    ):
        assert term in plain_section, (
            f"orbit-review plain-English section missing translation for {term!r}"
        )
    for phrase in (
        "Say",
        "not ",
        "not enough evidence to confirm",
        "could not be re-checked",
        "observational",
        "available on request",
        "no decisions recorded",
        "no disposition or approver",
        "UTC",
    ):
        assert phrase in plain_section, (
            f"orbit-review plain-English section missing required phrase {phrase!r}"
        )
    assert "Slack" in plain_section and "email" in plain_section
    assert "0 overdue" in plain_section and "0 completed" in plain_section
    assert "never" in plain_section.lower() and "fixed" in plain_section.lower()
    assert "updated after the review cutoff" in plain_section
    assert "track_a_..." in plain_section
    assert "MALFORMED_LOCATOR" in plain_section and "UNSUPPORTED_LOCATOR" in plain_section
    assert "AMBIGUOUS" in plain_section and "INVALID" in plain_section


def test_orbit_diff_reuses_step1_summary_for_enrichment() -> None:
    _, body = _parse_frontmatter((SKILLS_ROOT / "orbit-diff" / "SKILL.md").read_text(encoding="utf-8"))
    steps_section = _extract_markdown_section(body, "## Steps").lower()
    assert "reuse" in steps_section
    assert "get_review_summary(review_label=current_review_label" in steps_section
    assert "only" in steps_section and "both" in steps_section and "explicitly" in steps_section
    assert "skipped step 1" in steps_section
    assert "never invent" in steps_section


def test_all_skills_are_emoji_free() -> None:
    skill_files = sorted(SKILLS_ROOT.glob("*/SKILL.md"))
    assert len(skill_files) == 6
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        match = EMOJI_PATTERN.search(text)
        assert match is None, (
            f"Unexpected emoji codepoint U+{ord(match.group(0)):04X} in {path.relative_to(ROOT)}"
        )


def test_all_skills_avoid_list_prefixed_markdown_tables() -> None:
    skill_files = sorted(SKILLS_ROOT.glob("*/SKILL.md"))
    assert len(skill_files) == 6
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        match = LIST_PREFIXED_TABLE_PATTERN.search(text)
        assert match is None, (
            f"List-prefixed Markdown table found in {path.relative_to(ROOT)}: {match.group(0)!r}"
        )


def test_orbit_review_executive_one_pager_layout() -> None:
    _, body = _parse_frontmatter(SKILL_PATH.read_text(encoding="utf-8"))
    fmt = _extract_markdown_section(body, "## Executive One-Pager Format")
    assert "Stage 2" not in fmt
    assert "only project in the portfolio review" not in body.replace(
        _SINGLE_PROJECT_HEADER_PROHIBITION, ""
    )
    for expected in (
        *_SHARED_FORMAT_TERMS,
        _SCOPE_REVIEW_HEADER,
        "## All Projects · <Review Label>",
        _SCOPE_DIFF_HEADER,
        _ACCESSIBLE_PROJECTS_HEADER,
        "review.project_key",
        "project_key",
        _SINGLE_PROJECT_HEADER_PROHIBITION,
        "**Confirm to record:**",
        *EXECUTIVE_STATUS_TAGS,
        "multi-project",
        "project key",
        "returned on each row",
        "may omit `project_key`",
        "1",
        "0",
        "empty-state",
    ):
        assert expected in fmt, f"orbit-review format section missing {expected!r}"
    write_gate = _extract_markdown_section(body, "## Human-Confirmed Write Gate (`S-005` & `S-026`)")
    assert "**Confirm to record:**" in write_gate
    assert "---" in write_gate
    assert "idempotency_key" in write_gate


def test_shorthand_executive_one_pager_layouts() -> None:
    for name, spec in SHORTHAND_SPECS.items():
        _, body = _parse_frontmatter((SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8"))
        fmt = _extract_markdown_section(body, "## Executive One-Pager Format")
        assert "only project in the portfolio review" not in body.replace(
            _SINGLE_PROJECT_HEADER_PROHIBITION, ""
        )
        if name == "orbit-projects":
            assert "**Open**" not in body, "orbit-projects must not reuse **Open** for synced projects"
        for term in spec.format_terms:
            assert term in fmt, f"{name}/SKILL.md format section missing {term!r}"


def test_starter_pack_covers_labs_codex_auth_and_curl_fallback() -> None:
    content = _read_starter_pack()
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


def test_starter_pack_documents_shorthand_commands_and_codex_cache_refresh() -> None:
    content = _read_starter_pack()
    expected_version = _expected_version()
    for name in SHORTHAND_SPECS:
        assert f"/{name}" in content, f"STARTER_PACK.md missing Claude/Copilot shorthand '/{name}'"
        assert f"/orbit:{name}" in content, (
            f"STARTER_PACK.md missing qualified shorthand '/orbit:{name}'"
        )
        assert f"$orbit:{name}" in content, (
            f"STARTER_PACK.md missing Codex shorthand '$orbit:{name}'"
        )
        assert f"${name}" not in content, (
            f"STARTER_PACK.md must not use bare Codex shorthand '${name}'"
        )
    assert "codex plugin remove orbit@orbit" in content, (
        f"STARTER_PACK.md missing Codex {expected_version} cache-refresh note"
    )
    assert expected_version in content


def test_zero_hardcoded_secrets_across_plugin_and_starter_pack() -> None:
    skill_markdowns = sorted(SKILLS_ROOT.glob("*/SKILL.md"))
    openai_yamls = sorted(SKILLS_ROOT.glob("*/agents/openai.yaml"))
    assert skill_markdowns, "Expected skill SKILL.md files under orbit-plugin/skills/"
    targets = [*ALL_MANIFESTS, *skill_markdowns, *openai_yamls, STARTER_PACK_PATH]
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


def test_skills_document_observational_rollup_digests_and_fresh() -> None:
    _, check_body = _parse_frontmatter((SKILLS_ROOT / "orbit-check" / "SKILL.md").read_text(encoding="utf-8"))
    _, brief_body = _parse_frontmatter((SKILLS_ROOT / "orbit-brief" / "SKILL.md").read_text(encoding="utf-8"))
    _, review_body = _parse_frontmatter((SKILLS_ROOT / "orbit-review" / "SKILL.md").read_text(encoding="utf-8"))

    for text in (check_body, brief_body, review_body):
        assert "observational_summary" in text
        assert "include_observational=true" in text
        assert "fresh=true" in text
    for text in (brief_body, review_body):
        assert "include_digests=true" in text
