"""Skill registry. A skill is a folder with SKILL.md (frontmatter: name, description).

Token-saving design: agents only see a one-line index of every skill. The Architect tags the skills a
task needs; the Builder gets those bodies preloaded, and anyone can pull another with load_skill.
Skills are plain markdown, so this works with any model and also matches the open Agent Skills layout.
"""
from __future__ import annotations

from pathlib import Path

REPO_SKILL_DIRS = (".claude/skills", ".opencode/skill", ".opencode/skills", ".agents/skills", "skills")


def parse_skill(path: Path) -> tuple[str, dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip().strip("\"'")
            body = text[end + 4:].lstrip("\n")
    name = meta.get("name") or path.parent.name
    return name, {"description": meta.get("description", ""), "body": body, "path": str(path)}


class Skills:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def add_dir(self, base: Path) -> int:
        n = 0
        if base.is_dir():
            for p in sorted(base.glob("*/SKILL.md")):
                name, info = parse_skill(p)
                self.items.setdefault(name, info)  # first source wins (factory skills before repo skills)
                n += 1
        return n

    @classmethod
    def load(cls, factory_skills: Path, repo_root: Path | None = None) -> "Skills":
        s = cls()
        s.add_dir(factory_skills)
        if repo_root:
            for rel in REPO_SKILL_DIRS:
                s.add_dir(repo_root / rel)
        return s

    def names(self) -> list[str]:
        return sorted(self.items)

    def get(self, name: str) -> dict | None:
        return self.items.get(name)

    def index(self, only: list[str] | None = None) -> str:
        items = {n: i for n, i in self.items.items() if only is None or n in only}
        if not items:
            return "(none)"
        return "\n".join(f"- {n}: {i['description'][:160]}" for n, i in sorted(items.items()))

    def bodies(self, names: list[str], limit: int = 3500) -> str:
        out = []
        for n in names:
            info = self.items.get(n)
            if info:
                body = info["body"]
                if len(body) > limit:
                    body = body[:limit] + "\n...[truncated; use load_skill for the full text]"
                out.append(f"### skill: {n}\n{body}")
        return "\n\n".join(out)
