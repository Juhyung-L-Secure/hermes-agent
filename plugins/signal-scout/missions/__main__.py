"""Installed, immutable-config entry point for one foreground research mission."""

import argparse
from contextlib import redirect_stdout
from functools import partial
import json
import os
import re
import signal
import sys

from ..reporting.discord import Delivery, Destination
from ..scout_runtime.mission import MissionControl, MissionOutcome, MissionRequest
from .console import MissionConsole
from .control import control_stream
from ..scout_runtime.settings import load_settings
from ..scout_runtime.runtime_logging import configure_logging


def research_agent(**kwargs):
    from run_agent import AIAgent

    allowed = frozenset({"browser_scout", "scout_report_blocker", "todo_list", "skills_list", "skill_view"})

    class ResearchAgent(AIAgent):
        """Hermes republishes both fields on compaction and snapshots them in vars(agent) for rollback."""

        def __setattr__(self, name, value):
            if name == "tools":
                value = [tool for tool in value if tool["function"]["name"] in allowed]
            elif name == "valid_tool_names":
                # Hermes also reports newly available tools from this same set.
                value.intersection_update(allowed)
            super().__setattr__(name, value)

    return ResearchAgent(
        enabled_toolsets=["signal_scout_browser", "signal_scout_reporting", "todo", "skills"], **kwargs)


def research(request, config, console, *, delivery=None):
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from ..scout_runtime.browser.owner import Browser

    discover_plugins()
    plugin = get_plugin_manager()._plugins["signal-scout"].module
    adapter = plugin.browser_tools
    research = plugin.research_context.ResearchContext()
    provider, model = config["model"]["provider"], config["model"]["default"]
    control = MissionControl(config["scout_mission"])
    with control_stream(request.control) as stream, plugin.reporting.MissionReports(
            request.text, config['scout_reporting'], console, delivery=delivery, stream=stream) as reports:
        agent = None
        result = None
        failure_reason = None
        cancelled = False
        try:
            runtime = resolve_runtime_provider(requested=provider, target_model=model)
            agent = research_agent(model=model, provider=provider, requested_provider=provider,
                api_mode=runtime["api_mode"], base_url=runtime["base_url"], api_key=runtime["api_key"],
                credential_pool=runtime.get("credential_pool"),
                reasoning_config={"effort": config["agent"]["reasoning_effort"]},
                max_iterations=config["scout_mission"]["research_model_requests"] + config["scout_mission"]["finalization_model_requests"],
                run_budget_seconds=0, fallback_model=[], quiet_mode=True, save_trajectories=False,
                skip_context_files=True, skip_memory=True, skip_background_review=True,
                step_callback=console.step, status_callback=console.status,
                tool_start_callback=reports.callback('tool_start'), tool_complete_callback=reports.callback('tool_complete'))
            agent.suppress_status_output = True
            console.progress("Scout mission started. Model %s. Research skill loaded.", model)
            with reports.bind(agent), Browser(config) as browser:
                session = browser.session()
                reports.watch_page(browser.observe_selected_page)
                with research.bind(agent, max_attempts=config["agent"]["api_max_retries"], control=control, reports=reports,
                                   observe_page=session.take_page_observation), \
                     adapter.bind_browser(session, on_fatal=partial(agent.interrupt, hard_cancel=True),
                                          action_reference=lambda: research.action_reference, control=control):
                    result = research.resolve(request.text, stream=stream)
        except KeyboardInterrupt:
            if agent is not None:
                agent.interrupt(hard_cancel=True)
            cancelled = True
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Scout native research failed")
            failure_reason = 'Native research failed.'
            control.require_report(failure_reason)
            result = control.finish(result)
        finally:
            if agent is not None:
                try:
                    agent.close()
                except KeyboardInterrupt:
                    agent.interrupt(hard_cancel=True)
                    cancelled = True
                except Exception:
                    import logging

                    logging.getLogger(__name__).exception('Scout agent cleanup failed')
                    failure_reason = 'Native agent cleanup failed.'
                    control.require_report(failure_reason)
                    result = control.finish(result)
        if cancelled:
            reports.finish('cancelled', 'Operator cancellation.', (result or {}).get('final_response'))
            raise KeyboardInterrupt
        outcome = 'completed' if MissionOutcome.from_native(result) == MissionOutcome.SUCCESS else 'incomplete'
        reports.finish('failed' if failure_reason else outcome, failure_reason or control.reason or '', result.get('final_response'))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    data = json.load(sys.stdin)
    if not isinstance(data, dict) or "text" not in data or data.keys() - {"text", "discord", "control"}:
        raise ValueError("Invalid Scout research request.")
    if "control" in data and (not isinstance(data["control"], str) or not re.fullmatch("[0-9a-f]{32}", data["control"])):
        raise ValueError("Invalid Scout control request.")
    request = MissionRequest(data["text"], data.get("control"))
    config = load_settings()
    configure_logging("scout", config)
    delivery = None
    if "discord" in data:
        try:
            delivery = Delivery(Destination(**data.pop("discord")), verbose=args.verbose)
        except (ValueError, TypeError, OverflowError):
            import logging

            logging.getLogger(__name__).warning("Scout Discord settings invalid. Reports will stay local.")

    def cancel(*_):
        if delivery is not None:
            delivery.stop_after(config["scout_lifecycle"]["shutdown_timeout"])
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, cancel)
    with MissionConsole(config, verbose=args.verbose) as console, redirect_stdout(sys.stderr):
        try:
            result = research(request, config, console, delivery=delivery)
            outcome = MissionOutcome.from_native(result)
            answer = result.get("final_response")
            console.progress("Scout native conversation %s.", "completed" if outcome == MissionOutcome.SUCCESS else "failed")
        except KeyboardInterrupt:
            console.progress("Scout native conversation cancelled.")
            return MissionOutcome.CANCELLED
        except Exception as error:
            import logging

            console.progress("Scout mission failed. %s", str(error))
            logging.getLogger(__name__).exception("Scout mission failed")
            return MissionOutcome.FAILURE
        finally:
            import hermes_logging

            hermes_logging.drain_log_queue(timeout=1)
    if isinstance(answer, str) and answer.strip():
        print(answer, flush=True)
    return outcome


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("Scout mission startup failed.", file=sys.stderr)
        raise SystemExit(1) from None
