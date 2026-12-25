"""Normalise Docker, Compose and host state into one JSON-serialisable snapshot."""
from __future__ import annotations

import ipaddress
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable

from .compose import ComposeProject, locate_override
from .discovery import PROBE_LABEL, interface_kind, probe_host, probe_image, relevant_network
from .store import ConflictError

PROJECT = "com.docker.compose.project"
SERVICE = "com.docker.compose.service"
CONFIG_FILES = "com.docker.compose.project.config_files"
WORKING_DIR = "com.docker.compose.project.working_dir"
NETWORK_KEY = "com.docker.compose.network"
SELF = "com.hattimon.dcc-updater"
HELPERS = {PROBE_LABEL, "com.hattimon.dcc-updater-self-update-helper"}
START_FAILURE = re.compile(r"port is already allocated|address already in use|ports are not available|port is already in use|"
                           r"cannot assign requested address|failed programming external connectivity|pool overlaps|"
                           r"failed to set up container networking|network \S+ not found|"
                           r"no configured subnet|invalid address", re.I)


def port_span(value: Any) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", str(value or ""))
    if not match:
        return None
    low, high = int(match.group(1)), int(match.group(2) or match.group(1))
    return (low, high) if 0 < low <= high < 65536 else None


def _bindings(mapping: Any) -> list[dict[str, Any]]:
    result = []
    for target, entries in (mapping or {}).items():
        port, _, protocol = str(target).partition("/")
        for entry in entries or []:
            span = port_span(entry.get("HostPort"))
            if span:
                item = {"ip": str(entry.get("HostIp") or ""), "port": span[0], "end": span[1],
                        "protocol": protocol or "tcp", "target": port}
                if item not in result:
                    result.append(item)
    return result


def container_record(container: Any) -> dict[str, Any]:
    attrs = container.attrs
    config, host = attrs.get("Config") or {}, attrs.get("HostConfig") or {}
    labels, state = config.get("Labels") or {}, attrs.get("State") or {}
    networks = {}
    for name, item in ((attrs.get("NetworkSettings") or {}).get("Networks") or {}).items():
        ipam = item.get("IPAMConfig") or {}
        networks[name] = {
            "id": str(item.get("NetworkID") or ""), "ip": str(item.get("IPAddress") or ""),
            "ip6": str(item.get("GlobalIPv6Address") or ""), "static": str(ipam.get("IPv4Address") or ""),
            "static6": str(ipam.get("IPv6Address") or ""), "aliases": list(item.get("Aliases") or []),
        }
    status, error = str(state.get("Status") or "unknown"), str(state.get("Error") or "")
    return {
        "id": str(container.id), "name": str(getattr(container, "name", "") or attrs.get("Name") or "").lstrip("/"),
        "image": str(config.get("Image") or ""), "image_id": str(attrs.get("Image") or ""), "created": str(attrs.get("Created") or ""),
        "status": status, "running": status in {"running", "paused", "restarting"},
        # A start that Docker refused is an outage; a container somebody stopped is not.
        "failed": status in {"created", "exited", "dead"} and bool(START_FAILURE.search(error)), "error": error[:300],
        "health": str((state.get("Health") or {}).get("Status") or ""),
        "healthcheck": bool((config.get("Healthcheck") or {}).get("Test") not in (None, [], ["NONE"])),
        "restart": str((host.get("RestartPolicy") or {}).get("Name") or "no"),
        "mode": str(host.get("NetworkMode") or "default"), "ports": _bindings(host.get("PortBindings")),
        "published": _bindings((attrs.get("NetworkSettings") or {}).get("Ports")),
        "networks": networks, "project": str(labels.get(PROJECT) or ""), "service": str(labels.get(SERVICE) or ""),
        "files": str(labels.get(CONFIG_FILES) or ""), "directory": str(labels.get(WORKING_DIR) or ""),
        "config_hash": str(labels.get("com.docker.compose.config-hash") or ""),
        "oneoff": str(labels.get("com.docker.compose.oneoff") or "").lower() == "true",
        "swarm": any(key.startswith("com.docker.swarm.") for key in labels),
        "is_self": labels.get(SELF) == "true",
        "volumes": [{"type": m.get("Type"), "source": str(m.get("Name") or m.get("Source") or ""), "target": str(m.get("Destination") or "")}
                    for m in attrs.get("Mounts") or []],
        # Only host:port references are kept; environment values stay in Docker.
        "references": sorted({int(v) for v in re.findall(r":(\d{2,5})\b", " ".join(
            [*map(str, config.get("Env") or []), *(f"{k}={v}" for k, v in labels.items() if not k.startswith("com.docker.compose"))])) if int(v) < 65536}),
    }


def network_record(network: Any) -> dict[str, Any]:
    attrs = network.attrs
    options, labels = attrs.get("Options") or {}, attrs.get("Labels") or {}
    subnets = []
    for item in (attrs.get("IPAM") or {}).get("Config") or []:
        try:
            subnet = str(ipaddress.ip_network(item.get("Subnet") or "", strict=False))
        except ValueError:
            continue
        subnets.append({"subnet": subnet, "gateway": str(item.get("Gateway") or "").split("/", 1)[0], "ip_range": str(item.get("IPRange") or "")})
    identifier = str(attrs.get("Id") or getattr(network, "id", ""))
    name = str(attrs.get("Name") or getattr(network, "name", ""))
    return {"id": identifier, "name": name, "driver": str(attrs.get("Driver") or ""), "scope": str(attrs.get("Scope") or ""),
            "subnets": subnets, "project": str(labels.get(PROJECT) or ""), "key": str(labels.get(NETWORK_KEY) or ""),
            "created": str(attrs.get("Created") or ""), "internal": bool(attrs.get("Internal")),
            "bridge": str(options.get("com.docker.network.bridge.name") or ("docker0" if name == "bridge" else "br-" + identifier[:12]))}


