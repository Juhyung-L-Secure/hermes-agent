import hashlib
import json
import signal
from typing import NoReturn, TypedDict


class ProbeResult(TypedDict):
    identity: str
    windows: list[list[float]]


def _read() -> ProbeResult:
    from agent.codex_headers import codex_cloudflare_headers
    from hermes_cli.auth import read_credential_pool
    import httpx

    credential, = read_credential_pool("openai-codex")
    token = credential["access_token"]
    headers = codex_cloudflare_headers(token)
    account = headers["ChatGPT-Account-ID"]
    if not account.strip():
        raise ValueError
    headers["Authorization"] = "Bearer " + token
    response = httpx.get("https://chatgpt.com/backend-api/wham/usage", headers=headers,
                         timeout=10, follow_redirects=False, trust_env=False)
    response.raise_for_status()
    limits = response.json()["rate_limit"]
    if limits["allowed"] is not True or limits["limit_reached"] is not False:
        raise ValueError
    windows = []
    for window in (limits.get("primary_window"), limits.get("secondary_window")):
        if window is None:
            continue
        seconds, used, reset = window["limit_window_seconds"], window["used_percent"], window["reset_at"]
        if (type(seconds) is not int or seconds % 60 or type(used) not in (int, float)
                or type(reset) is not int):
            raise ValueError
        windows.append([seconds // 60, used, reset])
    return {"identity": hashlib.sha256(account.encode()).hexdigest(), "windows": windows}


def probe() -> None:
    def expire(*_: object) -> NoReturn:
        raise SystemExit(1)

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(13)
    try:
        print(json.dumps(_read(), allow_nan=False))
    except Exception:
        raise SystemExit(1) from None
