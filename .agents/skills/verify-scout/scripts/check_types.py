#!/usr/bin/env python3

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
PLUGIN = ROOT / "plugins/signal-scout"
DOCKER = ROOT / "docker/signal-scout"
IMPROVE = ROOT / ".agents/skills/improve-scout/scripts"
VERIFY = ROOT / ".agents/skills/verify-scout/scripts"
TESTS = ROOT / "tests/signal_scout"


def main() -> int:
    tools = Path(sys.executable).parent
    plugin = sorted(PLUGIN.rglob("*.py"))
    others = sorted(path for root in (DOCKER, IMPROVE, VERIFY, TESTS) for path in root.rglob("*.py"))
    others.extend(sorted((ROOT / "tests/skills").glob("test_improve_scout*.py")))
    ruff = subprocess.run([
        tools / "ruff", "check", "--isolated", "--target-version", "py311",
        "--select", "ANN", "--ignore-noqa", "--output-format", "concise", "--quiet",
        *plugin, *others,
    ], cwd=ROOT)

    with tempfile.TemporaryDirectory(prefix="scout-types-") as directory:
        imports = Path(directory)
        typecheck_package = imports / "signal_scout"
        typecheck_package.symlink_to(PLUGIN, target_is_directory=True)
        (imports / "inference_helpers.py").symlink_to(TESTS / "support/inference_fixture.py")
        ty = subprocess.run([
            tools / "ty", "check", "--python-version", "3.11", "--python", sys.executable,
            "--extra-search-path", IMPROVE, "--extra-search-path", VERIFY,
            "--extra-search-path", DOCKER,
            "--extra-search-path", PLUGIN, "--extra-search-path", imports,
            "--error-on-warning", "--output-format", "concise",
            *(typecheck_package / path.relative_to(PLUGIN) for path in plugin), *others,
        ], cwd=ROOT, text=True, stdout=subprocess.PIPE)
        if ty.returncode:
            print(ty.stdout.replace(str(typecheck_package), str(PLUGIN.relative_to(ROOT))), end="")

    if ruff.returncode or ty.returncode:
        return 1
    print(f"Scout type checks passed for {len(plugin) + len(others)} Python files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