def load_project(service: Any, name: str, members: list[dict[str, Any]], runner: Callable | None = None,
                 binary: list[str] | None = None) -> dict[str, Any]:
    """Resolve one Compose project, or explain why its files are out of reach."""
    source = max(members, key=lambda item: (len(item["files"].split(",")), item["created"]))
    record: dict[str, Any] = {"name": name, "state": "unreachable", "directory": source["directory"], "files": [], "detail": "",
                              "writable": False, "model": None, "managed": "", "plain": False}
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", name) or not source["files"]:
        return record
    try:
        directory = Path(source["directory"] or Path(source["files"].split(",")[0]).parent)
        if not directory.is_absolute() or not directory.is_dir() or not service._path_is_under(directory, service.compose_roots):
            return record
        directory = directory.resolve(strict=True)
        files = []
        for value in filter(None, (item.strip() for item in source["files"].split(","))):
            path = (Path(value) if Path(value).is_absolute() else directory / value)
            if path.name in ("compose.override.yaml", "compose.dcc-conflicts.yaml") and not path.exists():
                continue  # A repair that was rolled back by hand.
            path = path.resolve(strict=True)
            if not path.is_file() or not service._path_is_under(path, service.compose_roots):
                return record
            files.append(path)
        if not files:
            return record
        managed, complete, plain = locate_override(directory, files)
        existing = [path for path in complete if path.exists()]
        record.update(directory=str(directory), files=[str(path) for path in existing], managed=str(managed), plain=plain,
                      writable=os.access(directory, os.W_OK) and (not managed.exists() or os.access(managed, os.W_OK)))
        record["newest"] = max(path.stat().st_mtime for path in (*existing, *((directory / ".env",) if (directory / ".env").is_file() else ())))
        project = compose_project(service, record, runner, binary)
        record.update(model=project.model(), state="ok")
    except (OSError, RuntimeError):
        return record
    except ConflictError as exc:
        record.update(state=exc.code, detail=str(exc.params.get("detail", "")))
    return record


def compose_project(service: Any, record: dict[str, Any], runner: Callable | None = None, binary: list[str] | None = None) -> ComposeProject:
    return ComposeProject(record["name"], Path(record["directory"]), [Path(path) for path in record["files"]],
                          binary or [service.compose_bin], **({"runner": runner} if runner else {}))


def build_snapshot(service: Any, *, reserved: list[str] = (), runner: Callable | None = None, binary: list[str] | None = None,
                   probe: Callable = probe_host, compose: bool = True, progress: Callable[[str], None] = lambda _m: None) -> dict[str, Any]:
    client = service.client
    raw = [item for item in client.containers.list(all=True, ignore_removed=True)
           if not HELPERS & set((item.attrs.get("Config") or {}).get("Labels") or {})]
    containers = [container_record(item) for item in raw]
    networks = [network_record(item) for item in client.networks.list()]
    try:
        volumes = [str(item.name) for item in client.volumes.list()]
    except Exception:
        volumes = None  # Unknown is not the same as missing.
    try:
        info = client.info() or {}
    except Exception:
        info = {}
    desktop = "docker desktop" in str(info.get("OperatingSystem") or "").lower()
    host: dict[str, Any] = {"name": str(info.get("Name") or "")[:120], "desktop": desktop, "probe": "unavailable",
                            "networks": [], "sockets": [], "interfaces": []}
    image = probe_image(raw)
    if image:
        progress("conflict_probe")
        try:
            data = probe(client, image)
            host.update(host_networks(data, networks), probe="partial" if data["errors"] else "ok", sockets=data["sockets"])
        except Exception as exc:
            logging.getLogger(__name__).warning("Host network probe unavailable (%s).", type(exc).__name__)
    else:
        host["probe"] = "no_image"
    for value in reserved:
        host["networks"].append({"cidr": value, "interface": "", "kind": "reserved"})
    projects: dict[str, Any] = {}
    if compose:
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in containers:
            if item["project"] and not item["oneoff"]:
                groups.setdefault(item["project"], []).append(item)
        for name, members in sorted(groups.items()):
            projects[name] = load_project(service, name, members, runner, binary)
    return {"host": host, "containers": containers, "networks": networks, "volumes": volumes, "projects": projects}


def host_networks(data: dict[str, Any], networks: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge addresses and routes, leaving out interfaces that belong to Docker."""
    bridges = frozenset(item["bridge"] for item in networks)
    found: dict[str, dict[str, Any]] = {}
    interfaces = {}
    for item in [*data["addresses"], *data["routes"]]:
        kind = interface_kind(item["interface"], bridges)
        if kind in {"loopback", "docker"}:
            continue
        interfaces[item["interface"]] = kind
        cidr = relevant_network(item["cidr"])
        if cidr is None:
            continue
        entry = found.setdefault(cidr, {"cidr": cidr, "interface": item["interface"], "kind": kind})
        # The same LAN on Ethernet and Wi-Fi is one conflict, not two.
        if item["interface"] not in entry["interface"].split(", "):
            entry["interface"] += ", " + item["interface"]
    return {"networks": list(found.values()), "interfaces": [{"name": k, "kind": v} for k, v in sorted(interfaces.items())]}
