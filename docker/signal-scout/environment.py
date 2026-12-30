from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import Literal, NotRequired, Self, TypedDict, overload
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[2]
LABEL = 'io.signal-scout.worker'
ENGINE_LABEL = 'io.signal-scout.engine'


def state_directory(*parts: str, use_xdg: bool = True) -> Path:
    state_home = os.environ.get('XDG_STATE_HOME') if use_xdg else None
    directory = Path(state_home) if state_home else Path.home().resolve()
    if not directory.is_absolute():
        raise ValueError('Scout state directory must be absolute.')
    if state_home:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    parents = () if state_home else ('.local', 'state')
    for index, part in enumerate((*parents, 'signal-scout', *parts)):
        directory /= part
        directory.mkdir(mode=0o700, exist_ok=True)
        metadata = directory.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid()
                or index >= len(parents) and metadata.st_mode & 0o077):
            raise ValueError('Unsafe Scout state directory.')
    return directory


def project_lock(project: str, kind: Literal['browser', 'tests']) -> Path:
    if not re.fullmatch('[a-z0-9][a-z0-9_-]*', project):
        raise ValueError('Invalid Scout project identity.')
    return state_directory('locks', use_xdg=False) / f'{project}.{kind}.lock'


def command(argv: Sequence[str], *, cwd: str | Path | None = None, timeout: float = 60) -> str:
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError('Environment command failed: ' + ' '.join(argv[:3]) + '\n' + result.stderr[-2000:])
    return result.stdout.strip()


def publish(path: Path, value: Mapping[str, object]) -> None:
    publish_bytes(path, (json.dumps(value, indent=2) + '\n').encode())


def publish_bytes(path: Path, contents: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def locked(path: Path, *, blocking: bool = True) -> Generator[None, None, None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise RuntimeError('Selected Scout environment is in use.') from None
        yield
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class WorkerDescriptor:
    worker_id: str
    repository_id: str
    git_common_dir: str
    name: str
    branch: str
    worktree: str
    initial_commit: str

    @classmethod
    def read(cls, path: str | Path) -> Self:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        fields = {'schema_version', *cls.__dataclass_fields__}
        if not isinstance(value, dict) or set(value) != fields or type(value['schema_version']) is not int or value['schema_version'] != 1:
            raise ValueError('Unsupported worker descriptor.')
        value.pop('schema_version')
        if any(not isinstance(item, str) or not item for item in value.values()):
            raise ValueError('Invalid worker descriptor values.')
        value['worker_id'] = str(uuid.UUID(value['worker_id']))
        if (value['name'] != value['branch'] or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}', value['name'])
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['initial_commit'])):
            raise ValueError('Invalid worker branch or initial commit.')
        source, common = Path(value['worktree']), Path(value['git_common_dir'])
        if not source.is_absolute() or not common.is_absolute():
            raise ValueError('Worker paths must be absolute.')
        source, common = source.resolve(strict=True), common.resolve(strict=True)
        actual = Path(command(['git', 'rev-parse', '--git-common-dir'], cwd=source))
        if not actual.is_absolute():
            actual = source / actual
        if actual.resolve() != common or command(['git', 'symbolic-ref', '--short', 'HEAD'], cwd=source) != value['branch']:
            raise ValueError('Worker checkout does not match descriptor Git ownership.')
        command(['git', 'cat-file', '-e', value['initial_commit'] + '^{commit}'], cwd=source)
        if not (source / 'docker/signal-scout/compose.yaml').is_file():
            raise ValueError('Worker checkout has no Scout environment adapter.')
        value.update(worktree=str(source), git_common_dir=str(common))
        return cls(**value)


