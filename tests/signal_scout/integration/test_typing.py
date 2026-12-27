import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.signal_scout.support.stack import ROOT

CHECKER = Path(".agents/skills/verify-scout/scripts/check_types.py")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for directory in (
        CHECKER.parent, ".agents/skills/improve-scout/scripts", "docker/signal-scout",
        "plugins/signal-scout", "tests/signal_scout/support", "tests/skills",
    ):
        (tmp_path / directory).mkdir(parents=True)
    shutil.copyfile(ROOT / CHECKER, tmp_path / CHECKER)
    (tmp_path / "plugins/signal-scout/__init__.py").touch()
    (tmp_path / "tests/signal_scout/support/inference_fixture.py").write_text("value: int = 1\n")
    (tmp_path / "tests/skills/test_other.py").write_text("def unrelated(x): return x\n")
    (tmp_path / "run_agent.py").write_text("value: int = 'unrelated'\n")
    return tmp_path


def check(checkout: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, CHECKER], cwd=checkout, env={"HOME": str(checkout)},
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def test_IN_002_checks_typed_imports(checkout: Path) -> None:
    plugin = checkout / "plugins/signal-scout"
    (plugin / "triage.py").write_text(
        "class Request: pass\n"
        "class State: pass\n"
        "def decide(request: Request, state: State) -> None: pass\n"
    )
    (checkout / "tests/signal_scout/test_fixture.py").write_text(
        "from inference_helpers import value\ncount: int = value\n"
    )
    caller = plugin / "caller.py"
    imports = "from .triage import Request, State, decide\n"
    caller.write_text(imports + "decide(Request(), State())\n")
    valid = check(checkout)
    assert valid.returncode == 0, valid.stdout

    caller.write_text(imports + "decide(State(), Request())\n")
    swapped = check(checkout)
    assert swapped.returncode == 1, swapped.stdout
    assert "plugins/signal-scout/caller.py" in swapped.stdout
    assert "invalid-argument-type" in swapped.stdout


def test_IN_002_checks_missing_annotations(checkout: Path) -> None:
    files = (
        "plugins/signal-scout/new.py", "docker/signal-scout/new.py",
        ".agents/skills/improve-scout/scripts/new.py", ".agents/skills/verify-scout/scripts/new.py",
        "tests/signal_scout/support/new.py", "tests/skills/test_improve_scout_new.py",
    )
    for path in files:
        (checkout / path).write_text("def missing(value):  # noqa\n    return value\n")
    result = check(checkout)
    assert result.returncode == 1, result.stdout
    for path in files:
        assert path in result.stdout
    assert "ANN001" in result.stdout
    assert "ANN201" in result.stdout
