#!/usr/bin/env python3
"""Read Codex and Scout subscription windows without making model requests."""

import argparse
from collections.abc import Iterator, Sequence
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, NotRequired, TypedDict
import uuid

import trial

if TYPE_CHECKING:
    from scout_usage import ProbeResult


TIMEOUT = 15
WINDOWS = {300: "session", 10080: "weekly"}


class UsageUnavailable(Exception):
    pass


class UsageWindow(TypedDict):
    minutes: int
    used: float
    reset: int


class UsageReading(TypedDict):
    identity: str
    windows: dict[str, UsageWindow]


class _CodexWindow(TypedDict):
    windowDurationMins: int
    usedPercent: float
    resetsAt: int


class _CodexLimits(TypedDict):
    limitId: str
    rateLimitReachedType: NotRequired[str | None]
    spendControlReached: NotRequired[bool]
    primary: NotRequired[_CodexWindow | None]
    secondary: NotRequired[_CodexWindow | None]


class _CodexReply(TypedDict, total=False):
    accountId: str
    ordinaryUsageAllowed: bool
    rateLimits: _CodexLimits
    rateLimitsByLimitId: dict[str, _CodexLimits] | None


def _replies(stream: IO[bytes], deadline: float) -> Iterator[tuple[int, _CodexReply]]:
    buffer = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([stream], [], [], remaining)[0]:
            break
        chunk = os.read(stream.fileno(), 65536)
        if not chunk or len(buffer) > 1024 * 1024:
            break
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            message = json.loads(line)
            if "id" in message and "method" not in message:
                if "error" in message:
                    raise ValueError
                yield message["id"], message["result"]
    raise TimeoutError


def _codex() -> _CodexReply:
    with subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://"], start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        try:
            replies = _replies(child.stdout, time.monotonic() + TIMEOUT)
            child.stdin.write(b'{"id":1,"method":"initialize","params":'
                              b'{"clientInfo":{"name":"scout_budget_probe","version":"0.1"}}}\n')
            if next(replies)[0] != 1:
                raise ValueError
            child.stdin.write(b'{"method":"initialized"}\n{"id":2,"method":"account/rateLimits/read"}\n')
            identifier, result = next(replies)
            if identifier != 2:
                raise ValueError
            return result
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)


def _codex_bucket(limits: _CodexLimits) -> tuple[_CodexWindow | None, _CodexWindow | None]:
    if (limits.get("limitId") != "codex" or limits.get("rateLimitReachedType")
            or limits.get("spendControlReached")):
        raise ValueError
    return limits.get("primary"), limits.get("secondary")


def _codex_windows() -> tuple[str, list[tuple[int, float, int]]]:
    result = _codex()
    account = result["accountId"]
    if not isinstance(account, str) or not account.strip() or result["ordinaryUsageAllowed"] is not True:
        raise ValueError
    reported = _codex_bucket(result["rateLimits"])
    buckets = result.get("rateLimitsByLimitId")
    if buckets is not None and _codex_bucket(buckets["codex"]) != reported:
        raise ValueError
    windows = [(w["windowDurationMins"], w["usedPercent"], w["resetsAt"])
               for w in reported if w is not None]
    return hashlib.sha256(account.encode()).hexdigest(), windows


def _scout_windows(environment: Path) -> tuple[str, list[list[float]]]:
    verify, env, _ = trial.load_runtime(environment)
    from environment import ENGINE_LABEL, LABEL

    env.verify_engine()
    owner = {LABEL: env.worker_id, ENGINE_LABEL: env.engine_id}
    network = env.project + "_outbound"
    volume = env.volume("scout-auth")
    for kind, name in (("network", network), ("volume", volume)):
        item, = json.loads(verify.command(["docker", kind, "inspect", name], timeout=3))
        if item["Name"] != name or not owner.items() <= item["Labels"].items():
            raise ValueError

    probe = uuid.uuid4().hex
    name = f"{env.project}-usage-{probe}"
    labels = {**owner, "io.signal-scout.usage": probe}
    script = Path(__file__).with_name("scout_usage.py").read_text(encoding="utf-8")
    command = [
        "docker", "run", "--name", name,
        *[part for k, v in labels.items() for part in ("--label", f"{k}={v}")],
        "--pull", "never", "--rm", "--read-only", "--network", network,
        "--user", "10000:10000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--log-driver", "none", "--mount",
        f"type=volume,source={volume},target=/var/lib/scout,readonly,volume-nocopy",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
        "--entrypoint", "python", env.project + "-runtime:local", "-c", script + "\nprobe()",
    ]
    try:
        output = verify.command(command, timeout=TIMEOUT)
    except BaseException:
        with suppress(Exception):
            container, = json.loads(verify.command(["docker", "container", "inspect", name], timeout=3))
            if (container["Name"] == "/" + name and labels.items() <= container["Config"]["Labels"].items()
                    and re.fullmatch("[0-9a-f]{64}", container["Id"])):
                verify.command(["docker", "rm", "--force", container["Id"]], timeout=3)
        raise
    record: ProbeResult = json.loads(output)
    return record["identity"], record["windows"]


def sample(account: str, environment: Path | None) -> UsageReading:
    try:
        if account == "codex":
            identity, windows = _codex_windows()
        elif account == "scout" and environment is not None:
            identity, windows = _scout_windows(environment)
        else:
            raise ValueError
        if not re.fullmatch("[0-9a-f]{64}", identity) or not windows:
            raise ValueError
        now = time.time()
        readings: dict[str, UsageWindow] = {}
        for minutes, used, reset in windows:
            if (type(minutes) is not int or minutes not in WINDOWS or WINDOWS[minutes] in readings
                    or type(used) not in (int, float) or not 0 <= used <= 100
                    or type(reset) is not int or not now < reset <= now + minutes * 60):
                raise ValueError
            readings[WINDOWS[minutes]] = {"minutes": minutes, "used": float(used), "reset": reset}
        return {"identity": identity, "windows": readings}
    except Exception:
        raise UsageUnavailable("Subscription reading unavailable.") from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", choices=("codex", "scout", "both"), required=True)
    parser.add_argument("--environment", type=Path, help="Prepared Scout worker environment.")
    args = parser.parse_args(argv)
    if args.account != "codex" and not args.environment:
        parser.error("--environment is required for Scout.")
    results: dict[str, dict[str, UsageWindow] | None] = {}
    accounts = ("codex", "scout") if args.account == "both" else (args.account,)
    identities = set()
    for account in accounts:
        try:
            reading = sample(account, args.environment)
            results[account] = reading["windows"]
            if reading["identity"] in identities:
                print("Codex and Scout share one subscription. Both limits track the same usage.", file=sys.stderr)
            identities.add(reading["identity"])
        except UsageUnavailable:
            print(f"{account} subscription reading unavailable.", file=sys.stderr)
            results[account] = None
    print(json.dumps(results))
    return int(None in results.values())


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