@dataclass(frozen=True)
class ScoutEnvironment:
    source_root: Path
    compose_files: tuple[Path, ...]
    config_path: Path
    project: str
    restricted_subnet: str | None
    outbound_subnet: str | None
    public_subnet: str
    public6_subnet: str
    worker_id: str | None = None
    engine_id: str | None = None
    path: Path | None = None

    @property
    def compose(self) -> list[str]:
        return ['docker', 'compose', *[part for path in self.compose_files for part in ('-f', str(path))]]

    @property
    def network(self) -> dict[str, str]:
        address = self.restricted_subnet
        if address is None:
            address = yaml.safe_load(self.config_path.read_text())['scout_network']['subnet']
        subnet = ipaddress.ip_network(address)
        return {'subnet': str(subnet), 'gateway': str(subnet[1]),
                'proxy_address': str(subnet[2]), 'scout_address': str(subnet[3]), 'browser_address': str(subnet[4])}

    @property
    def public4(self) -> str:
        return str(ipaddress.ip_network(self.public_subnet)[2])

    @property
    def public6(self) -> str:
        return str(ipaddress.ip_network(self.public6_subnet)[2])

    @property
    def fixture_network(self) -> str:
        return self.project + '-protection-fixture' if self.worker_id else 'signal-scout-protection-fixture'

    @property
    def test_lock(self) -> Path:
        return project_lock(self.project, 'tests')

    @property
    def browser_lock(self) -> Path:
        return project_lock(self.project, 'browser')

    def volume(self, name: str) -> str:
        return self.project + '_' + name

    @classmethod
    def default(
        cls, *, source_root: str | Path = ROOT, compose_files: Sequence[str | Path] | None = None,
        config_path: str | Path | None = None,
    ) -> Self:
        source_root = Path(source_root).resolve()
        config_path = Path(config_path or source_root / 'docker/signal-scout/config.yaml').absolute()
        return cls(source_root, tuple(Path(p).absolute() for p in (compose_files or (source_root / 'docker/signal-scout/compose.yaml',))),
                   config_path, 'signal-scout-bootstrap', None, None,
                   '11.203.247.0/29', '2606:4700:ffff:fffe::/64')

    @overload
    @classmethod
    def resolve(
        cls, path: str | Path | None = None, *, source_root: str | Path = ROOT,
        option: str = "--environment", explicit_files: Literal[False] = False,
    ) -> Self: ...

    @overload
    @classmethod
    def resolve(
        cls, path: str | Path | None = None, *, source_root: str | Path = ROOT,
        option: str = "--environment", explicit_files: bool,
    ) -> Self | None: ...

    @classmethod
    def resolve(
        cls, path: str | Path | None = None, *, source_root: str | Path = ROOT,
        option: str = "--environment", explicit_files: bool = False,
    ) -> Self | None:
        if path:
            return cls.read(path)
        if explicit_files:
            return None
        if os.environ.get('PSTACK_WORKER_DESCRIPTOR') or (Path(source_root) / '.git').is_file():
            raise ValueError('Worker operation requires explicit ' + option + '; default stack is protected.')
        return cls.default(source_root=source_root)

    @classmethod
    def read(cls, path: str | Path) -> Self:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        expected = {'schema_version', 'source_root', 'compose_files', 'config_path', 'project', 'restricted_subnet',
                    'outbound_subnet', 'public_subnet', 'public6_subnet', 'worker_id', 'engine_id', 'path'}
        if (not isinstance(value, dict) or set(value) != expected
                or type(value['schema_version']) is not int or value.pop('schema_version') != 1):
            raise ValueError('Unsupported Scout environment.')
        for key in ('source_root', 'config_path', 'path'):
            if not isinstance(value[key], str) or not Path(value[key]).is_absolute():
                raise ValueError('Invalid Scout environment path.')
            value[key] = Path(value[key])
        if not isinstance(value['compose_files'], list) or not value['compose_files']:
            raise ValueError('Invalid environment Compose files.')
        value['compose_files'] = tuple(Path(p) for p in value['compose_files'])
        if any(not p.is_absolute() for p in value['compose_files']):
            raise ValueError('Environment Compose paths must be absolute.')
        if any(not isinstance(value[key], str) or not value[key] for key in ('worker_id', 'engine_id', 'project')):
            raise ValueError('Invalid environment identity.')
        worker = str(uuid.UUID(value['worker_id']))
        value['worker_id'] = worker
        if value['project'] != 'scout-worker-' + uuid.UUID(worker).hex:
            raise ValueError('Invalid environment project identity.')
        for key, version, prefix in (('restricted_subnet', 4, 29), ('outbound_subnet', 4, 29),
                                     ('public_subnet', 4, 29), ('public6_subnet', 6, 64)):
            network = ipaddress.ip_network(value[key])
            if network.version != version or network.prefixlen != prefix:
                raise ValueError('Invalid environment address allocation.')
        return cls(**value)

    def verify_engine(self) -> None:
        if self.engine_id and command(['docker', 'info', '--format', '{{.ID}}']) != self.engine_id:
            raise RuntimeError('Scout environment belongs to another Docker engine; prepare it on this engine.')

    def check_networks(self) -> None:
        self.verify_engine()
        wanted = [ipaddress.ip_network(item) for item in (self.restricted_subnet, self.outbound_subnet,
                                                         self.public_subnet, self.public6_subnet) if item]
        owned_routes = {'br-' + item[:12] for item in own_network_ids(self.worker_id)}
        for network, labels, name in occupied_networks():
            if any(network.version == item.version and network.overlaps(item) for item in wanted):
                own_docker = bool(self.worker_id) and labels.get(LABEL) == self.worker_id and labels.get(ENGINE_LABEL) == self.engine_id
                own_route = name in owned_routes
                if not own_docker and not own_route:
                    raise RuntimeError('Allocated Scout subnet is occupied by another resource: ' + str(network))


