"""Structure checks that need no third-party tools. Exit 1 on any violation.

1. Layers: which riddles modules may import which (see docs/ARCHITECTURE.md).
2. Standard library only: no third-party imports anywhere (see docs/decisions/0002).
3. Top-level layout: tracked files may only live in the documented folders.
4. Rules sync: CLAUDE.md is a symlink to AGENTS.md (or identical).
5. Paths named in backticks in AGENTS.md and docs/ARCHITECTURE.md exist.
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

LAYERS: dict[str, set[str]] = {
    "models": set(),
    "leak": set(),
    "db": set(),
    "backend": set(),
    "vault": {"models"},
    "tokens": {"models"},
    "remote": {"models"},
    "core": {"models", "leak", "db", "vault"},
    "importers": {"models", "core", "leak"},
    "exporters": {"models", "core"},
    "ai": {"models", "core", "leak", "backend"},
    "chat": {"models", "core", "ai", "backend"},
    "api": {"models", "core", "ai", "chat", "importers", "exporters", "tokens", "db"},
    "mcp": {"models", "core", "ai", "chat", "tokens"},
    "cli": {"models", "core", "ai", "chat", "importers", "exporters", "tokens", "api", "mcp", "db", "vault",
            "remote", "backend"},
    "__main__": {"cli"},
}
TOP_LEVEL = {
    "riddles", "tests", "docs", "scripts", "pyproject.toml", "AGENTS.md", "CLAUDE.md", "README.md",
    ".ai", ".github", ".githooks", ".gitignore",
}
PATH_EXT = (".py", ".md", ".sh", ".json", ".toml", ".yml")


def imports(tree: ast.AST) -> list[tuple[int, int, str]]:
    """(line, relative level, module) for every import. `from . import x` yields module x."""
    found: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, 0, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level and not node.module:
                found += [(node.lineno, node.level, a.name) for a in node.names]
            else:
                found.append((node.lineno, node.level, node.module or ""))
    return found


def check_imports(root: Path) -> list[str]:
    errors: list[str] = []
    files = [*sorted(root.glob("riddles/*.py")), *root.glob("scripts/*.py"), *root.glob("tests/*.py")]
    for path in files:
        rel = path.relative_to(root)
        layer = path.stem if path.parent.name == "riddles" else None
        if layer and layer != "__init__" and layer not in LAYERS:
            errors.append(f"{rel} is not listed in LAYERS (scripts/boundaries.py)")
        for line, level, module in imports(ast.parse(path.read_text(), str(path))):
            top = module.split(".")[0]
            if level == 0 and top not in sys.stdlib_module_names and top != "riddles":
                errors.append(f"{rel}:{line} third-party import '{module}' (stdlib only)")
            parts = module.split(".")
            target = parts[1] if level == 0 and top == "riddles" and len(parts) > 1 else (
                parts[0] if level == 1 else None)
            if layer in LAYERS and target in LAYERS and target != layer and target not in LAYERS[layer]:
                errors.append(f"{rel}:{line} '{layer}' must not import '{target}'")
    return errors


def tracked(root: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False)
    return out.stdout.split()


def check_layout(root: Path) -> list[str]:
    tops = {f.split("/")[0] for f in tracked(root)}
    return [f"top-level '{t}' is not in the documented layout (docs/ARCHITECTURE.md)" for t in sorted(tops - TOP_LEVEL)]


def check_rules_sync(root: Path) -> list[str]:
    agents, claude = root / "AGENTS.md", root / "CLAUDE.md"
    if not agents.exists() or not claude.exists():
        return ["AGENTS.md or CLAUDE.md is missing"]
    if claude.is_symlink() and claude.resolve() == agents.resolve():
        return []
    return [] if claude.read_bytes() == agents.read_bytes() else ["CLAUDE.md is not a symlink to AGENTS.md"]


def check_named_paths(root: Path) -> list[str]:
    errors: list[str] = []
    for doc in ("AGENTS.md", "docs/ARCHITECTURE.md"):
        p = root / doc
        if not p.exists():
            continue
        for token in sorted(set(re.findall(r"`([^`\s]+)`", p.read_text()))):
            looks_like_path = ("/" in token or token.endswith(PATH_EXT)) and not token.startswith(
                ("~", "-", "http", "<", "$")
            )
            is_slash_command = re.fullmatch(r"/[\w-]+", token) is not None
            is_url = re.match(r"[\w-]+(\.[\w-]+)*\.(com|io|dev|org|net|app)/", token) is not None
            if looks_like_path and not is_slash_command and not is_url and "*" not in token \
                    and not (root / token.rstrip("/")).exists():
                errors.append(f"{doc} names '{token}', which does not exist")
    return errors


def main(root: Path = ROOT) -> int:
    errors = check_imports(root) + check_layout(root) + check_rules_sync(root) + check_named_paths(root)
    for e in errors:
        print("FAIL:", e)
    print(f"boundaries: {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
