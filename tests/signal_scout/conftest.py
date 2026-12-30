import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.signal_scout.support.browser import fixture_web
from tests.signal_scout.support.mission import cli_images, cli_stack
from tests.signal_scout.support.model import native_plugin, plugin_home
from tests.signal_scout.support.stack import ROOT, ScoutEnvironment, ScoutStack, helper_changes
from tests.signal_scout.support.unit_browser import boundary
from environment import locked

__all__ = ('boundary', 'cli_images', 'cli_stack', 'fixture_web', 'native_display', 'native_plugin',
           'plugin_home', 'retain_worker_failure_artifacts', 'scout_stack')


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption('--scout-peer-environment', default=None, help='Second prepared worker for two-environment acceptance.')
    parser.addoption('--scout-environment', default=None, help='Prepared Scout environment JSON file.')
    parser.addoption('--scout-compose-file', action='append', default=[],
                     help='Additional explicit Compose file for existing Scout test stack.')


@pytest.fixture(scope="module")
def scout_stack(request: pytest.FixtureRequest) -> Iterator[ScoutStack]:
    """Restore prior running/stopped helper state; never remove persistent volumes."""
    selected = request.config.getoption('--scout-environment')
    try:
        environment = ScoutEnvironment.resolve(selected, source_root=ROOT, option="--scout-environment")
    except ValueError as error:
        pytest.fail(str(error))
    if selected:
        environment.check_networks()
    with locked(environment.test_lock):
        extra = request.config.getoption('--scout-compose-file')
        stack = ScoutStack((*environment.compose_files, *(Path(path).absolute() for path in extra)), environment=environment)
        with helper_changes(environment):
            running = set(stack.compose("ps", "--services", "--status", "running").splitlines())
            stop = [name for name in ("firewall", "proxy") if name not in running]
            try:
                stack.compose('up', '-d', '--wait', '--no-build', '--pull', 'never', '--force-recreate', 'proxy', 'firewall')
            except BaseException:
                if stop:
                    stack.compose("stop", "-t", "2", *stop)
                raise
        try:
            yield stack
        finally:
            if stop:
                with helper_changes(environment):
                    stack.compose("stop", "-t", "2", *stop)


@pytest.fixture(scope="module")
def native_display() -> Iterator[Path]:
    from tests.signal_scout.support.stack import lifecycle

    socket = lifecycle.wayland.WSLG_RUNTIME / 'wayland-0'
    if not socket.is_socket():
        pytest.skip('Native headed verification requires local WSLg')
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('WAYLAND_DISPLAY', str(socket))
        yield socket


@pytest.fixture(scope="session", autouse=True)
def retain_worker_failure_artifacts(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    selected = request.config.getoption('--scout-environment')
    yield
    if selected and request.session.testsfailed:
        environment = ScoutEnvironment.read(selected)
        assert environment.path is not None
        target = environment.path.parent / 'test-failures' / uuid.uuid4().hex
        shutil.copytree(tmp_path_factory.getbasetemp(), target, symlinks=True)
        print('Scout failure artifacts retained: ' + str(target))