def own_network_ids(worker_id: str | None) -> list[str]:
    if not worker_id:
        return []
    return command(['docker', 'network', 'ls', '-q', '--no-trunc', '--filter', 'label=' + LABEL + '=' + worker_id]).splitlines()


_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def occupied_networks() -> list[tuple[_Network, dict[str, str], str]]:
    identifiers = command(['docker', 'network', 'ls', '-q']).splitlines()
    values = []
    if identifiers:
        for network in json.loads(command(['docker', 'network', 'inspect', *identifiers])):
            for item in network['IPAM']['Config'] or []:
                if item.get('Subnet'):
                    values.append((ipaddress.ip_network(item['Subnet'], strict=False), network.get('Labels') or {}, network['Name']))
    for family in ([], ['-6']):
        for item in json.loads(command(['ip', '-j', *family, 'route', 'show'])):
            if item.get('dst') and item['dst'] != 'default':
                values.append((ipaddress.ip_network(item['dst'], strict=False), {}, item.get('dev', '')))
    return values


class _Reservation(TypedDict):
    descriptor: dict[str, str]
    addresses: dict[str, str]


class _ServiceOverride(TypedDict):
    image: str
    labels: dict[str, str]
    build: NotRequired[dict[str, str]]
    networks: NotRequired[dict[str, dict[str, str]]]


def allocation(index: int) -> dict[str, str]:
    return {'restricted_subnet': str(ipaddress.ip_network((int(ipaddress.ip_address('172.28.0.0')) + index * 16, 29))),
            'outbound_subnet': str(ipaddress.ip_network((int(ipaddress.ip_address('172.28.0.0')) + index * 16 + 8, 29))),
            'public_subnet': str(ipaddress.ip_network((int(ipaddress.ip_address('11.204.0.0')) + index * 8, 29))),
            'public6_subnet': str(ipaddress.ip_network((int(ipaddress.ip_address('2606:4700:fffe::')) + index * 2**64, 64)))}


