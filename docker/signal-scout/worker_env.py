#!/usr/bin/env python3
"""Prepare and operate one retained, project-owned named-worker environment."""

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import IO, cast
import uuid

from environment import ENGINE_LABEL, LABEL, ScoutEnvironment, command, locked, prepare, publish


def stop(environment: ScoutEnvironment) -> None:
    environment.verify_engine()
    with locked(environment.test_lock, blocking=False), locked(environment.browser_lock, blocking=False):
        identifiers = command(['docker', 'ps', '-aq', '--no-trunc', '--filter',
                               'label=com.docker.compose.project=' + environment.project]).splitlines()
        if not identifiers:
            return
        records = json.loads(command(['docker', 'inspect', *identifiers]))
        for item in records:
            labels = item['Config']['Labels']
            if labels.get(LABEL) != environment.worker_id or labels.get(ENGINE_LABEL) != environment.engine_id:
                raise RuntimeError('Foreign container occupies selected worker project; inspect exact owner.')
            if labels.get('com.docker.compose.service') not in {'proxy', 'firewall'}:
                raise RuntimeError('Worker browser or mission remains; inspect its owner before stopping helpers.')
        for item in records:
            if item['State']['Running']:
                command(['docker', 'stop', '-t', '5', item['Id']])


def _test_runner_args(args: Sequence[str], parser: argparse.ArgumentParser) -> list[str]:
    runner, pytest_plugin_args = [], []
    remaining = iter(args)
    for arg in remaining:
        if arg == '--':
            break
        name, joined, _ = arg.partition('=')
        if name not in {'--scout-peer-environment', '--scout-compose-file'}:
            runner.append(arg)
            continue
        pytest_plugin_args.append(arg)
        if not joined:
            path = next(remaining, None)
            if path is None or path.startswith('-'):
                parser.error(f'{name} requires a path')
            pytest_plugin_args.append(path)
    return [*runner, '--', *pytest_plugin_args, *remaining]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'build', 'smoke', 'test', 'stop'))
    parser.add_argument('--worker', default=os.environ.get('PSTACK_WORKER_DESCRIPTOR'), type=Path,
                        help='Immutable named-worker descriptor, defaults to PSTACK_WORKER_DESCRIPTOR.')
    parser.add_argument('--url', default='https://example.com', help='Browser-only smoke destination.')
    args, test_args = parser.parse_known_args(argv)
    if not args.worker:
        parser.error('--worker or PSTACK_WORKER_DESCRIPTOR is required.')
    if test_args and args.action != 'test':
        parser.error('Unexpected arguments: ' + ' '.join(test_args))
    environment = prepare(args.worker)
    if args.action == 'prepare':
        print(json.dumps({'environment': str(environment.path), 'project': environment.project,
                          'source_root': str(environment.source_root)}))
        return 0
    if args.action == 'stop':
        stop(environment)
        return 0
    environment.check_networks()
    if args.action == 'build':
        # health: allow HX006 -- Foreground image builds wait for downloads until completion or operator cancellation.
        result = subprocess.run(environment.compose + ['build', 'scout', 'browser', 'proxy'],
                                cwd=environment.source_root, check=False)
    elif args.action == 'smoke':
        result = subprocess.run([sys.executable, str(environment.source_root / 'docker/signal-scout/browser_smoke.py'),
                                 '--environment', str(environment.path), args.url], cwd=environment.source_root, check=False)
    else:
        if test_args[:1] == ['--']:
            test_args = test_args[1:]
        if not test_args:
            parser.error('test requires explicit test paths or selections.')
        argv = [str(environment.source_root / 'scripts/run_tests.sh'), *_test_runner_args(test_args, parser),
                '--scout-environment=' + str(environment.path)]
        directory = cast(Path, environment.path).parent / 'test-runs' / uuid.uuid4().hex
        directory.mkdir(parents=True)
        publish(directory / 'command.json', {'command': argv, 'source_root': str(environment.source_root)})
        with (directory / 'output.txt').open('wb') as output:
            result = subprocess.Popen(argv, cwd=environment.source_root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for line in cast(IO[bytes], result.stdout):
                output.write(line)
                output.flush()
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            result.wait()
        publish(directory / 'result.json', {'exit_code': result.returncode})
        print('Scout test receipt: ' + str(directory))
    return result.returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
