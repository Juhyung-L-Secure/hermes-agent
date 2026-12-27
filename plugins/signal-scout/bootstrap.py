"""Run the fixed Docker bootstrap using native Hermes auth and agent APIs."""

import argparse
import json
import os
import signal
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Never, TypedDict, cast

if TYPE_CHECKING:
    from .scout_runtime.hermes import AgentFactory

MODEL = "gpt-5.6-luna"
PROVIDER = "openai-codex"
TOOLSETS = ["signal_scout"]


class PluginStatus(TypedDict):
    plugin: str
    version: str
    readiness: dict[str, str]


class ChatSummary(TypedDict):
    provider: str
    model: str
    reasoning_effort: str
    api_calls: int
    tool: str
    result: PluginStatus
    explanation: str


class SafeArgumentParser(argparse.ArgumentParser):
    """Reject invalid operator arguments without echoing potential secrets."""

    def error(self, message: str) -> Never:
        self.exit(2, "Invalid Scout command.\n")


def status() -> PluginStatus:
    """Discover the installed plugin and dispatch status through Hermes."""
    from hermes_cli.plugins import discover_plugins
    from tools.calls import handle_function_call

    discover_plugins()
    result = json.loads(handle_function_call(
        "signal_scout", {"action": "status"},
        enabled_tools=["signal_scout"], enabled_toolsets=TOOLSETS,
    ))
    if "error" in result:
        raise RuntimeError("Signal Scout status dispatch failed.")
    return result


def chat() -> ChatSummary:
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from run_agent import AIAgent

    expected = status()
    runtime = resolve_runtime_provider(requested=PROVIDER, target_model=MODEL)
    agent = cast("AgentFactory", AIAgent)(
        model=MODEL, provider=PROVIDER, requested_provider=PROVIDER,
        api_mode=runtime["api_mode"], base_url=runtime["base_url"],
        api_key=runtime["api_key"], credential_pool=runtime.get("credential_pool"),
        enabled_toolsets=TOOLSETS, reasoning_config={"effort": "low"},
        max_iterations=3, run_budget_seconds=90, max_tokens=2048,
        fallback_model=[], quiet_mode=True, save_trajectories=False,
        skip_context_files=True, skip_memory=True, skip_background_review=True,
    )
    result = agent.run_conversation(
        "Call signal_scout with action status exactly once. Then briefly explain "
        "the returned plugin version and readiness, including whether research "
        "and research security are implemented. Stop after that explanation."
    )
    calls = [
        call for message in result["messages"]
        for call in message.get("tool_calls", [])
    ]
    if len(calls) != 1 or calls[0]["function"]["name"] != "signal_scout":
        raise RuntimeError("Live conversation did not call status exactly once.")
    if json.loads(calls[0]["function"]["arguments"]) != {"action": "status"}:
        raise RuntimeError("Live conversation called status with invalid input.")
    replies = [
        message for message in result["messages"]
        if message.get("role") == "tool" and message.get("tool_call_id") == calls[0]["id"]
    ]
    if len(replies) != 1 or json.loads(cast(str, replies[0]["content"])) != expected:
        raise RuntimeError("Live conversation did not receive the dispatched status result.")
    if not result.get("completed") or result.get("failed") or result.get("interrupted"):
        raise RuntimeError("Live conversation did not complete normally.")
    explanation = result.get("final_response")
    if not explanation:
        raise RuntimeError("Live conversation did not complete its explanation.")
    return {
        "provider": PROVIDER, "model": agent.model, "reasoning_effort": "low",
        "api_calls": result["api_calls"],
        "tool": "signal_scout", "result": expected,
        "explanation": explanation,
    }


def main() -> None:
    """Select status, fresh subscription login, or one live smoke conversation."""
    parser = SafeArgumentParser(prog="signal-scout", description=__doc__)
    parser.add_argument("command", choices=["status", "login", "chat", "browser-smoke"])
    parser.add_argument("url", nargs="?")
    args = parser.parse_args()
    if (args.command == "browser-smoke") != (args.url is not None):
        parser.error("Invalid command arguments")
    os.umask(0o077)
    from scout_runtime.settings import load_settings
    from scout_runtime.runtime_logging import configure_logging, event

    config = load_settings()
    configure_logging("scout", config)
    event("scout", "started")
    # SIGALRM's default action terminates even a stalled provider/network call.
    signal.alarm(960 if args.command == "login" else config["scout_lifecycle"]["smoke_timeout"] if args.command == "browser-smoke" else 120)
    if args.command == "browser-smoke":
        from scout_runtime.browser.owner import Browser

        with Browser(config) as browser:
            browser.navigate(args.url)
            browser.command("snapshot")
        print(json.dumps({"success": True, "sandbox": "verified", "observation": "completed"}))
        return
    if args.command == "login":
        from hermes_cli.auth_commands import auth_add_command

        auth_add_command(SimpleNamespace(
            provider=PROVIDER, auth_type="oauth", label="Signal Scout",
        ))
    else:
        print(json.dumps(chat() if args.command == "chat" else status(), indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("scout startup or command failed", file=sys.stderr)
        raise SystemExit(1) from None
