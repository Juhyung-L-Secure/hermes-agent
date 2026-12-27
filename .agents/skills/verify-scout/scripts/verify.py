#!/usr/bin/env python3
"""Record existing Scout operator journeys without changing runtime behavior."""

import argparse
from collections.abc import Sequence
import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, NotRequired, TypedDict

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[4]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker/signal-scout/compose.yaml")]
if TYPE_CHECKING:
    import browser_run as lifecycle
else:
    spec = importlib.util.spec_from_file_location("scout_verify_lifecycle", ROOT / "docker/signal-scout/browser_run.py")
    if spec is None or spec.loader is None:
        raise ImportError("Could not load Scout browser lifecycle.")
    lifecycle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lifecycle)
from environment import ScoutEnvironment


class Container(TypedDict):
    id: str
    service: str | None
    running: bool
    health: str | None
    image: str
    ports: dict[str, list[dict[str, str]]]


class Preflight(TypedDict):
    ok: bool
    project: str
    images: dict[str, str]
    containers: list[Container]
    helpers_needing_start: list[str]
    provider_auth_checked: bool
    provider_auth_required: bool


class Provenance(TypedDict):
    git_head: str
    tracked_diff_sha256: str
    host_source_sha256: dict[str, str]


class _Receipt(Provenance):
    feature: str
    entry_point: str
    command: list[str]
    images: dict[str, str]
    before: list[Container]
    original_volumes: list[str]
    exit_code: NotRequired[int]
    result: NotRequired[dict[str, object]]
    elapsed_seconds: NotRequired[float]
    after: NotRequired[list[Container]]
    cleanup_checks: NotRequired[dict[str, bool]]
    stopped_helper_ids: NotRequired[list[str]]
    verified: NotRequired[bool]
    failure: NotRequired[str | None]


def command(args: Sequence[str], timeout: float = lifecycle.DOCKER_COMMAND_TIMEOUT) -> str:
    return lifecycle.checked(args, timeout=timeout)


def inventory(project: str) -> list[Container]:
    identifiers = command(["docker", "ps", "-aq", "--no-trunc", "--filter",
                           "label=com.docker.compose.project=" + project]).splitlines()
    if not identifiers:
        return []
    records: list[lifecycle.ContainerInfo] = json.loads(command(["docker", "inspect", *identifiers]))
    return [{"id": item["Id"], "service": item["Config"]["Labels"].get("com.docker.compose.service"),
             "running": item["State"]["Running"], "health": item["State"].get("Health", {}).get("Status"),
             "image": item["Image"], "ports": item["HostConfig"].get("PortBindings") or {}}
            for item in records]


def volumes(project: str) -> list[str]:
    return sorted(command(["docker", "volume", "ls", "-q", "--filter",
                           "label=com.docker.compose.project=" + project]).splitlines())


def check_locks(environment: ScoutEnvironment, *, own_test_lock: bool = False) -> None:
    paths = [Path(tempfile.gettempdir()) / (environment.project + ".browser.lock")]
    if not own_test_lock:
        paths.append(environment.test_lock)
    for path in paths:
        if path.exists():
            with path.open("r") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def doctor(environment: ScoutEnvironment | None = None, *, own_test_lock: bool = False) -> Preflight:
    environment = environment or ScoutEnvironment.default()
    if environment.worker_id:
        environment.check_networks()
    run = lifecycle.BrowserRun(environment=environment)
    check_locks(environment, own_test_lock=own_test_lock)
    images = {service: json.loads(command(["docker", "image", "inspect", definition["image"]]))[0]["Id"]
              for service, definition in run.model["services"].items()}
    containers = inventory(run.project)
    if any(item["service"] in {"scout", "browser"} for item in containers):
        raise RuntimeError("Existing Scout/browser run requires owner inspection.")
    for service in ("proxy", "firewall"):
        matches = [item for item in containers if item["service"] == service]
        if len(matches) > 1:
            raise RuntimeError("Multiple shared helper containers require owner inspection.")
        for item in matches:
            if item["running"]:
                if item["health"] != "healthy":
                    raise RuntimeError("Running helper is not healthy.")
    return {"ok": True, "project": run.project,
            "images": images, "containers": containers,
            "helpers_needing_start": [service for service in ("proxy", "firewall")
                                      if not any(item["service"] == service and item["running"] for item in containers)],
            "provider_auth_checked": False, "provider_auth_required": False}


def provenance(root: Path = ROOT) -> Provenance:
    names = command(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "--",
                     "docker/signal-scout", "plugins/signal-scout", "tests/signal_scout",
                     "scripts/run_tests.sh", "scripts/run_tests_parallel.py",
                     ".agents/skills/verify-scout"]).splitlines()
    hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
              for name in sorted(set(names)) if (root / name).is_file()}
    diff = subprocess.run(["git", "diff", "--binary"], cwd=root, capture_output=True, check=True).stdout
    return {"git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
            "tracked_diff_sha256": hashlib.sha256(diff).hexdigest(), "host_source_sha256": hashes}


