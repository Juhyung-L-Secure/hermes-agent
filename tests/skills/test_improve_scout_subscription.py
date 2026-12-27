from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from tests.signal_scout.support.model import JsonObject


ROOT = Path(__file__).resolve().parents[2]
RESET = int(time.time()) + 3600
WEEK = {"usedPercent": 45, "windowDurationMins": 10080, "resetsAt": RESET}
PRIVATE = "unpublished-identifier"


@pytest.fixture
def subscription(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.syspath_prepend(str(ROOT / "docker/signal-scout"))
    monkeypatch.syspath_prepend(str(ROOT / ".agents/skills/improve-scout/scripts"))
    import subscription

    return subscription


def codex_reply(**overrides: object) -> JsonObject:
    bucket = {"limitId": "codex", "primary": WEEK, "secondary": None}
    return {"accountId": PRIVATE, "ordinaryUsageAllowed": True,
            "rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}, **overrides}


def app_server(tmp_path: Path, response: JsonObject) -> None:
    program = tmp_path / "codex"
    program.write_text(f"""#!{sys.executable}
import json, os, signal, sys
assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
init = json.loads(input())
assert init["method"] == "initialize" and init["params"]["clientInfo"]["name"]
print(json.dumps({{"id": init["id"], "result": {{}}}}), flush=True)
assert json.loads(input())["method"] == "initialized"
request = json.loads(input())
assert request["method"] == "account/rateLimits/read"
print({PRIVATE!r}, file=sys.stderr)
print(json.dumps({{"method": "notice", "params": {PRIVATE!r}}}))
with open({str(tmp_path / "pid")!r}, "w") as pid:
    pid.write(str(os.getpid()))
if not {response!r}:
    print("{{", end="", flush=True)
    signal.pause()
print(json.dumps({{"id": request["id"], **{response!r}}}), flush=True)
sys.stdin.read()
""")
    program.chmod(0o700)


@pytest.fixture
def worker(subscription: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    from environment import ENGINE_LABEL, LABEL

    owner = {LABEL: "worker", ENGINE_LABEL: "engine"}
    env = SimpleNamespace(worker_id="worker", engine_id="engine", project="mine",
                          verify_engine=lambda: None, volume=lambda name: "mine_" + name)
    fake = SimpleNamespace(
        owner=owner, containers=[], removed=[], pool=[{"access_token": PRIVATE}],
        limits={
            "allowed": True, "limit_reached": False,
            "primary_window": {"used_percent": 12.5, "limit_window_seconds": 18000, "reset_at": RESET},
            "secondary_window": {"used_percent": 34, "limit_window_seconds": 604800, "reset_at": RESET},
        },
        failure=None, foreign=False,
    )

    def command(argv: list[str], timeout: float) -> str:
        assert argv[0] == "docker" and timeout > 0
        if argv[1] in ("network", "volume"):
            name = {"network": "mine_outbound", "volume": "mine_scout-auth"}[argv[1]]
            assert argv[2:] == ["inspect", name]
            return json.dumps([{"Name": name, "Labels": fake.owner}])
        if argv[1] == "run":
            fake.containers.append(argv)
            labels = dict(argv[i + 1].split("=", 1) for i, option in enumerate(argv) if option == "--label")
            fake.container = {"Id": "a" * 64, "Name": "/" + argv[argv.index("--name") + 1],
                              "Config": {"Labels": {} if fake.foreign else labels}}
            if fake.failure is not None:
                raise fake.failure
            provider = f"""
import sys, types
def pool(name):
    assert name == "openai-codex"
    return {fake.pool!r}
def get(url, **options):
    assert url == "https://chatgpt.com/backend-api/wham/usage"
    assert options["follow_redirects"] is False and options["timeout"] > 0
    assert options["headers"]["Authorization"] == "Bearer {PRIVATE}"
    assert options["headers"]["ChatGPT-Account-ID"] == "scout-{PRIVATE}"
    return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {{"rate_limit": {fake.limits!r}}})
sys.modules["hermes_cli.auth"] = types.SimpleNamespace(read_credential_pool=pool)
sys.modules["agent.codex_headers"] = types.SimpleNamespace(codex_cloudflare_headers=lambda key: {{"ChatGPT-Account-ID": "scout-" + key}})
sys.modules["httpx"] = types.SimpleNamespace(get=get)
"""
            result = subprocess.run([sys.executable, "-I", "-S", "-c", provider + argv[-1]],
                                    capture_output=True, text=True, timeout=timeout, check=True)
            assert PRIVATE not in result.stdout + result.stderr
            return result.stdout
        if argv[1:3] == ["container", "inspect"]:
            assert argv[3] == fake.container["Name"].lstrip("/")
            if isinstance(fake.failure, KeyboardInterrupt):
                raise RuntimeError("Container already gone")
            return json.dumps([fake.container])
        if argv[1] == "rm":
            fake.removed.append(argv[-1])
            return argv[-1]
        pytest.fail(f"Unexpected command {argv[:3]}")

    def load(path: Path) -> tuple[SimpleNamespace, SimpleNamespace, None]:
        assert path == tmp_path
        return SimpleNamespace(command=command), env, None

    monkeypatch.setattr(subscription.trial, "load_runtime", load)
    return fake


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("shared", [True, False])
def test_IM_001_cli_reads_separate_subscriptions(
    subscription: ModuleType, worker: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    shared: bool,
) -> None:
    account = "scout-" + PRIVATE if shared else PRIVATE
    reply = codex_reply(accountId=account)
    reply["rateLimitsByLimitId"]["codex"] = {**reply["rateLimits"], "spendControlReached": False}
    app_server(tmp_path, {"result": reply})
    assert subscription.main(["--account", "both", "--environment", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert err == ("Codex and Scout share one subscription. Both limits track the same usage.\n" if shared else "")
    assert json.loads(out) == {
        "codex": {"weekly": {"minutes": 10080, "used": 45, "reset": RESET}},
        "scout": {"session": {"minutes": 300, "used": 12.5, "reset": RESET},
                  "weekly": {"minutes": 10080, "used": 34, "reset": RESET}},
    }
    (argv,) = worker.containers
    for option, value in [("--network", "mine_outbound"), ("--pull", "never"),
                          ("--log-driver", "none"), ("--cap-drop", "ALL"),
                          ("--user", "10000:10000"), ("--security-opt", "no-new-privileges")]:
        assert argv[argv.index(option) + 1] == value
    assert "--read-only" in argv and "--rm" in argv and argv.count("--mount") == 1
    assert argv[argv.index("--mount") + 1] == (
        "type=volume,source=mine_scout-auth,target=/var/lib/scout,readonly,volume-nocopy")
    assert argv[-5:-1] == ["--entrypoint", "python", "mine-runtime:local", "-c"]


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("conflict", [
    {"spendControlReached": True}, {"rateLimitReachedType": "usageLimit"}, {"limitId": "other"},
])
def test_IM_001_cli_rejects_conflicting_codex_bucket(
    subscription: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    conflict: dict[str, bool] | dict[str, str],
) -> None:
    reply = codex_reply()
    reply["rateLimitsByLimitId"]["codex"] = {**reply["rateLimits"], **conflict}
    app_server(tmp_path, {"result": reply})
    assert subscription.main(["--account", "codex"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {"codex": None}
    assert err == "codex subscription reading unavailable.\n"


@pytest.mark.parametrize("changes", [
    {"accountId": ""}, {"ordinaryUsageAllowed": False},
    {"rateLimits": {"limitId": "codex", "primary": WEEK, "secondary": WEEK}, "rateLimitsByLimitId": None},
    {"rateLimits": {"limitId": "codex", "primary": WEEK, "spendControlReached": True}},
    {"rateLimitsByLimitId": {"other": {"primary": WEEK}}},
    {"rateLimitsByLimitId": {"codex": {"limitId": "codex", "primary": {**WEEK, "usedPercent": 20}}}},
])
def test_IM_001_ambiguous_or_denied_accounts_stop(
    subscription: ModuleType, monkeypatch: pytest.MonkeyPatch, changes: JsonObject
) -> None:
    monkeypatch.setattr(subscription, "_codex", lambda: codex_reply(**changes))
    with pytest.raises(subscription.UsageUnavailable) as error:
        subscription.sample("codex", None)
    assert PRIVATE not in str(error.value)


@pytest.mark.parametrize("invalid", [
    {"usedPercent": True}, {"usedPercent": 100.1}, {"usedPercent": float("nan")},
    {"windowDurationMins": 1440}, {"resetsAt": RESET - 3601}, {"resetsAt": RESET + 604800},
])
def test_IM_001_invalid_windows_do_not_estimate_from_tokens(
    subscription: ModuleType, monkeypatch: pytest.MonkeyPatch,
    invalid: dict[str, bool] | dict[str, float] | dict[str, int],
) -> None:
    bucket = {"limitId": "codex", "primary": {**WEEK, **invalid}, "tokens": 1000}
    reply = codex_reply(rateLimits=bucket, rateLimitsByLimitId={"codex": bucket})
    monkeypatch.setattr(subscription, "_codex", lambda: reply)
    with pytest.raises(subscription.UsageUnavailable):
        subscription.sample("codex", None)


@pytest.mark.platforms("linux")
def test_IM_001_rpc_failure_or_partial_line_is_private_and_reaped(
    subscription: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(subscription, "TIMEOUT", 2)
    for response in ({"error": {"message": PRIVATE}}, {}):
        app_server(tmp_path, response)
        assert subscription.main(["--account", "codex"]) == 1
        out, err = capsys.readouterr()
        assert json.loads(out) == {"codex": None}
        assert "unavailable" in err and PRIVATE not in err
        with pytest.raises(ChildProcessError):
            os.waitpid(int((tmp_path / "pid").read_text()), os.WNOHANG)


def test_IM_001_scout_needs_owned_resources_and_one_authorized_account(
    subscription: ModuleType, worker: SimpleNamespace, tmp_path: Path
) -> None:
    worker.owner = {}
    with pytest.raises(subscription.UsageUnavailable):
        subscription.sample("scout", tmp_path)
    assert not worker.containers
    worker.owner = {"io.signal-scout.worker": "worker", "io.signal-scout.engine": "engine"}
    worker.pool *= 2
    with pytest.raises(subscription.UsageUnavailable):
        subscription.sample("scout", tmp_path)
    worker.pool.pop()
    worker.limits["limit_reached"] = True
    with pytest.raises(subscription.UsageUnavailable):
        subscription.sample("scout", tmp_path)
    assert len(worker.containers) == 2


@pytest.mark.parametrize("foreign", [False, True])
def test_IM_001_scout_timeout_removes_only_the_current_probe(
    subscription: ModuleType, worker: SimpleNamespace, tmp_path: Path, foreign: bool
) -> None:
    worker.failure = subprocess.TimeoutExpired("docker", 15)
    worker.foreign = foreign
    with pytest.raises(subscription.UsageUnavailable):
        subscription.sample("scout", tmp_path)
    assert worker.removed == ([] if foreign else ["a" * 64])


def test_IM_001_scout_interrupt_survives_inspection_failure(
    subscription: ModuleType, worker: SimpleNamespace, tmp_path: Path
) -> None:
    worker.failure = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        subscription.sample("scout", tmp_path)
    assert not worker.removed


def test_IM_001_cli_retains_the_available_reading_when_one_provider_fails(
    subscription: ModuleType, worker: SimpleNamespace, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert subscription.main(["--account", "both", "--environment", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert err == "codex subscription reading unavailable.\n"
    readings = json.loads(out)
    assert readings["codex"] is None
    assert readings["scout"]["weekly"] == {"minutes": 10080, "used": 34, "reset": RESET}
