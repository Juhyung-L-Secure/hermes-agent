from __future__ import annotations

import base64
import json
import os
import selectors
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from subprocess import CompletedProcess, Popen
from typing import TYPE_CHECKING, TypeAlias

import pytest

from tests.signal_scout.support.stack import lifecycle

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import Counts, ReadCounts, WebFixture
    from tests.signal_scout.support.stack import Project, ScoutStack

    CliStack: TypeAlias = tuple[ScoutStack, list[str], ReadCounts, Counts]

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "docker/signal-scout/mission_run.py"


@pytest.fixture(scope="module")
def cli_images(tmp_path_factory: pytest.TempPathFactory, scout_stack: ScoutStack) -> Iterator[Path]:
    directory = tmp_path_factory.mktemp("scout-cli-inference")
    owner = uuid.uuid4().hex
    prefix = "scout-cli-fixture-" + owner
    image, volume = prefix + ":local", prefix + "-auth"
    source = Path(__file__).with_name("inference_fixture.py")
    subprocess.run(["cp", str(source), str(directory / "sitecustomize.py")], check=True)
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 4102444800}).encode()).decode().rstrip("=")
    auth = {"version": 1, "providers": {"openai-codex": {"tokens": {
        "access_token": "e30." + payload + ".offline", "refresh_token": "offline-fixture-refresh"}}}}
    dockerfile = directory / "Dockerfile"
    dockerfile.write_text("FROM " + scout_stack.image("scout") + "\n"
        "COPY --chown=10000:10000 sitecustomize.py /opt/fixture/sitecustomize.py\n"
        "ENV PYTHONPATH=/opt/fixture:/opt/hermes\n"
        "LABEL io.signal-scout.fixture=" + owner + "\n"
        "RUN python -c " + __import__("shlex").quote("from pathlib import Path; Path('/var/lib/scout/auth.json').write_text(" + repr(json.dumps(auth)) + ")") + "\n")
    lifecycle.checked(["docker", "build", "-q", "-t", image, str(directory)], timeout=120)
    override = directory / "images.yaml"
    override.write_text("services:\n  scout:\n    image: " + image + "\n"
        "    extra_hosts:\n      discord.com: 127.0.0.1\n    volumes: !override\n"
        "      - " + volume + ":/var/lib/scout\n      - scout-logs:/var/lib/scout/logs\nvolumes:\n  " + volume + ":\n    labels:\n      io.signal-scout.fixture: " + owner + "\n")
    image_id = lifecycle.checked(["docker", "image", "inspect", image, "--format", "{{.Id}}"])
    expected = {scout_stack.environment.volume(name) for name in ("scout-auth", "scout-logs")}
    existing = sorted(set(lifecycle.checked(["docker", "volume", "ls", "-q"]).splitlines()) & expected)
    before_volumes = lifecycle.checked(["docker", "volume", "inspect", *existing, "--format", "{{.Name}} {{.CreatedAt}}"]) if existing else ""
    yield override
    after_volumes = lifecycle.checked(["docker", "volume", "inspect", *existing, "--format", "{{.Name}} {{.CreatedAt}}"]) if existing else ""
    assert before_volumes == after_volumes
    identifier = scout_stack.environment.volume(volume)
    if lifecycle.checked(['docker', 'volume', 'ls', '-q', '--filter', 'name=^' + identifier + '$']):
        info = json.loads(lifecycle.checked(["docker", "volume", "inspect", identifier]))[0]
        assert info['Name'] == identifier and info['Labels']['io.signal-scout.fixture'] == owner
        lifecycle.checked(["docker", "volume", "rm", identifier])
    info = json.loads(lifecycle.checked(["docker", "image", "inspect", image]))[0]
    assert info['Id'] == image_id and info['Config']['Labels']['io.signal-scout.fixture'] == owner
    lifecycle.checked(["docker", "image", "rm", image])


@pytest.fixture(scope="module")
def cli_stack(cli_images: Path, fixture_web: WebFixture) -> CliStack:
    stack, _, counts, baseline = fixture_web
    command = [sys.executable, str(CLI)]
    for path in (*stack.browser_compose_files, cli_images):
        command += ["--compose-file", str(path)]
    command += ["--config", str(stack.browser_config_path)]
    return stack, command, counts, baseline


def assert_clean(stack: Project) -> None:
    for service in ("scout", "browser"):
        assert lifecycle.checked(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + stack.project + "",
            "--filter", "label=com.docker.compose.service=" + service]) == ""


def helper_state(stack: ScoutStack) -> set[str]:
    return set(stack.compose("ps", "--services", "--status", "running").splitlines()) & {"proxy", "firewall"}


def browser_runs(stack: ScoutStack) -> set[str]:
    return set(json.loads(stack.exec_proxy(r"""
import json,re
from pathlib import Path
print(json.dumps(sorted({match for path in Path('/var/log/scout').glob('browser.log*')
    for match in re.findall(r'run=([0-9a-f]{32}) origin=',path.read_text())})))
""")))


def receipt(directory: Path, result: CompletedProcess[str]) -> None:
    (directory / "stdout.txt").write_text(result.stdout)
    (directory / "stderr.txt").write_text(result.stderr)
    (directory / "exit.txt").write_text(str(result.returncode) + "\n")


def wait_for_text(child: Popen[str], text: str, prefix: str = "", *, timeout: float = 60) -> str:
    selector = selectors.DefaultSelector()
    assert child.stderr is not None
    selector.register(child.stderr, selectors.EVENT_READ)
    lines = [prefix]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert child.poll() is None, "Mission exited before expected progress\n" + "".join(lines)
        for key, _ in selector.select(timeout=0.2):
            lines.append(os.read(key.fd, 65536).decode(errors="replace"))
            if text in "".join(lines):
                selector.close()
                return "".join(lines)
    raise AssertionError("Mission never reached expected progress\n" + "".join(lines))


def wait_pending(child: Popen[str], *, timeout: float = 60) -> str:
    return wait_for_text(child, "Scout model working (step 1).", timeout=timeout)
