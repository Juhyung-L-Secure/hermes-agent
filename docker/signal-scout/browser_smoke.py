import argparse
from collections.abc import Sequence
import importlib
import json
from pathlib import Path
import signal
import sys
from typing import Literal, Never, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_run import BrowserRun, checked
from environment import ScoutEnvironment


class SmokeResult(TypedDict):
    success: Literal[True]
    sandbox: Literal["verified"]
    observation: Literal["completed"]


def smoke(run: BrowserRun, url: str) -> SmokeResult:
    importlib.import_module("scout_runtime.network.urls").validate_url(url)
    options = [value for key, setting in run.scout_environment().items() for value in ("-e", key + "=" + setting)]
    result = checked(run.compose + ["run", "--rm", "--no-deps", "-T", *options, "scout", "browser-smoke", url],
                     timeout=run.config["scout_lifecycle"]["smoke_timeout"])
    metadata = json.loads(result)
    if metadata != {"success": True, "sandbox": "verified", "observation": "completed"}:
        raise RuntimeError("Unexpected Scout smoke result.")
    return metadata


def main(argv: Sequence[str] | None = None) -> None:
    class Parser(argparse.ArgumentParser):
        def error(self, message: str) -> Never:
            self.exit(2, "Invalid Scout smoke command.\n")
    parser = Parser()
    parser.add_argument("url")
    parser.add_argument("--environment", type=Path, help="Prepared Scout environment file.")
    parser.add_argument("--restore-helpers", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        environment = ScoutEnvironment.resolve(args.environment)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    with BrowserRun(environment=environment, restore_helpers=args.restore_helpers) as run:
        result = smoke(run, args.url)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt):
        print("Scout browser run failed; inspect owned container if cleanup could not finish.", file=sys.stderr)
        raise SystemExit(1) from None
