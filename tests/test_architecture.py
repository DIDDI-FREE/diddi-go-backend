"""Architecture guard (standard section 9). Static only: reads files, no Postgres/Redis/network.

Rules:
  domain-imports        domain/ imports no framework, DB, Redis, HTTP client or settings
  application-layering  application/ does not import infra or presentation
  settings-read         settings are read only by core/, infra/, presentation/, main.py, tools/
  file-size             no .py file above 800 lines

Known violations are listed in tests/architecture_baseline.txt ("<rule> <file>", one per line).
The test fails on a violation that is NOT in the baseline, and on a baseline line that is
NO LONGER a violation (so the list shrinks when code is fixed).
Regenerate after fixing code: python -m tests.test_architecture > tests/architecture_baseline.txt
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app_base"
BASELINE = Path(__file__).with_name("architecture_baseline.txt")
MAX_LINES = 800

FRAMEWORK_ROOTS = {
    "sqlalchemy", "redis", "httpx", "requests", "fastapi", "starlette", "pydantic_settings", "asyncpg", "psycopg",
}
SETTINGS_MODULE = "app_base.core.settings"


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _imported_modules(path: Path) -> list[tuple[str, int]]:
    """(module, line) for every import. `from a import b` also yields `a.b` (b may be a submodule)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.module, node.lineno))
            found.extend((f"{node.module}.{alias.name}", node.lineno) for alias in node.names)
    return found


def _layer(rel: str) -> str | None:
    parts = rel.split("/")
    for layer in ("domain", "application", "infra", "presentation"):
        if layer in parts[2:-1] or (layer == "presentation" and parts[-1] == "presentation.py"):
            return layer
    return None


def _may_read_settings(rel: str) -> bool:
    if rel == "app_base/main.py" or rel.startswith(("app_base/core/", "app_base/tools/")):
        return True
    return _layer(rel) in ("infra", "presentation")


def collect_violations() -> set[str]:
    violations: set[str] = set()
    for path in sorted(APP.rglob("*.py")):
        rel = _rel(path)
        if sum(1 for _ in path.open(encoding="utf-8")) > MAX_LINES:
            violations.add(f"file-size {rel}")
        layer = _layer(rel)
        modules = _imported_modules(path)
        if layer == "domain" and any(m.split(".")[0] in FRAMEWORK_ROOTS or m == SETTINGS_MODULE for m, _ in modules):
            violations.add(f"domain-imports {rel}")
        if layer == "application":
            for m, _ in modules:
                segs = m.split(".")
                if m.startswith("app_base.modules.") and ("infra" in segs[3:4] or "presentation" in segs[3:4]):
                    violations.add(f"application-layering {rel}")
                    break
        reads_settings = any(m == SETTINGS_MODULE or m.startswith(SETTINGS_MODULE + ".") for m, _ in modules)
        if reads_settings and not _may_read_settings(rel):
            violations.add(f"settings-read {rel}")
    return violations


def _baseline() -> set[str]:
    return {
        line.strip()
        for line in BASELINE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def test_no_new_architecture_violations():
    new = collect_violations() - _baseline()
    assert not new, "New architecture violations (fix the code, do not grow the baseline):\n" + "\n".join(sorted(new))


def test_baseline_has_no_stale_lines():
    stale = _baseline() - collect_violations()
    assert not stale, (
        "Fixed already - remove these lines from tests/architecture_baseline.txt:\n" + "\n".join(sorted(stale))
    )


if __name__ == "__main__":
    import sys

    sys.stdout.write("# <rule> <file>. Only shrink this list (standard section 9).\n")
    sys.stdout.writelines(f"{v}\n" for v in sorted(collect_violations()))
