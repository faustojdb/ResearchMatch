"""
Guardrails for the packaging files: the plugin's `.mcp.json`, the desktop-extension
`manifest.json`, `pyproject.toml` and the version strings that must agree.

These files are what hosts read before any Python runs, so a mistake in them shows up as
"failed to connect" with no traceback. Each check here corresponds to a failure that was
seen in the wild:

- the environment must live outside the plugin folder (Claude Desktop's Microsoft Store
  build virtualizes its plugin folders and uv cannot write launchers there);
- uv must not install the project itself (that launcher write was the failing step, and it
  cost ~15 s per start);
- both launch commands must run the shipped `research_match_mcp.py`, not a console script
  that no longer exists once the project is not installed;
- every file that states the version must state the same one.

Run standalone with:
    pytest tests/test_packaging.py -q
"""

from __future__ import annotations

import json
import os
import re
import tomllib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(path: str) -> str:
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def pyproject():
    return tomllib.loads(_read("pyproject.toml"))


@pytest.fixture(scope="module")
def mcp_json():
    return json.loads(_read(".mcp.json"))["mcpServers"]["research-match"]


@pytest.fixture(scope="module")
def manifest():
    return json.loads(_read("manifest.json"))


# =====================================================================
# Versions agree everywhere
# =====================================================================

