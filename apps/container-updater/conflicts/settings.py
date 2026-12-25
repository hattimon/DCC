"""Validated settings: monitoring, alerts, schedules, pools and repair policy."""
from __future__ import annotations

import copy
import fnmatch
import ipaddress
import re
from typing import Any

from scheduler import next_run, validate_config

from .store import ConflictError

# Ordered from no automation to full policy-driven repair.
MODES = ("off", "diagnose", "notify", "plan", "repair_safe", "repair_policy")
REPAIR_MODES = {"repair_safe", "repair_policy"}
ALERTS = ("new", "critical", "plan", "repaired", "failed", "rollback")
TYPES = ("subnet_lan", "subnet_vpn", "subnet_host", "subnet_docker", "port", "static_ip", "ipam",
         "container_name", "missing_network", "missing_volume", "missing_path", "missing_env", "compose_invalid")
SCHEDULE = {"enabled": False, "kind": "daily", "time": "04:00", "date": "", "timezone": "UTC",
            "weekday": 0, "month_day": 1, "every": 1, "unit": "days", "days": []}

DEFAULTS: dict[str, Any] = {
    "detection": True,
    "periodic": {"enabled": True, "hours": 12},
    # Panel alerts appear on the Conflicts tab. Delivery to e-mail or messengers
    # additionally requires the channels configured in Reports.
    "alerts": {"enabled": True, "new": True, "critical": True, "plan": False, "repaired": True, "failed": True,
               "rollback": True, "muted_types": [], "muted_applications": [], "muted_hosts": []},
    "scan_schedule": copy.deepcopy(SCHEDULE),
    # Automatic repair is off until an administrator selects a repair mode.
    "automation": {"mode": "off", "after_updates": False, "delay_minutes": 5, "schedule": copy.deepcopy(SCHEDULE),
                   "window_minutes": 0, "max_attempts": 2, "max_repairs": 5, "include": [], "exclude": [],
                   "allow_ports": True, "allow_networks": True},
    "pools": {"subnets": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"], "ports": "20000-29999"},
    "reserved": {"subnets": [], "ports": []},
    "protected": {"applications": [], "networks": [], "ports": [], "volumes": []},
}

NAME = re.compile(r"[a-zA-Z0-9*?][a-zA-Z0-9_.*?-]{0,127}")


def _object(value, name):
    if not isinstance(value, dict):
        raise ConflictError("settings_invalid", field=name)
    return value


def _flag(value, name):
    if not isinstance(value, bool):
        raise ConflictError("settings_invalid", field=name)
    return value


def _number(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ConflictError("settings_invalid", field=name)
    return value


def _names(value, name, limit=100):
    if not isinstance(value, list) or len(value) > limit or any(
            not isinstance(item, str) or not NAME.fullmatch(item) for item in value):
        raise ConflictError("settings_invalid", field=name)
    return list(dict.fromkeys(value))


def _subnets(value, name, *, private=False):
    if not isinstance(value, list) or len(value) > 50:
        raise ConflictError("settings_invalid", field=name)
    result = []
    for item in value:
        try:
            network = ipaddress.ip_network(item, strict=True)
        except (ValueError, TypeError):
            raise ConflictError("subnet_invalid", field=name) from None
        if private and (not network.is_private or network.is_loopback or network.is_link_local
                        or network.prefixlen > (28 if network.version == 4 else 64)):
            raise ConflictError("subnet_invalid", field=name)
        result.append(str(network))
    return list(dict.fromkeys(result))


def _ports(value, name):
    if not isinstance(value, list) or len(value) > 500 or any(type(item) is not int or not 1 <= item <= 65535 for item in value):
        raise ConflictError("settings_invalid", field=name)
    return sorted(set(value))


def port_range(value: Any) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,5})-(\d{1,5})", value) if isinstance(value, str) else None
    low, high = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
    if not 1024 <= low < high <= 65535:
        raise ConflictError("settings_invalid", field="pools.ports")
    return low, high


