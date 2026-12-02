"""Tests for install-claude.py: every test runs the installer with a temporary HOME."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
INSTALLER = REPO / "install-claude.py"


def run(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("XDG_") and k != "REA_REPO"}
    env.update({"HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"})
    return subprocess.run([sys.executable, str(INSTALLER), *args], env=env, capture_output=True, text=True, check=False)


def fake_runtimes(home: Path) -> None:
    for rel in (
        ".local/bin/browse",
        ".local/share/opencode/trading-mcp-venv/bin/trading-mcp",
        ".local/share/opencode/headroom-venv/bin/headroom",
        ".config/opencode/bin/rea-mcp.sh",
    ):
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
    (home / ".local/share/opencode/rea").mkdir(parents=True, exist_ok=True)


def frontmatter(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")[4:].split("\n---", 1)[0])


@pytest.fixture(scope="module")
def home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("home")
    fake_runtimes(root)
    (root / ".claude").mkdir()
    (root / ".claude" / "CLAUDE.md").write_text("# mine\n", encoding="utf-8")
    result = run(root)
    assert result.returncode == 0, result.stdout + result.stderr
    return root


def test_planners_and_trade_use_opus_medium(home: Path) -> None:
    for name in ("coder-planner", "vscode-ext-planner", "trade"):
        meta = frontmatter(home / ".claude/agents" / f"{name}.md")
        assert (meta["model"], meta["effort"]) == ("claude-opus-5-5", "medium")


def test_other_agents_use_sonnet_low(home: Path) -> None:
    for name in ("coder", "vscode-ext", "pdf-reader", "graphify-helper"):
        meta = frontmatter(home / ".claude/agents" / f"{name}.md")
        assert (meta["model"], meta["effort"]) == ("claude-sonnet-5-5", "low")


def test_router_is_a_skill_not_an_agent(home: Path) -> None:
    assert not (home / ".claude/agents/router.md").exists()
    assert frontmatter(home / ".claude/skills/router/SKILL.md")["name"] == "router"


def test_skills_are_linked_and_commands_generated(home: Path) -> None:
    assert (home / ".claude/skills/asd-ste100").is_symlink()
    assert "description" in frontmatter(home / ".claude/commands/read-chunk.md")


def test_claude_md_keeps_user_text_and_imports_instructions(home: Path) -> None:
    text = (home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
    assert text.startswith("# mine\n") and "@~/.claude/opencode-skills.md" in text


def test_mcp_servers_in_claude_json(home: Path) -> None:
    servers = json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
    assert {"headroom", "trading", "rea", "browse"} <= set(servers)
    assert all("deferTools" not in s and "cwd" not in s for s in servers.values())


def test_hooks_merge_keeps_user_hooks(home: Path) -> None:
    settings = home / ".claude/settings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    data["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo mine"}]}]
    settings.write_text(json.dumps(data), encoding="utf-8")
    assert run(home).returncode == 0
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo mine"
    assert len(data["hooks"]["SubagentStop"]) == 1


def test_verify_passes_then_detects_drift(home: Path) -> None:
    assert run(home, "--verify").returncode == 0
    (home / ".claude/agents/coder.md").write_text("<!-- opencode-skills: managed file -->\nold\n", encoding="utf-8")
    assert run(home, "--verify").returncode == 1
    assert run(home).returncode == 0
    assert run(home, "--verify").returncode == 0


def test_foreign_agent_file_is_kept(home: Path) -> None:
    mine = home / ".claude/agents/coder.md"
    mine.write_text("my own agent\n", encoding="utf-8")
    assert run(home).returncode == 0
    assert mine.read_text(encoding="utf-8") == "my own agent\n"
    assert run(home, "--force").returncode == 0