def save(path: Path, value: Preflight | _Receipt) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def prove(args: argparse.Namespace, environment: ScoutEnvironment) -> int:
    root = environment.source_root
    directory = args.evidence_dir.resolve() if args.evidence_dir else Path(tempfile.mkdtemp(prefix="scout-verification-"))
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise RuntimeError("Evidence directory must be empty; existing proof will not be overwritten.")
    print("Evidence: " + str(directory), flush=True)
    lock_path = environment.test_lock
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        preflight = doctor(environment, own_test_lock=True)
        save(directory / "doctor.json", preflight)
        run = lifecycle.BrowserRun(environment=environment)
        config = lifecycle.settings.load_settings(environment.config_path)
        before = preflight["containers"]
        original_volumes = volumes(run.project)
        python = Path(sys.executable)
        operation = ([str(python), str(root / "docker/signal-scout/browser_smoke.py"),
                      *(["--environment", str(environment.path)] if environment.path else []), args.url]
                     if args.action == "smoke" else environment.compose + ["run", "--rm", "--no-deps", "-T", "scout", "status"])
        receipt: _Receipt = {
            "feature": "browser-smoke" if args.action == "smoke" else "runtime-status",
            "entry_point": "operator-cli", "command": operation, "images": preflight["images"],
            "before": before, "original_volumes": original_volumes, **provenance(root),
        }
        save(directory / "receipt.json", receipt)
        started = time.monotonic()
        failure = None
        try:
            with (directory / "command.stdout.txt").open("w") as stdout, (directory / "command.stderr.txt").open("w") as stderr:
                result = subprocess.run(operation, cwd=root, stdout=stdout, stderr=stderr)
            receipt["exit_code"] = result.returncode
            if result.returncode:
                raise RuntimeError("Operator journey failed; inspect captured output.")
            value = json.loads((directory / "command.stdout.txt").read_text())
            if args.action == "smoke":
                if value != {"success": True, "sandbox": "verified", "observation": "completed"}:
                    raise RuntimeError("Smoke did not report completed navigation/observation.")
            elif (value.get("plugin") != "signal-scout" or not value.get("version")
                  or value.get("readiness") != {"status": "ready", "research": "not_implemented",
                                                 "research_security": "not_implemented"}):
                raise RuntimeError("Unexpected native status result.")
            receipt["result"] = value
        except BaseException as exc:
            failure = type(exc).__name__ + ": " + str(exc)
        finally:
            receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
            try:
                after = inventory(run.project)
                running_before = {item["service"] for item in before if item["running"]}
                stopped = []
                for item in after:
                    if item["service"] in {"proxy", "firewall"} and item["service"] not in running_before and item["running"]:
                        grace = config["scout_lifecycle"]["shutdown_timeout"]
                        command(["docker", "stop", "-t", str(grace), item["id"]],
                                timeout=grace + lifecycle.DOCKER_COMMAND_TIMEOUT)
                        stopped.append(item["id"])
                after = inventory(run.project)
                checks = {"no_new_scout_or_browser": not any(item["service"] in {"scout", "browser"} for item in after),
                          "original_volumes_retained": set(original_volumes).issubset(volumes(run.project)),
                          "helper_running_state_restored": {item["service"] for item in after if item["running"]} == running_before,
                          "evidence_retained": all((directory / name).is_file() for name in (
                              "receipt.json", "doctor.json", "command.stdout.txt", "command.stderr.txt"))}
                receipt.update(after=after, cleanup_checks=checks, stopped_helper_ids=stopped)
                if not all(checks.values()):
                    failure = failure or "Cleanup/evidence check failed; inspect exact owners."
            except Exception as exc:
                failure = failure or "Cleanup failed: " + type(exc).__name__ + ": " + str(exc)
            receipt["verified"] = failure is None
            receipt["failure"] = failure
            save(directory / "receipt.json", receipt)
        print(json.dumps({"verified": receipt["verified"], "receipt": str(directory / "receipt.json"),
                          "failure": failure}, indent=2))
        return 0 if receipt["verified"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("doctor", "status", "smoke"))
    parser.add_argument("--environment", type=Path, help="Prepared worker environment.")
    parser.add_argument("--url", default="https://example.com")
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        environment = ScoutEnvironment.resolve(args.environment)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.action == "doctor":
        print(json.dumps(doctor(environment), indent=2))
        return 0
    return prove(args, environment)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("Verification blocked: " + str(exc), file=sys.stderr)
        raise SystemExit(1) from None
