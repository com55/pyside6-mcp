"""Manifests, registry metadata, and harness-generic skill copy."""
import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
SERVER_SCHEMA = (
    "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
)
SERVER_NAME = "io.github.com55/pyside6-mcp"
PACKAGE_VERSION = "0.1.0"
HARNESS_NAMES = ("Claude", "Cursor", "ChatGPT", "Copilot")


def _load_json(rel: str) -> dict:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def test_plugin_json_agent_plugins():
    data = _load_json("plugin.json")
    assert data["$schema"] == PLUGIN_SCHEMA
    assert data["name"] == "pyside6-mcp"
    assert data["version"] == PACKAGE_VERSION
    assert data["license"] == "MIT"
    assert "mcpServers" not in data
    assert set(data) <= {
        "$schema",
        "name",
        "version",
        "description",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "extensions",
    }


def test_mcp_json_agent_plugins():
    data = _load_json("mcp.json")
    assert data["$schema"] == MCP_SCHEMA
    assert list(data) == ["$schema", "mcpServers"]
    server = data["mcpServers"]["pyside6"]
    assert server == {
        "type": "stdio",
        "command": "uvx",
        "args": ["pyside6-mcp"],
    }


def test_claude_mcp_json_wrapped():
    data = _load_json(".mcp.json")
    server = data["mcpServers"]["pyside6"]
    assert server["command"] == "uvx"
    assert server["args"] == ["pyside6-mcp"]


def test_server_json_registry():
    data = _load_json("server.json")
    assert data["$schema"] == SERVER_SCHEMA
    assert data["name"] == SERVER_NAME
    assert len(data["description"]) <= 100
    assert data["version"] == PACKAGE_VERSION
    pkg = data["packages"][0]
    assert pkg["registryType"] == "pypi"
    assert pkg["identifier"] == "pyside6-mcp"
    assert pkg["version"] == PACKAGE_VERSION
    assert pkg["transport"]["type"] == "stdio"
    assert "runtimeHint" not in pkg


def test_readme_has_mcp_name_marker():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"mcp-name: {SERVER_NAME}" in readme


def test_skill_is_harness_generic():
    text = (ROOT / "skills/pyside6-mcp/SKILL.md").read_text(encoding="utf-8")
    for name in HARNESS_NAMES:
        assert name not in text, f"skill must not mention {name!r}"


def test_pyproject_description_generic():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    desc = data["project"]["description"]
    assert "Claude" not in desc
    assert data["project"]["version"] == PACKAGE_VERSION


def test_example_configs_use_pypi_uvx():
    for rel in (
        "examples/mcp-config.json",
        "examples/cursor-mcp-config.json",
        "examples/claude-mcp-config.json",
    ):
        raw = (ROOT / rel).read_text(encoding="utf-8")
        assert "git+" not in raw
        data = json.loads(raw)
        server = data["mcpServers"]["pyside6"]
        assert server["command"] == "uvx"
        assert server["args"] == ["pyside6-mcp"]


def test_claude_marketplace_json():
    data = _load_json(".claude-plugin/marketplace.json")
    assert data["name"] == "pyside6-mcp"
    plugin = data["plugins"][0]
    assert plugin["name"] == "pyside6-mcp"
    assert plugin["source"] == "./"


def test_license_file_exists():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in text
    assert "Copyright (c) 2026 com55" in text
