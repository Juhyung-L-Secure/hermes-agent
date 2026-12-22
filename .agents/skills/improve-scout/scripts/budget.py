"""Track the additional percentage points used in each selected subscription window."""

import re
from decimal import Decimal
from pathlib import Path
from time import time


def create(limits: list[str], reserves: list[str]) -> dict:
    state = {}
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


def _observe(rule: dict, sample: dict | None, now: float) -> str | None:
    if sample is None:
        return "usage unavailable"
    used, reset, minutes = sample["used"], sample["reset"], sample["minutes"]
    if reset <= now:
        return "usage expired"
    current = Decimal(str(used))
    if "reset" not in rule:
        rule["start"] = used
        spent = Decimal(0)
    else:
        if minutes != rule["minutes"]:
            return "duration changed"
        previous = rule["used"]
        if reset != rule["reset"]:
            if now < rule["reset"] or reset != rule["reset"] + minutes * 60:
                return "reset uncertain"
            previous = 0
        if used < previous:
            return "usage decreased"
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
    return None


def check(state: dict, environment: Path) -> str | None:
    if not state:
        return None
    import subscription

    samples = {}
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
        samples[account] = reading["windows"]

    now = time()
    for account, windows in samples.items():
        for window, rule in state[account]["windows"].items():
            if reason := _observe(rule, windows.get(window), now):
                reasons.append(f"{account}.{window} {reason}")
    return reasons[0] if reasons else None


def shared_account(state: dict) -> bool | None:
    codex = state.get("codex", {}).get("identity")
    scout = state.get("scout", {}).get("identity")
    return codex == scout if codex and scout else None


def summary(state: dict) -> dict:
    return {
        f"{account}.{window}": rule.copy()
        for account, tracker in state.items()
        for window, rule in tracker["windows"].items()
    }
