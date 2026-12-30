from collections.abc import Mapping
from copy import deepcopy
from enum import Enum
import hashlib
import re
from typing import NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from ..actions import ACTION_FIELDS, VISION_ACTIONS, VISION_REQUIREMENTS
from ..network.urls import validate_url
from ._errors import ActionRejected


class BrowserRequest(TypedDict):
    action: str
    args: dict[str, str]
    activity: NotRequired[str]


def validated_request_target(action: str, args: dict[str, str]) -> dict[str, str]:
    match action:
        case "navigate":
            url = args["url"]
            return {"requested_host": urlsplit(url).hostname or "",
                    "requested_fingerprint": hashlib.sha256(url.encode()).hexdigest()}
        case "click" | "type":
            return {"ref": args["ref"]}
        case "keypress":
            return {"key": args["key"]}
        case "switch_tab":
            return {"target_id": args["target_id"]}
        case "scroll":
            return {"direction": args["direction"]}
    return {}


class _FormatRule(Enum):
    REQUEST_OBJECT = ("request_object", "request", "Request must be an object.")
    REQUEST_FIELDS = ("request_fields", "request", "Request requires action and args; only optional activity is allowed.")
    ACTION_STRING = ("action_string", "action", "action must be a string.")
    ACTION_SUPPORTED = ("action_supported", "action", "action must name a supported browser_scout action.")
    ARGS_OBJECT = ("args_object", "args", "args must be an object.")
    ARGS_FIELDS = ("args_fields", "args", None)
    ARGS_STRINGS = ("args_strings", "args", "Every value in args must be a string.")
    ACTIVITY_STRING = ("activity_string", "activity", "activity must be a string when supplied.")
    REF_SYNTAX = ("ref_syntax", "args.ref", "args.ref must match @s followed by a positive integer, from a current snapshot.")
    URL_SYNTAX = ("url_syntax", "args.url", "args.url must be an absolute HTTP(S) URL without embedded credentials.")
    KEY_NONEMPTY = ("key_nonempty", "args.key", "args.key must be a nonempty key or chord string.")
    SCROLL_DIRECTION = ("scroll_direction", "args.direction", "args.direction must be up or down.")
    TARGET_ID_NONEMPTY = ("target_id_nonempty", "args.target_id", "args.target_id must be a nonempty ID from list_tabs.")
    VIEW_NONEMPTY = ("view_nonempty", "args.view", "args.view must be a nonempty ID from the current viewport PNG.")
    PIXEL = ("pixel_syntax", "args", "PNG coordinates must be nonnegative decimal integer strings in 0..2147483647.")
    DELTA = ("delta_syntax", "args", "Wheel deltas must be decimal integer strings in -2147483648..2147483647.")
    DRAG_DISTANCE = ("drag_distance", "args", "The drag must end at a different pixel.")
    WHEEL_DISTANCE = ("wheel_distance", "args", "At least one wheel delta must be nonzero.")

    def __init__(self, code: str, field: str, explanation: str | None) -> None:
        self.code, self.field, self.explanation = code, field, explanation


class _FormatRejected(ActionRejected):
    def __init__(self, rule: _FormatRule, *, action: str | None = None) -> None:
        self.rule = rule
        explanation = rule.explanation
        if rule is _FormatRule.ARGS_FIELDS:
            fields = sorted(ACTION_FIELDS[cast(str, action)])
            expected = "exactly: " + ", ".join(fields) if fields else "no fields"
            explanation = f"args for {action} must contain {expected}."
        super().__init__(explanation)


def _validate_vision_args(args: dict[str, str]) -> None:
    if not args["view"]:
        raise _FormatRejected(_FormatRule.VIEW_NONEMPTY)
    for key in ("x", "y", "to_x", "to_y"):
        if key in args and (not re.fullmatch(r"[0-9]{1,10}", args[key]) or int(args[key]) >= 2**31):
            raise _FormatRejected(_FormatRule.PIXEL)
    if "to_x" in args and int(args["to_x"]) == int(args["x"]) and int(args["to_y"]) == int(args["y"]):
        raise _FormatRejected(_FormatRule.DRAG_DISTANCE)
    if "delta_x" in args:
        for key in ("delta_x", "delta_y"):
            if not re.fullmatch(r"[+-]?[0-9]{1,10}", args[key]) or not -(2**31) <= int(args[key]) < 2**31:
                raise _FormatRejected(_FormatRule.DELTA)
        if int(args["delta_x"]) == int(args["delta_y"]) == 0:
            raise _FormatRejected(_FormatRule.WHEEL_DISTANCE)


def copy_request(request: object, permissions: Mapping[str, str]) -> BrowserRequest:
    if type(request) is not dict:
        raise _FormatRejected(_FormatRule.REQUEST_OBJECT)
    raw = cast(Mapping[object, object], request)
    if not {"action", "args"} <= raw.keys() or raw.keys() - {"action", "args", "activity"}:
        raise _FormatRejected(_FormatRule.REQUEST_FIELDS)
    if not isinstance(raw["action"], str):
        raise _FormatRejected(_FormatRule.ACTION_STRING)
    if type(raw["args"]) is not dict:
        raise _FormatRejected(_FormatRule.ARGS_OBJECT)
    if "activity" in raw and not isinstance(raw["activity"], str):
        raise _FormatRejected(_FormatRule.ACTIVITY_STRING)
    action, args = raw["action"], raw["args"]
    if action not in ACTION_FIELDS:
        raise _FormatRejected(_FormatRule.ACTION_SUPPORTED)
    if any(permissions.get(name) != "allowed" for name in (action, *VISION_REQUIREMENTS.get(action, ()))):
        raise ActionRejected("Browser action is blocked.")
    if set(args) != ACTION_FIELDS[action]:
        raise _FormatRejected(_FormatRule.ARGS_FIELDS, action=action)
    if not all(isinstance(value, str) for value in args.values()):
        raise _FormatRejected(_FormatRule.ARGS_STRINGS)
    validated = cast(BrowserRequest, request)
    _validate_args(action, validated["args"])
    return deepcopy(validated)


def _validate_args(action: str, args: dict[str, str]) -> None:
    if action in VISION_ACTIONS:
        _validate_vision_args(args)
    if action in {"click", "type"} and not re.fullmatch(r"@s[1-9][0-9]*", args["ref"]):
        raise _FormatRejected(_FormatRule.REF_SYNTAX)
    if action == "keypress" and not args["key"]:
        raise _FormatRejected(_FormatRule.KEY_NONEMPTY)
    if action == "scroll" and args["direction"] not in {"up", "down"}:
        raise _FormatRejected(_FormatRule.SCROLL_DIRECTION)
    if action == "switch_tab" and not args["target_id"]:
        raise _FormatRejected(_FormatRule.TARGET_ID_NONEMPTY)
    if action == "navigate":
        try:
            validate_url(args["url"])
        except ValueError:
            raise _FormatRejected(_FormatRule.URL_SYNTAX) from None