def _schedule(value, name):
    value = _object(value, name)
    try:
        config = validate_config({**SCHEDULE, **{key: value[key] for key in SCHEDULE if key in value and key != "days"},
                                  "action": "scan", "targets": [], "panel_first": False})
    except ValueError:
        raise ConflictError("schedule_invalid", field=name) from None
    days = value.get("days", [])
    if not isinstance(days, list) or any(type(day) is not int or not 0 <= day <= 6 for day in days):
        raise ConflictError("schedule_invalid", field=name)
    return {**{key: config[key] for key in SCHEDULE if key != "days"}, "days": sorted(set(days))}


def validate(payload: Any) -> dict[str, Any]:
    """Merge onto defaults and reject anything ambiguous. Unknown keys are dropped."""
    payload = _object(payload, "settings")
    merged = copy.deepcopy(DEFAULTS)
    for key, default in DEFAULTS.items():
        if key not in payload:
            continue
        if isinstance(default, dict):
            merged[key].update({k: v for k, v in _object(payload[key], key).items() if k in default})
        else:
            merged[key] = payload[key]
    _flag(merged["detection"], "detection")
    _flag(merged["periodic"]["enabled"], "periodic.enabled")
    _number(merged["periodic"]["hours"], "periodic.hours", 1, 168)
    alerts = merged["alerts"]
    for key in ("enabled", *ALERTS):
        _flag(alerts[key], "alerts." + key)
    if not isinstance(alerts["muted_types"], list) or set(alerts["muted_types"]) - set(TYPES):
        raise ConflictError("settings_invalid", field="alerts.muted_types")
    for key in ("muted_applications", "muted_hosts"):
        alerts[key] = _names(alerts[key], "alerts." + key)
    merged["scan_schedule"] = _schedule(merged["scan_schedule"], "scan_schedule")
    auto = merged["automation"]
    if auto["mode"] not in MODES:
        raise ConflictError("settings_invalid", field="automation.mode")
    for key in ("after_updates", "allow_ports", "allow_networks"):
        _flag(auto[key], "automation." + key)
    for key, low, high in (("delay_minutes", 0, 1440), ("window_minutes", 0, 1440), ("max_attempts", 1, 10), ("max_repairs", 1, 50)):
        _number(auto[key], "automation." + key, low, high)
    auto["include"], auto["exclude"] = _names(auto["include"], "automation.include"), _names(auto["exclude"], "automation.exclude")
    auto["schedule"] = _schedule(auto["schedule"], "automation.schedule")
    merged["pools"]["subnets"] = _subnets(merged["pools"]["subnets"], "pools.subnets", private=True)
    if not merged["pools"]["subnets"]:
        raise ConflictError("subnet_invalid", field="pools.subnets")
    port_range(merged["pools"]["ports"])
    merged["reserved"] = {"subnets": _subnets(merged["reserved"]["subnets"], "reserved.subnets"),
                          "ports": _ports(merged["reserved"]["ports"], "reserved.ports")}
    protected = merged["protected"]
    for key in ("applications", "networks", "volumes"):
        protected[key] = _names(protected[key], "protected." + key)
    protected["ports"] = _ports(protected["ports"], "protected.ports")
    return merged


def next_due(schedule: dict[str, Any], after: float) -> float | None:
    """Reuse the updater's DST-safe calendar and add a weekday filter to daily runs."""
    config = {**schedule, "action": "scan", "targets": [], "panel_first": False}
    due = next_run(config, after)
    if due is None or schedule["kind"] != "daily" or not schedule["days"]:
        return due
    from datetime import datetime
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(schedule["timezone"])
    for _ in range(8):
        if datetime.fromtimestamp(due, zone).weekday() in schedule["days"]:
            return due
        due = next_run(config, due)
    return None


def matches(patterns: list[str], *names: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns for name in names if name)


def selected(auto: dict[str, Any], *names: str) -> bool:
    """Exclusions always win; an empty include list means every application."""
    return (not auto["include"] or matches(auto["include"], *names)) and not matches(auto["exclude"], *names)


def protected(settings: dict[str, Any], *, names=(), networks=(), ports=(), volumes=()) -> bool:
    rules = settings["protected"]
    return (matches(rules["applications"], *names) or matches(rules["networks"], *networks)
            or matches(rules["volumes"], *volumes) or bool(set(rules["ports"]) & set(ports)))
