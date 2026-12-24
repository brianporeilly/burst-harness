"""Skills of your own: knowledge the agent loads when a task calls for it, from the harness's config, not a repo's.

A skill is a directory holding a SKILL.md (with `name` and `description` in its front matter) and any files it
refers to. Only the description sits in the prompt; the agent reads the rest when it needs it. A repo can carry
its own (skills_dir, `.harness/skills`, for the Strands engine); `skills` is for what belongs to your setup
rather than to a repo, say how your CI runners are labelled or where images are pushed:

    skills = ["/etc/burst-harness/skills"]   # a folder of skills, each a directory with a SKILL.md
    skills = ["~/skills/forgejo-actions"]    # or one skill

The paths are the driver's. Each engine finds them in the target, where its agent reads them: Strands in
/tmp/burst-harness/skills (or where they are, on the local target), Claude Code as a plugin for the run
(`--plugin-dir`), Codex in its CODEX_HOME's skills/. Neither touches your own ~/.claude or ~/.codex.

Never a repo's setting: what a repo's file names would be read from the driver's disk.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

SKILL_FILE = "SKILL.md"
MAX_BYTES = 1 << 20  # a skill's files, together
PLUGIN = {"name": "harness-skills", "description": "Skills from the harness's config", "version": "1.0.0"}
NAME = re.compile(r"^name:\s*['\"]?([^'\"\n]+?)['\"]?\s*$", re.MULTILINE)


class SkillsError(Exception):
    pass


@dataclass(frozen=True)
class Skill:
    name: str
    path: Path  # the driver's directory
    files: dict[str, str] = field(default_factory=dict)  # path within the skill: its text


def _read(path: Path) -> Skill:
    files: dict[str, str] = {}
    size = 0
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        relative = file.relative_to(path)
        if any(part.startswith(".") for part in relative.parts):
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            raise SkillsError(f"skill {path}: {relative} can't be read as text ({err}).") from err
        size += len(text.encode())
        if size > MAX_BYTES:
            raise SkillsError(f"skill {path}: its files come to more than {MAX_BYTES // 1024} KiB.")
        files[relative.as_posix()] = text
    head = files[SKILL_FILE].split("\n---", 1)[0] if files[SKILL_FILE].startswith("---") else ""
    found = NAME.search(head)
    name = found.group(1).strip() if found else path.name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise SkillsError(f"skill {path}: its name {name!r} is not a plain file name.")
    return Skill(name, path, files)


def found(cfg: Any) -> list[Skill]:
    """The skills `skills` names, read from the driver's disk; SkillsError for a path that isn't one."""
    skills: dict[str, Skill] = {}
    for given in cfg.skills:
        path = Path(given).expanduser()
        if (path / SKILL_FILE).is_file():
            dirs = [path]
        elif path.is_dir():
            dirs = sorted(child for child in path.iterdir() if (child / SKILL_FILE).is_file())
            if not dirs:
                raise SkillsError(f"skills: {path} has no skill in it (a directory with a {SKILL_FILE}).")
        else:
            raise SkillsError(f"skills: {path} is not a skill or a folder of them.")
        for skill in map(_read, dirs):
            if skill.name in skills:
                raise SkillsError(f"skills: two are named {skill.name} ({skills[skill.name].path}, {skill.path}).")
            skills[skill.name] = skill
    return list(skills.values())


TARGET_DIR = "/tmp/burst-harness/skills"  # Strands', in a target other than this machine


def put(target: Any, found: list[Skill], root: str) -> None:
    """Write these skills' files in the target under root (root/NAME/...), replacing what was there."""
    target.run_shell(f"rm -rf {shlex.quote(root)}", check=False, cwd="/")
    for path, content in uploads(found, root, plugin=False).items():
        parent = shlex.quote(str(PurePosixPath(path).parent))
        target.run_shell(f"mkdir -p {parent} && cat > {shlex.quote(path)}", stdin=content, cwd="/")


def uploads(skills: list[Skill], root: str, *, plugin: bool) -> dict[str, str]:
    """The files to write in the target for these skills, under root: as root/NAME/..., or as a Claude Code plugin
    (root/.claude-plugin/plugin.json and root/skills/NAME/...)."""
    base = PurePosixPath(root) / "skills" if plugin else PurePosixPath(root)
    files = {str(base / skill.name / name): text for skill in skills for name, text in skill.files.items()}
    if plugin and files:
        files[str(PurePosixPath(root) / ".claude-plugin" / "plugin.json")] = json.dumps(PLUGIN)
    return files
