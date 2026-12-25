"""Expose bootstrap status and separately selected run-owned browser routing."""

import json
from pathlib import Path

from . import browser_tools, reporting
from .scout_runtime import model_requests, research_context


def register(ctx):
    """Register independent toolsets; take version from the discovered manifest."""
    def status(args, **_context):
        if args != {"action": "status"}:
            return json.dumps({"error": "Expected exactly {\"action\": \"status\"}."})
        return json.dumps({
            "plugin": ctx.manifest.name,
            "version": ctx.manifest.version,
            "readiness": {
                "status": "ready",
                "research": "not_implemented",
                "research_security": "not_implemented",
            },
        })

    ctx.register_tool(
        name="signal_scout",
        toolset="signal_scout",
        schema={
            "name": "signal_scout",
            "description": "Read Signal Scout plugin version and bootstrap readiness. Research missions and their security controls are not implemented.",
            "parameters": {
                "type": "object",
                "properties": {"action": {"type": "string", "enum": ["status"]}},
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        handler=status,
    )
    browser_tools.register(ctx)
    model_requests.register(ctx)
    reporting.register(ctx)
    for path in sorted(Path(__file__).parent.glob("skills/*/SKILL.md")):
        ctx.register_skill(path.parent.name, path)