def test_version_is_the_same_in_every_file(pyproject, manifest):
    version = pyproject["project"]["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert manifest["version"] == version
    assert json.loads(_read(".claude-plugin/plugin.json"))["version"] == version
    marketplace = json.loads(_read(".claude-plugin/marketplace.json"))
    assert [p["version"] for p in marketplace["plugins"] if p["name"] == "research-match"] == [version]
    assert re.search(r'^SERVER_VERSION = "([^"]+)"', _read("src/research_match_server.py"), re.M).group(1) == version
    assert f'"server_version": "{version}"' in _read("README.md")
    lock = _read("uv.lock")
    assert f'name = "research-match"\nversion = "{version}"' in lock


# =====================================================================
# Plugin: .mcp.json
# =====================================================================

def test_plugin_runs_the_shipped_launcher_with_the_lockfile(mcp_json):
    assert mcp_json["command"] == "uv"
    args = mcp_json["args"]
    assert "--frozen" in args
    assert args[args.index("--directory") + 1] == "${CLAUDE_PLUGIN_ROOT}"
    assert args[-2:] == ["python", "${CLAUDE_PLUGIN_ROOT}/research_match_mcp.py"]


def test_plugin_environment_and_database_live_outside_the_plugin_folder(mcp_json):
    env = mcp_json["env"]
    assert env["UV_PROJECT_ENVIRONMENT"] == "${CLAUDE_PLUGIN_DATA}/venv"
    assert env["UV_CACHE_DIR"] == "${CLAUDE_PLUGIN_DATA}/uv-cache"
    assert env["RESEARCH_MATCH_DB"] == "${CLAUDE_PLUGIN_DATA}/research_match.db"
    assert not any("${CLAUDE_PLUGIN_ROOT}" in v for v in env.values())


# =====================================================================
# Desktop extension: manifest.json
# =====================================================================

def test_extension_runs_the_shipped_launcher(manifest):
    cfg = manifest["server"]["mcp_config"]
    assert cfg["command"] == "uv"
    assert "--frozen" in cfg["args"]
    assert cfg["args"][cfg["args"].index("--directory") + 1] == "${__dirname}"
    assert cfg["args"][-2:] == ["python", "research_match_mcp.py"]
    assert "research-match" not in cfg["args"], "the console script is not installed any more"


def test_extension_environment_lives_under_home(manifest):
    env = manifest["server"]["mcp_config"]["env"]
    assert env["UV_PROJECT_ENVIRONMENT"].startswith("${HOME}/")
    assert env["UV_CACHE_DIR"].startswith("${HOME}/")
    assert env["RESEARCH_MATCH_DB_DEFAULT"].startswith("${HOME}/")


# =====================================================================
# pyproject.toml and the launcher
# =====================================================================

def test_uv_never_installs_the_project(pyproject):
    assert pyproject["tool"]["uv"]["package"] is False


def test_launcher_delegates_to_the_server_main():
    src = _read("research_match_mcp.py")
    assert "from src.research_match_server import main" in src
    assert "main()" in src


def test_mcp_dependency_is_pinned_below_2(pyproject):
    deps = [d for d in pyproject["project"]["dependencies"] if d.startswith("mcp")]
    assert deps and all("<2" in d for d in deps)


# =====================================================================
# torch: CPU build on Linux (PyPI's Linux wheels are the CUDA build, ~6 GB)
# =====================================================================

def test_torch_is_a_direct_dependency_routed_to_the_cpu_index_on_linux(pyproject):
    deps = pyproject["project"]["dependencies"]
    assert any(d.split()[0].startswith("torch") for d in deps), "sources only apply to direct dependencies"
    indexes = {i["name"]: i for i in pyproject["tool"]["uv"]["index"]}
    assert indexes["pytorch-cpu"]["url"] == "https://download.pytorch.org/whl/cpu"
    assert indexes["pytorch-cpu"]["explicit"] is True
    sources = pyproject["tool"]["uv"]["sources"]["torch"]
    assert any(s.get("index") == "pytorch-cpu" and "sys_platform == 'linux'" in s.get("marker", "") for s in sources)


def test_lock_has_no_cuda_packages_and_a_cpu_torch_for_linux():
    lock = _read("uv.lock")
    assert not re.search(r'^name = "(nvidia-|triton|cuda-)', lock, re.M), "CUDA companions crept back into uv.lock"
    assert 'source = { registry = "https://download.pytorch.org/whl/cpu" }' in lock
    assert re.search(r'^name = "torch"\nversion = "[0-9.]+\+cpu"', lock, re.M)


# =====================================================================
# Hosted plugin: plugin/ (the folder submitted to Anthropic's directory)
# =====================================================================
# The directory accepts, from an organization that is not Verified, only a plugin with no
# local MCP server, no code, no package-manager files and no allowed-tools beyond
# Read/Grep/Glob/LS. Each check below is one of the refusals v3.4.5 received.

HOSTED = "plugin"
HOSTED_ACCEPTED_SUFFIXES = {".md", ".json", ".png"}
HOSTED_ACCEPTED_NAMES = {"LICENSE"}


def _hosted_files() -> list[str]:
    found = []
    for folder, _dirs, files in os.walk(os.path.join(ROOT, HOSTED)):
        for name in files:
            found.append(os.path.relpath(os.path.join(folder, name), ROOT).replace(os.sep, "/"))
    return sorted(found)


def _hosted_markdown() -> dict[str, str]:
    return {path: _read(path) for path in _hosted_files() if path.endswith(".md")}


def _body(markdown: str) -> str:
    """A command or skill file without its front matter."""
    return markdown.split("---\n", 2)[2]


def test_hosted_plugin_has_the_same_version(pyproject):
    hosted = json.loads(_read(f"{HOSTED}/.claude-plugin/plugin.json"))
    assert hosted["version"] == pyproject["project"]["version"]
    assert hosted["name"] == "research-match"


def test_hosted_plugin_only_connects_to_the_remote_server():
    servers = json.loads(_read(f"{HOSTED}/.mcp.json"))["mcpServers"]
    assert list(servers) == ["research-match"]
    server = servers["research-match"]
    assert set(server) == {"type", "url"}, "no command, args or env: nothing runs on the user's computer"
    assert server["type"] == "http"
    assert re.fullmatch(r"https://[a-z0-9.-]+/mcp", server["url"])
    host = server["url"].split("/")[2]
    assert host in _read("src/research_match_server.py"), "the server must accept this Host header"


def test_hosted_plugin_ships_only_accepted_file_types():
    files = _hosted_files()
    assert len(files) <= 512
    for path in files:
        name = os.path.basename(path)
        assert name in HOSTED_ACCEPTED_NAMES or os.path.splitext(name)[1] in HOSTED_ACCEPTED_SUFFIXES, path
    text_bytes = sum(os.path.getsize(os.path.join(ROOT, p)) for p in files if not p.endswith(".png"))
    assert text_bytes <= 500 * 1024


def test_hosted_plugin_asks_for_no_tool_permissions():
    for path, text in _hosted_markdown().items():
        assert not re.search(r"^allowed-?tools\s*:", text, re.M | re.I), path


def test_hosted_plugin_has_every_command_of_the_local_plugin():
    local = sorted(os.listdir(os.path.join(ROOT, "commands")))
    hosted = sorted(os.listdir(os.path.join(ROOT, HOSTED, "commands")))
    assert hosted == local and len(hosted) == 6


def test_hosted_plugin_names_only_tools_the_server_has():
    registered = set(re.findall(r'name="(research_match_\w+)"', _read("src/research_match_server.py")))
    assert len(registered) == 27
    for path, text in _hosted_markdown().items():
        named = set(re.findall(r"\bresearch_match_\w+", text))
        assert named <= registered, (path, sorted(named - registered))


def test_hosted_plugin_never_sends_the_user_to_a_folder_on_the_server():
    """The hosted server refuses project_path and extract; the instructions must say so."""
    for path in (f"{HOSTED}/commands/rm-start.md", f"{HOSTED}/commands/rm-analyze.md",
                 f"{HOSTED}/skills/research-match/SKILL.md"):
        text = _read(path)
        assert "refuses" in text and "project_path" in text, path
    assert "`email`" in _read(f"{HOSTED}/commands/rm-start.md")


def test_team_command_is_the_same_text_in_both_plugins():
    assert _body(_read(f"{HOSTED}/commands/rm-team.md")) == _body(_read("commands/rm-team.md"))
