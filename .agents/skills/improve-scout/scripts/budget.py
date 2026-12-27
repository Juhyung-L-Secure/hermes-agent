import re
from decimal import Decimal
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from subscription import UsageReading, UsageWindow


class _Rule(TypedDict, total=False):
    limit: float
    reserve: float
    minutes: int
    reset: int
    start: float
    used: float
    spent: float
    remaining: float
    allowance: float


class _Tracker(TypedDict):
    windows: dict[str, _Rule]
    identity: NotRequired[str]


Budget = dict[str, _Tracker]


def create(limits: list[str], reserves: list[str]) -> Budget:
    state: Budget = {}
    for kind, entries in (("limit", limits), ("reserve", reserves)):
        for entry in entries:
            match = re.fullmatch(r"(codex|scout)\.(session|weekly)=((?:[0-9]*\.)?[0-9]+)", entry)
            if not match or Decimal(match[3]) > 100:
                raise ValueError(f"Expected {kind} as account.window=percent between 0 and 100.")
            account, window, percent = match.groups()
            windows = state.setdefault(account, {"windows": {}})["windows"]
            rule = windows.setdefault(window, {})
            if kind in rule:
                raise ValueError(f"Duplicate {kind} for {account}.{window}.")
            rule[kind] = float(percent)
    return state


def _observe(rule: _Rule, samples: list["UsageWindow"], now: float) -> str | None:
    reset = samples[0]["reset"]
    minutes = rule.get("minutes", samples[0]["minutes"])
    usage = []
    for sample in samples:
        if sample["reset"] <= now:
            return "usage expired"
        if sample["minutes"] != minutes:
            return "duration changed"
        if sample["reset"] != reset:
            return "reset uncertain"
        usage.append(sample["used"])

    if "reset" not in rule:
        previous = usage[0]
        rule.update(start=previous, spent=0)
    else:
        previous = rule["used"]
        if reset != rule["reset"]:
            if now < rule["reset"] or reset != rule["reset"] + minutes * 60:
                return "reset uncertain"
            previous = 0
        if min(usage) < previous:
            return "usage decreased"

    used = max(usage)
    current = Decimal(str(used))
    spent = Decimal(str(rule["spent"])) + current - Decimal(str(previous))
    remaining = float(100 - current)
    rule.update(used=used, spent=float(spent), remaining=remaining, reset=reset, minutes=minutes)
    if "limit" in rule:
        rule["allowance"] = max(0, float(Decimal(str(rule["limit"])) - spent))
        if rule["allowance"] == 0:
            return "limit reached"
    if "reserve" in rule and remaining <= rule["reserve"]:
        return "reserve reached"
    if remaining == 0:
        return "quota exhausted"
    if usage[-1] < used:
        return "usage decreased"
    return None


def check(state: Budget, environment: Path) -> str | None:
    if not state:
        return None
    import subscription

    readings: dict[str, UsageReading] = {}
    reasons = []
    for account, tracker in state.items():
        try:
            reading = subscription.sample(account, environment)
        except subscription.UsageUnavailable:
            reasons.append(f"{account} usage unavailable")
            continue
        if tracker.setdefault("identity", reading["identity"]) != reading["identity"]:
            reasons.append(f"{account} account changed")
            continue
        readings[account] = reading

    now = time()
    for account, reading in readings.items():
        for window, rule in state[account]["windows"].items():
            if window not in reading["windows"]:
                reasons.append(f"{account}.{window} usage unavailable")
                continue
            samples = [
                report["windows"][window] for report in readings.values()
                if report["identity"] == reading["identity"] and window in report["windows"]
            ]
            if reason := _observe(rule, samples, now):
                reasons.append(f"{account}.{window} {reason}")
    return reasons[0] if reasons else None


def shared_account(state: Budget) -> bool | None:
    codex = state.get("codex", {}).get("identity")
    scout = state.get("scout", {}).get("identity")
    return codex == scout if codex and scout else None


def summary(state: Budget) -> dict[str, _Rule]:
    return {
        f"{account}.{window}": rule.copy()
        for account, tracker in state.items()
        for window, rule in tracker["windows"].items()
    }
