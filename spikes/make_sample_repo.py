"""Helper module to generate a deterministic sample git repository for graphify testing."""

from __future__ import annotations

import subprocess
from pathlib import Path


def make_sample_repo(target: Path) -> dict[str, list[list[str]]]:
    """Create a sample git repository at target and return the ground truth edges."""
    target.mkdir(parents=True, exist_ok=True)

    pkg_dir = target / "pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    web_dir = target / "web"
    web_dir.mkdir(parents=True, exist_ok=True)

    # Python files
    (pkg_dir / "a.py").write_text(
        'class Base:\n    def run(self) -> None:\n        print("Base running")\n',
        encoding="utf-8",
    )

    (pkg_dir / "b.py").write_text(
        "from pkg.a import Base\n\n"
        "class Child(Base):\n"
        "    def run(self) -> None:\n"
        '        print("Child running")\n\n'
        "def helper() -> None:\n"
        "    Base().run()\n",
        encoding="utf-8",
    )

    (pkg_dir / "c.py").write_text(
        "from pkg.b import helper\n\n"
        "def main() -> None:\n"
        "    helper()\n\n"
        'if __name__ == "__main__":\n'
        "    main()\n",
        encoding="utf-8",
    )

    # TypeScript files
    (web_dir / "types.ts").write_text(
        "export interface User {\n  id: string;\n  name: string;\n}\n",
        encoding="utf-8",
    )

    (web_dir / "api.ts").write_text(
        'import { User } from "./types";\n\n'
        "export function fetchUser(id: string): User {\n"
        '  return { id, name: "Alice" };\n'
        "}\n",
        encoding="utf-8",
    )

    (web_dir / "ui.ts").write_text(
        'import { fetchUser } from "./api";\n\n'
        "export function renderUser(id: string): void {\n"
        "  const user = fetchUser(id);\n"
        "  console.log(user);\n"
        "}\n",
        encoding="utf-8",
    )

    # Git init and commit
    subprocess.run(["git", "init"], cwd=target, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Gladron Probe"], cwd=target, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "probe@gladron.local"], cwd=target, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=target, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial sample commit"], cwd=target, check=True, capture_output=True)

    ground_truth: dict[str, list[list[str]]] = {
        "imports": [
            ["pkg/b.py", "pkg/a.py"],
            ["pkg/c.py", "pkg/b.py"],
            ["web/api.ts", "web/types.ts"],
            ["web/ui.ts", "web/api.ts"],
        ],
        "inherits": [
            ["Child", "Base"],
        ],
        "calls": [
            ["main", "helper"],
            ["helper", "run"],
            ["renderUser", "fetchUser"],
        ],
    }

    return ground_truth
