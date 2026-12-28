import ipaddress
import math
from pathlib import Path
import stat
import sys
from typing import Literal, NotRequired, TypedDict

import yaml

from .actions import ACTION_FIELDS, ACTION_MODES

CONFIG = Path("/opt/scout/config.yaml")


class ViewportSettings(TypedDict):
    width: int
    height: int
    device_scale_factor: float


class BrowserSettings(TypedDict):
    cloud_provider: Literal["local"]
    engine: Literal["chrome"]
    use_real_profile: Literal[False]
    auto_local_for_private_urls: Literal[False]
    mode: Literal["headless", "headed"]
    ad_blocking: bool
    command_timeout: int
    request_timeout: float
    capture_timeout: float
    observation_timeout: float
    interaction_observation_timeout: float
    page_update_timeout: float
    navigation_retries: int
    scroll_pixels: int
    viewport: ViewportSettings
    action_permissions: dict[str, str]


class RecoverySettings(TypedDict):
    strategy: Literal["reconnect", "restart", "reconnect_then_restart"]
    reconnect_attempts: int
    restart_attempts: int
    attempt_timeout: float
    max_replacements: int
    max_repair_seconds: float


class MissionSettings(TypedDict):
    max_review_rounds: int
    max_consecutive_failures: int
    research_model_requests: int
    research_seconds: float
    finalization_model_requests: int
    finalization_seconds: float


class ReviewSettings(TypedDict):
    max_observation_chars: int
    max_records: int
    max_evidence_chars: int


DEFAULT_REVIEW = ReviewSettings(max_observation_chars=65_536, max_records=256, max_evidence_chars=96_000)


class ReportingSettings(TypedDict):
    interval_seconds: float
    page_timeout_seconds: float
    shutdown_timeout_seconds: float


class LoggingSettings(TypedDict):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    max_size_mb: int
    backup_count: int


class DiagnosticsSettings(TypedDict):
    max_record_bytes: int
    max_pending_bytes: int


class ProxySettings(TypedDict):
    dns_timeout: int
    connect_timeout: int
    idle_timeout: int


class NetworkSettings(TypedDict):
    subnet: str
    proxy_address: str
    scout_address: str
    browser_address: str
    proxy_port: int
    control_port: int
    relay_port: int


class LifecycleSettings(TypedDict):
    startup_timeout: int
    control_connect_timeout: int
    shutdown_timeout: int
    smoke_timeout: int


class AgentSettings(TypedDict):
    api_max_retries: int
    reasoning_effort: NotRequired[str]


class ModelSettings(TypedDict):
    provider: str
    default: str


class ToolTimeouts(TypedDict):
    sequential_call: float


class Timeouts(TypedDict):
    tools: ToolTimeouts


class ScoutSettings(TypedDict):
    agent: AgentSettings
    model: NotRequired[ModelSettings]
    timeouts: Timeouts
    logging: LoggingSettings
    browser: BrowserSettings
    scout_diagnostics: DiagnosticsSettings
    scout_network: NetworkSettings
    scout_proxy: ProxySettings
    scout_lifecycle: LifecycleSettings
    scout_recovery: RecoverySettings
    scout_reporting: ReportingSettings
    scout_review: ReviewSettings
    scout_mission: MissionSettings


def load_settings(path: str | Path | None = None) -> ScoutSettings:
    """Read and parse the selected operating file at process entry."""
    try:
        source = CONFIG if path is None else Path(path)
        if not stat.S_ISREG(source.stat().st_mode):
            raise ValueError
        return parse_settings(source.read_bytes())
    except (OSError, ValueError):
        raise ValueError('Invalid Scout operating settings.') from None