def prepare(descriptor: str | Path, *, state_root: str | Path | None = None) -> ScoutEnvironment:
    worker = WorkerDescriptor.read(descriptor)
    engine = command(['docker', 'info', '--format', '{{.ID}}'])
    engine_key = hashlib.sha256(engine.encode()).hexdigest()[:24]
    if state_root is None:
        state_root = state_directory() / 'worker-environments'
        state_root.mkdir(mode=0o700, exist_ok=True)
        info = state_root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Unsafe Scout worker directory.')
    root = Path(state_root) / engine_key
    directory = root / worker.worker_id
    path = directory / 'environment.json'
    with locked(root / 'allocation.lock'):
        registry_path = root / 'allocations.json'
        registry: dict[str, _Reservation] = json.loads(registry_path.read_text()) if registry_path.exists() else {}
        if worker.worker_id in registry:
            reservation = registry[worker.worker_id]
            if reservation['descriptor'] != asdict(worker):
                raise ValueError('Worker identity changed; retained environment requires operator reconciliation.')
            addresses = reservation['addresses']
        else:
            occupied = [item[0] for item in occupied_networks()]
            for reservation in registry.values():
                occupied += [ipaddress.ip_network(item) for item in reservation['addresses'].values()]
            for index in range(4096):
                addresses = allocation(index)
                candidates = [ipaddress.ip_network(item) for item in addresses.values()]
                if not any(a.version == b.version and a.overlaps(b) for a in candidates for b in occupied):
                    break
            else:
                raise RuntimeError('Scout worker network allocation pool exhausted.')
            registry[worker.worker_id] = {'descriptor': asdict(worker), 'addresses': addresses}
            publish(registry_path, registry)
        source = Path(worker.worktree)
        env = ScoutEnvironment(source, (source / 'docker/signal-scout/compose.yaml', directory / 'compose.yaml'),
                               directory / 'config.yaml', 'scout-worker-' + uuid.UUID(worker.worker_id).hex,
                               **addresses, worker_id=worker.worker_id, engine_id=engine, path=path)
        env.check_networks()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        config = yaml.safe_load((source / 'docker/signal-scout/config.yaml').read_text())
        config['scout_network'].update({key: value for key, value in env.network.items() if key != 'gateway'})
        config_contents = yaml.safe_dump(config)
        with locked(env.test_lock, blocking=False), locked(env.browser_lock, blocking=False):
            config_path = env.config_path
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(config_contents)
                os.fchmod(handle.fileno(), 0o444)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(config_path)
            labels = {LABEL: worker.worker_id, ENGINE_LABEL: engine}
            services: dict[str, _ServiceOverride] = {}
            for service, target in (('scout', 'runtime'), ('browser', 'browser'), ('proxy', 'network'), ('firewall', 'network')):
                services[service] = {'image': env.project + '-' + target + ':local', 'labels': labels}
                if service != 'firewall':
                    services[service]['build'] = {'context': str(source), 'dockerfile': 'docker/signal-scout/Dockerfile', 'target': target}
                if service in {'scout', 'proxy', 'firewall'}:
                    address_key = {'scout': 'scout_address', 'proxy': 'proxy_address', 'firewall': 'browser_address'}[service]
                    services[service]['networks'] = {'restricted': {'ipv4_address': env.network[address_key]}}
            override = {'name': env.project, 'configs': {'scout-operating': {'file': str(env.config_path)}}, 'services': services,
                        'networks': {key: {'labels': labels, 'ipam': {'config': [{'subnet': subnet}]}}
                                     for key, subnet in (('restricted', env.restricted_subnet), ('outbound', env.outbound_subnet))},
                        'volumes': {key: {'labels': labels} for key in ('scout-auth', 'scout-logs')}}
            # Compose appends IPAM entries unless the list is explicitly replaced.
            compose = yaml.safe_dump(override)
            compose = compose.replace('config:\n', 'config: !override\n')
            (directory / 'compose.yaml').write_text(compose)
            value = asdict(env)
            value.update(schema_version=1, source_root=str(source), compose_files=[str(p) for p in env.compose_files],
                         config_path=str(env.config_path), path=str(path))
            publish(path, value)
    return env
