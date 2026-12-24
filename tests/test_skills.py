"""skills: knowledge of your own setup, from the harness's config, given to each engine."""

import json
import shlex

import pytest

from harness import agent, cli, codex, skills
from harness.claude_code import ClaudeCodeEngine
from harness.config import REPO_SETTABLE, HarnessConfig
from harness.context import HarnessContext

from .test_cli import _args
from .test_target_endpoint import FakeTarget

ACTIONS = """---
name: forgejo-actions
description: Writing Forgejo Actions workflows for this setup's runners.
---
Use `runs-on: docker`.
"""


def _skill(parent, name="forgejo-actions", text=ACTIONS, **files):
    path = parent / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(text)
    for relative, content in files.items():
        (path / relative).write_text(content)
    return path


def test_a_skill_or_a_folder_of_them_is_read_with_its_files(tmp_path):
    one = _skill(tmp_path / "one", **{"runners.md": "two jobs at once"})
    folder = tmp_path / "folder"
    _skill(folder, "registry", "---\nname: 'registry'\ndescription: Pushing images.\n---\n")
    _skill(folder, "plain", "No front matter: the directory names it.")
    (folder / "notes.txt").write_text("not a skill")
    (one / ".hidden").write_text("left out")

    found = skills.found(HarnessConfig(skills=(str(one), str(folder))))
    assert [s.name for s in found] == ["forgejo-actions", "plain", "registry"]
    assert found[0].files == {"SKILL.md": ACTIONS, "runners.md": "two jobs at once"}
    assert skills.found(HarnessConfig()) == []


@pytest.mark.parametrize("make,message", [
    (lambda p: p / "missing", "is not a skill or a folder of them"),
    (lambda p: (p / "empty").mkdir() or p / "empty", "has no skill in it"),
    (lambda p: _skill(p, "bad", "---\nname: ../up\n---\n"), "not a plain file name"),
    (lambda p: _skill(p, "big", "x" * (skills.MAX_BYTES + 1)), "more than 1024 KiB"),
])
def test_a_path_that_is_not_a_usable_skill_is_refused(tmp_path, make, message):
    with pytest.raises(skills.SkillsError, match=message):
        skills.found(HarnessConfig(skills=(str(make(tmp_path)),)))


def test_two_skills_with_one_name_are_refused(tmp_path):
    a, b = _skill(tmp_path / "a"), _skill(tmp_path / "b")
    with pytest.raises(skills.SkillsError, match="two are named forgejo-actions"):
        skills.found(HarnessConfig(skills=(str(a), str(b))))


def test_skills_are_never_a_repos_setting_and_a_bad_one_stops_a_run_before_it_starts(tmp_path):
    assert "skills" not in REPO_SETTABLE
    with pytest.raises(SystemExit, match="is not a skill"):
        cli._open(_args(repo=str(tmp_path), skills=[str(tmp_path / "missing")]))


def test_uploads_lay_skills_out_as_a_plugin_or_as_plain_folders(tmp_path):
    found = skills.found(HarnessConfig(skills=(str(_skill(tmp_path, **{"more.md": "m"})),)))
    assert skills.uploads(found, "/t/codex/skills", plugin=False) == {
        "/t/codex/skills/forgejo-actions/SKILL.md": ACTIONS, "/t/codex/skills/forgejo-actions/more.md": "m"}
    plugin = skills.uploads(found, "/t/plugin", plugin=True)
    assert plugin["/t/plugin/skills/forgejo-actions/SKILL.md"] == ACTIONS
    assert json.loads(plugin["/t/plugin/.claude-plugin/plugin.json"])["name"] == "harness-skills"
    assert skills.uploads([], "/t/plugin", plugin=True) == {}


def test_claude_code_is_given_the_skills_as_a_plugin_for_the_run_and_they_are_removed_after(tmp_path):
    target = FakeTarget(repo="/workspace/repo")
    cfg = HarnessConfig(engine="claude-code", skills=(str(_skill(tmp_path)),))
    engine = ClaudeCodeEngine(HarnessContext(target=target, cfg=cfg, slug="t", branch="harness/t", state_key=""))
    engine.prepare()
    root = f"{engine.dir}/skills-plugin"
    assert engine.skills_dir == root
    assert target.uploads(f"{root}/skills/forgejo-actions/SKILL.md") == [ACTIONS]
    argv = shlex.split(engine.command("-p"))
    assert argv[argv.index("--plugin-dir") + 1] == root
    engine.cleanup()
    assert any(command == f"rm -rf {root}" for command, _ in target.calls)
    assert "--plugin-dir" not in engine.command("-p")

    plain = ClaudeCodeEngine(HarnessContext(target=FakeTarget(repo="/workspace/repo"),
                                            cfg=HarnessConfig(engine="claude-code"), slug="t", branch="harness/t",
                                            state_key=""))
    plain.prepare()
    assert not plain.skills_dir and "--plugin-dir" not in plain.command("-p")


def test_codex_finds_the_skills_in_its_own_home_with_an_api_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(codex.API_KEY, "fake-key")
    target = FakeTarget(repo="/workspace/repo")
    cfg = HarnessConfig(engine="codex", skills=(str(_skill(tmp_path)),))
    engine = codex.CodexTask(HarnessContext(target=target, cfg=cfg, slug="t", branch="harness/t", state_key=""))
    engine.prepare()
    assert target.uploads(f"{engine.dir}/skills/forgejo-actions/SKILL.md") == [ACTIONS]
    assert "Skills of your own: forgejo-actions." in capsys.readouterr().out


def test_strands_loads_your_skills_with_the_repos(tmp_path):
    from harness.exec_target import LocalTarget

    repo = tmp_path / "repo"
    _skill(repo / ".harness" / "skills", "repo-skill", "---\nname: repo-skill\ndescription: The repo's.\n---\n")
    mine = _skill(tmp_path / "mine")
    target = LocalTarget(repo=str(repo))
    assert agent.skill_sources(target, HarnessConfig(skills=(str(mine),))) == [
        str(mine), str(repo / ".harness" / "skills")]
    assert agent.skill_sources(LocalTarget(repo=str(tmp_path / "none")), HarnessConfig()) == []

    remote = FakeTarget(repo="/workspace/repo")  # in a container: copied there, where Strands reads them
    assert agent.skill_sources(remote, HarnessConfig(skills=(str(mine),), skills_dir="")) == [skills.TARGET_DIR]
    assert remote.calls[0][0] == f"rm -rf {skills.TARGET_DIR}"
    assert remote.uploads(f"{skills.TARGET_DIR}/forgejo-actions/SKILL.md") == [ACTIONS]


def test_strands_reads_a_copied_skill_through_a_target(tmp_path):
    import asyncio

    from strands.vended_plugins.skills import AgentSkills

    from harness.exec_target import LocalTarget

    copied = tmp_path / "copied"
    skills.put(LocalTarget(repo=str(tmp_path)), skills.found(HarnessConfig(skills=(str(_skill(tmp_path / "mine")),))),
               str(copied))
    plugin = AgentSkills([str(copied)])
    agent_ = type("A", (), {"sandbox": LocalTarget(repo=str(tmp_path)).sandbox()})()
    asyncio.run(plugin._load_skill_paths(agent_))
    assert [s.description for s in plugin._agent_skills[agent_].values()] == [
        "Writing Forgejo Actions workflows for this setup's runners."]