def parse_settings(contents: bytes | str) -> ScoutSettings:
    try:
        config = yaml.safe_load(contents)
        if not isinstance(config, dict):
            raise ValueError
        review = config.setdefault('scout_review', {})
        if not isinstance(review, dict) or review.keys() - DEFAULT_REVIEW.keys():
            raise ValueError
        for key, default in DEFAULT_REVIEW.items():
            value = review.setdefault(key, default)
            if type(value) is not int or not 1 <= value <= sys.maxsize:
                raise ValueError
        if review['max_evidence_chars'] < 256:
            raise ValueError
        reporting = config.setdefault('scout_reporting', {})
        reporting_defaults = {'interval_seconds': 900, 'page_timeout_seconds': 2, 'shutdown_timeout_seconds': 5}
        if not isinstance(reporting, dict):
            raise ValueError
        for key, value in reporting_defaults.items():
            reporting.setdefault(key, value)
        if (set(reporting) != set(reporting_defaults)
                or any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                       for value in reporting.values())
                or reporting['interval_seconds'] > 86400
                or reporting['page_timeout_seconds'] > 30
                or not reporting['page_timeout_seconds'] < reporting['shutdown_timeout_seconds'] <= 60):
            raise ValueError
        logging = config["logging"]
        diagnostics = config["scout_diagnostics"]
        if (set(diagnostics) != {"max_record_bytes", "max_pending_bytes"}
                or type(diagnostics["max_record_bytes"]) is not int
                or not 1024 <= diagnostics["max_record_bytes"] <= 1024 ** 2
                or type(diagnostics["max_pending_bytes"]) is not int
                or not 2 * diagnostics["max_record_bytes"] <= diagnostics["max_pending_bytes"] <= 16 * 1024 ** 2):
            raise ValueError
        browser = config["browser"]
        if not isinstance(browser, dict):
            raise ValueError
        browser.setdefault('ad_blocking', True)
        browser.setdefault('request_timeout', 400)
        browser.setdefault('capture_timeout', 3)
        browser.setdefault('page_update_timeout', browser['observation_timeout'])
        timeouts = config.setdefault('timeouts', {})
        if not isinstance(timeouts, dict):
            raise ValueError
        timeouts = timeouts.setdefault('tools', {})
        if not isinstance(timeouts, dict):
            raise ValueError
        timeouts.setdefault('sequential_call', 420)
        recovery = config.setdefault('scout_recovery', {
            'strategy': 'reconnect_then_restart', 'reconnect_attempts': 2,
            'restart_attempts': 1, 'attempt_timeout': 30})
        if not isinstance(recovery, dict):
            raise ValueError
        recovery.setdefault('max_replacements', 2)
        recovery.setdefault('max_repair_seconds', 120)
        mission = config.setdefault('scout_mission', {})
        if not isinstance(mission, dict):
            raise ValueError
        defaults = {'max_review_rounds': 2, 'max_consecutive_failures': 5, 'research_model_requests': 100,
                    'research_seconds': 3600, 'finalization_model_requests': 2, 'finalization_seconds': 60}
        for key, value in defaults.items():
            mission.setdefault(key, value)
        if set(mission) != set(defaults):
            raise ValueError
        if type(mission['max_review_rounds']) is not int or mission['max_review_rounds'] < 0:
            raise ValueError
        for key in ('max_consecutive_failures', 'research_model_requests', 'finalization_model_requests'):
            if type(mission[key]) is not int or not 1 <= mission[key] <= 10000:
                raise ValueError
        for value in (mission['research_seconds'], mission['finalization_seconds'], recovery['max_repair_seconds']):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400:
                raise ValueError
        if type(recovery['max_replacements']) is not int or not 0 <= recovery['max_replacements'] <= 100:
            raise ValueError
        if (set(recovery) != {'strategy', 'reconnect_attempts', 'restart_attempts', 'attempt_timeout', 'max_replacements', 'max_repair_seconds'}
                or recovery['strategy'] not in {'reconnect', 'restart', 'reconnect_then_restart'}):
            raise ValueError
        for key in ('reconnect_attempts', 'restart_attempts'):
            if type(recovery[key]) is not int or not 1 <= recovery[key] <= 10:
                raise ValueError
        timeout = recovery['attempt_timeout']
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise ValueError
        if browser["mode"] not in {"headless", "headed"}:
            raise ValueError
        permissions = browser["action_permissions"]
        if (not isinstance(permissions, dict) or set(permissions) - ACTION_FIELDS.keys()
                or any(not isinstance(mode, str) or mode not in ACTION_MODES for mode in permissions.values())
                or type(browser["scroll_pixels"]) is not int or browser["scroll_pixels"] <= 0):
            raise ValueError
        if type(browser["navigation_retries"]) is not int or browser["navigation_retries"] < 0:
            raise ValueError
        viewport = browser["viewport"]
        proxy = config["scout_proxy"]
        lifecycle = config["scout_lifecycle"]
        network = config["scout_network"]
        if set(lifecycle) != {"startup_timeout", "control_connect_timeout", "shutdown_timeout", "smoke_timeout"}:
            raise ValueError
        if set(network) != {"subnet", "proxy_address", "scout_address", "browser_address",
                            "proxy_port", "control_port", "relay_port"}:
            raise ValueError
        subnet = ipaddress.IPv4Network(network["subnet"])
        addresses = [ipaddress.IPv4Address(network[key]) for key in
                     ("proxy_address", "scout_address", "browser_address")]
        if (not subnet.is_private or len(set(addresses)) != 3
                or any(address not in subnet or address in {subnet.network_address, subnet.broadcast_address}
                       for address in addresses)):
            raise ValueError
        if len({network[key] for key in ("proxy_port", "control_port", "relay_port")}) != 3:
            raise ValueError
        if set(logging) != {"level", "max_size_mb", "backup_count"}:
            raise ValueError
        if set(proxy) != {"dns_timeout", "connect_timeout", "idle_timeout"}:
            raise ValueError
        if (set(browser) != {"cloud_provider", "engine", "use_real_profile", "mode", "ad_blocking",
                            "auto_local_for_private_urls", "command_timeout", "navigation_retries",
                            "request_timeout", "capture_timeout", "observation_timeout",
                            "interaction_observation_timeout", "page_update_timeout",
                            "viewport", "action_permissions", "scroll_pixels"}
                or browser["cloud_provider"] != "local" or browser["engine"] != "chrome"
                or type(browser["ad_blocking"]) is not bool
                or browser["use_real_profile"] is not False
                or browser["auto_local_for_private_urls"] is not False):
            raise ValueError
        for key in ("request_timeout", "capture_timeout"):
            value = browser[key]
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 3600:
                raise ValueError
        outer = config['timeouts']['tools']['sequential_call']
        if (type(outer) not in (int, float) or not math.isfinite(outer)
                or outer < browser['request_timeout'] + browser['capture_timeout'] + 1):
            raise ValueError
        retries = config['agent']['api_max_retries']
        if type(retries) is not int or retries < 1:
            raise ValueError
        for key in ("observation_timeout", "interaction_observation_timeout", "page_update_timeout"):
            value = browser[key]
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 120:
                raise ValueError
        if browser["interaction_observation_timeout"] > browser["observation_timeout"]:
            raise ValueError
        if set(viewport) != {"width", "height", "device_scale_factor"}:
            raise ValueError
        for key in ("width", "height"):
            if type(viewport[key]) is not int or not 1 <= viewport[key] <= 2**31 - 1:
                raise ValueError
        scale = viewport["device_scale_factor"]
        if type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0:
            raise ValueError
        for value, low, high in [
            (logging["max_size_mb"], 1, 1024), (logging["backup_count"], 1, 20),
            (browser["command_timeout"], 1, 120),
            *[(proxy[key], 1, 300) for key in proxy],
            *[(lifecycle[key], 1, 300) for key in lifecycle],
            *[(network[key], 1024, 65535) for key in ("proxy_port", "control_port", "relay_port")],
        ]:
            if type(value) is not int or not low <= value <= high:
                raise ValueError
        if logging["level"] not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError
        return config
    except (OSError, ValueError, TypeError, KeyError, OverflowError, yaml.YAMLError):
        raise ValueError("Invalid Scout operating settings.") from None
