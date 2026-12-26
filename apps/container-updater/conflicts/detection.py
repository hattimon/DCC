"""Pure conflict detection: normalised snapshot in, deduplicated findings out.

A finding describes one real collision and names the side that a repair would
change. Shared resources that work as intended produce no finding: published
ports of the container being checked, macvlan networks on the LAN, one network
used by many services, and two services on different addresses.
"""
from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any, Iterable

from .allocation import addresses_overlap, overlaps
from .inventory import port_span
from .store import digest

SEVERITIES = ("critical", "high", "warning", "info")
BUILT_IN = {"bridge", "host", "none", "default"}  # Docker finds these by name.
LAN_DRIVERS = {"macvlan", "ipvlan"}  # These use a host subnet on purpose.
HOST_KINDS = {"lan": "subnet_lan", "vpn": "subnet_vpn", "virtual": "subnet_host", "reserved": "subnet_host"}
REPAIRABLE = {"subnet_lan", "subnet_vpn", "subnet_host", "subnet_docker", "port", "static_ip"}


def finding(kind: str, severity: str, *, resource: str, other: str = "", other_kind: str = "", project: str = "", service: str = "",
            container: str = "", network: str = "", key: str = "", latent: bool = False, needs_host: bool = False,
            subject: str = "", **current: Any) -> dict[str, Any]:
    application = project or container or network
    subject = subject or ("compose" if project else "container" if container else "network")
    # Names, not IDs: recreating a container must not create a second entry.
    identity = [kind, subject, application, service, key or network, resource, other_kind, other if other_kind != "host" else ""]
    return {"id": digest(identity)[:20], "type": kind, "severity": severity, "application": application, "project": project,
            "service": service, "container": container, "network": network, "key": key, "resource": resource, "other": other,
            "other_kind": other_kind, "latent": latent, "needs_host": needs_host, "subject": subject,
            "repairable": kind in REPAIRABLE and subject != "daemon", "current": current}


def detect(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    found = [*network_conflicts(snapshot), *port_conflicts(snapshot), *address_conflicts(snapshot), *project_conflicts(snapshot),
             *missing_networks(snapshot)]
    unique: dict[str, dict[str, Any]] = {}
    for item in found:
        unique.setdefault(item["id"], {**item, "host": snapshot["host"]["name"]})
    return sorted(unique.values(), key=lambda item: (SEVERITIES.index(item["severity"]), item["application"], item["resource"]))


# Networks -----------------------------------------------------------------

def model_networks(project: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Networks a project owns, keyed as in its Compose file."""
    result = {}
    for key, item in ((project.get("model") or {}).get("networks") or {}).items():
        item = item or {}
        if item.get("external"):
            continue
        result[key] = {"name": item.get("name") or f"{project['name']}_{key}", "driver": item.get("driver") or "bridge",
                       "config": [entry for entry in (item.get("ipam") or {}).get("config") or [] if entry.get("subnet")]}
    return result


def owned_networks(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Existing Docker networks plus subnets a project would create next."""
    result = []
    names = {item["name"]: item for item in snapshot["networks"]}
    planned = {}
    for project in snapshot["projects"].values():
        for key, item in model_networks(project).items():
            planned[item["name"]] = (project["name"], key, item)
    for item in snapshot["networks"]:
        owner = planned.get(item["name"])
        result.append({**item, "exists": True, "project": item["project"] or (owner[0] if owner else ""),
                       "key": item["key"] or (owner[1] if owner else "")})
    for name, (project, key, item) in planned.items():
        if name not in names and item["config"]:
            result.append({"id": "", "name": name, "driver": item["driver"], "project": project, "key": key, "exists": False, "created": "~",
                           "subnets": [{"subnet": str(ipaddress.ip_network(entry["subnet"], strict=False)), "gateway": "", "ip_range": ""}
                                       for entry in item["config"] if valid_subnet(entry["subnet"])]})
    return result


def valid_subnet(value: str) -> bool:
    try:
        ipaddress.ip_network(value, strict=False)
        return True
    except ValueError:
        return False


def _network_subject(network: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    if network["name"] in {"bridge", "docker_gwbridge"}:
        return {"subject": "daemon", "network": network["name"]}
    if network["project"]:
        return {"project": network["project"], "network": network["name"], "key": network["key"], "subject": "compose"}
    return {"network": network["name"], "subject": "network"}


def network_conflicts(snapshot: dict[str, Any]) -> Iterable[dict[str, Any]]:
    networks = [item for item in owned_networks(snapshot) if item["driver"] in {"bridge", *LAN_DRIVERS}]
    used = {item["id"] for container in snapshot["containers"] if container["running"] for item in container["networks"].values()}
    for network in networks:
        if network["driver"] in LAN_DRIVERS:
            continue
        for entry in network["subnets"]:
            for host in snapshot["host"]["networks"]:
                if not overlaps(entry["subnet"], host["cidr"]):
                    continue
                active = network["id"] in used or not network["exists"]
                severity = {"lan": "critical", "vpn": "high"}.get(host["kind"], "warning")
                yield finding(HOST_KINDS[host["kind"]], severity if active else "warning", resource=entry["subnet"], other=host["cidr"],
                              other_kind=host["kind"], needs_host=host["kind"] != "reserved", interface=host["interface"], active=active,
                              **_network_subject(network, snapshot))
    for index, left in enumerate(networks):
        for right in networks[index + 1:]:
            if left["driver"] in LAN_DRIVERS and right["driver"] in LAN_DRIVERS:
                continue  # Allowed on different parent interfaces or VLANs.
            for a in left["subnets"]:
                for b in right["subnets"]:
                    if not overlaps(a["subnet"], b["subnet"]):
                        continue
                    # Change what DCC can persist first, then the newer network.
                    rank = lambda n: (n["name"] in {"bridge", "docker_gwbridge"}, n["driver"] in LAN_DRIVERS,
                                      snapshot["projects"].get(n["project"], {}).get("state") != "ok")
                    first, second = (left, a), (right, b)
                    if rank(second[0]) < rank(first[0]) or (rank(second[0]) == rank(first[0]) and second[0]["created"] > first[0]["created"]):
                        first, second = second, first
                    yield finding("subnet_docker", "critical" if not first[0]["exists"] else "high", resource=first[1]["subnet"],
                                  other=f"{second[0]['name']} {second[1]['subnet']}", other_kind="docker",
                                  active=True, **_network_subject(first[0], snapshot))


# Ports --------------------------------------------------------------------

def desired_ports(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """What every container or service claims, with its owner."""
    result, modelled = [], set()
    for project in snapshot["projects"].values():
        for service, item in ((project.get("model") or {}).get("services") or {}).items():
            members = [c for c in snapshot["containers"] if c["project"] == project["name"] and c["service"] == service and not c["oneoff"]]
            if not members and item.get("profiles"):
                continue  # An inactive profile claims nothing.
            modelled.add((project["name"], service))
            container = members[0] if members else None
            for port in item.get("ports") or []:
                span = port_span(port.get("published"))
                if span:
                    result.append({"ip": str(port.get("host_ip") or ""), "port": span[0], "end": span[1], "protocol": port.get("protocol") or "tcp",
                                   "target": str(port.get("target")), "project": project["name"], "service": service, "container": container})
    for container in snapshot["containers"]:
        if (container["project"], container["service"]) in modelled or container["swarm"]:
            continue
        for port in container["ports"]:
            result.append({**port, "project": container["project"], "service": container["service"], "container": container})
    return result


def _owner(claim: dict[str, Any]) -> tuple[str, str]:
    return (claim["project"], claim["service"]) if claim["project"] else ("", claim["container"]["name"])


def container_ports(snapshot: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(port, container) for container in snapshot["containers"] if container["running"]
            for port in (container["published"] or container["ports"])]


def port_users(snapshot: dict[str, Any], ip: str, port: int, protocol: str, *, ignore: tuple[str, str] | None = None) -> list[dict[str, str]]:
    """Who currently holds a host port: containers first, then host processes."""
    published = container_ports(snapshot)
    users = []
    for item, container in published:
        owner = (container["project"], container["service"]) if container["project"] else ("", container["name"])
        if owner != ignore and item["protocol"] == protocol and item["port"] <= port <= item["end"] and addresses_overlap(ip, item["ip"]):
            entry = {"kind": "container", "name": container["name"]}
            if entry not in users:
                users.append(entry)
    for socket in snapshot["host"]["sockets"]:
        if socket["protocol"] != protocol or socket["port"] != port or not addresses_overlap(ip, socket["ip"], dual_stack=True):
            continue
        # docker-proxy listens for published ports; those are already accounted for.
        if any(item["protocol"] == protocol and item["port"] <= port <= item["end"] and addresses_overlap(item["ip"], socket["ip"], dual_stack=True)
               for item, _container in published):
            continue
        entry = {"kind": "host", "name": socket["ip"]}
        if not any(user["kind"] == "host" for user in users):
            users.append(entry)
    return users


def port_conflicts(snapshot: dict[str, Any]) -> Iterable[dict[str, Any]]:
    claims = desired_ports(snapshot)
    for index, claim in enumerate(claims):
        container = claim["container"]
        if claim["end"] != claim["port"]:
            continue  # Docker picks any free port from a range.
        actual = container and container["running"] and any(
            item["protocol"] == claim["protocol"] and item["port"] <= claim["port"] <= item["end"] and item["target"] == claim["target"]
            for item in container["published"] or container["ports"])
        if actual or (container and container["name"].startswith("dcc-backup-")):
            continue
        failed = bool(container and container["failed"])
        # A stopped container that nobody is trying to start is only a hint.
        wanted = failed or container is None or container["running"]
        severity = "critical" if failed else "warning" if wanted else "info"
        common = dict(resource=f"{claim['port']}/{claim['protocol']}", project=claim["project"], service=claim["service"],
                      container=container["name"] if container else "", latent=not wanted, ip=claim["ip"], target=claim["target"],
                      port=claim["port"], protocol=claim["protocol"], failed=failed)
        users = port_users(snapshot, claim["ip"], claim["port"], claim["protocol"], ignore=_owner(claim))
        for user in users[:1]:
            yield finding("port", severity, other=user["name"], other_kind=user["kind"], needs_host=user["kind"] == "host", **common)
        if users:
            continue
        # Two services of one project that both want the port, even before either runs.
        rival = next((other for other in claims[:index] if other["project"] and other["project"] == claim["project"]
                      and _owner(other) != _owner(claim) and other["protocol"] == claim["protocol"] and other["end"] == other["port"] == claim["port"]
                      and addresses_overlap(other["ip"], claim["ip"])), None)
        if rival:
            yield finding("port", severity if severity != "info" else "warning", other=rival["service"], other_kind="service",
                          **{**common, "latent": False})


# Addresses ----------------------------------------------------------------

def address_conflicts(snapshot: dict[str, Any]) -> Iterable[dict[str, Any]]:
    subnets = {item["id"]: item for item in snapshot["networks"]}
    for container in snapshot["containers"]:
        for name, item in container["networks"].items():
            static, network = item["static"], subnets.get(item["id"])
            if not static or network is None:
                continue
            place = dict(project=container["project"], service=container["service"], container=container["name"], network=name, key=network["key"])
            ranges = [entry["subnet"] for entry in network["subnets"]]
            if ranges and not any(ipaddress.ip_address(static) in ipaddress.ip_network(value) for value in ranges):
                yield finding("static_ip", "critical", resource=static, other=", ".join(ranges), other_kind="subnet", **place)
                continue
            if container["running"]:
                continue
            holder = next((other for other in snapshot["containers"] if other["id"] != container["id"] and other["running"]
                           and any(peer["id"] == item["id"] and static in (peer["ip"], peer["static"]) for peer in other["networks"].values())), None)
            if holder:
                yield finding("static_ip", "critical" if container["failed"] else "info", resource=static, other=holder["name"],
                              other_kind="container", latent=not container["failed"], **place)
    for project in snapshot["projects"].values():
        model = project.get("model") or {}
        networks = model_networks(project)
        for key, item in networks.items():
            for entry in item["config"]:
                problem = ipam_problem(entry)
                if problem:
                    yield finding("ipam", "critical", resource=str(entry.get(problem) or entry["subnet"]), other=str(entry["subnet"]), other_kind="subnet",
                                  project=project["name"], network=item["name"], key=key, field=problem)
        claimed: dict[tuple[str, str], str] = {}
        for service, config in (model.get("services") or {}).items():
            for key, item in (config.get("networks") or {}).items():
                static = (item or {}).get("ipv4_address")
                if not static:
                    continue
                other = claimed.setdefault((key, static), service)
                if other != service:
                    yield finding("static_ip", "critical", resource=static, other=other, other_kind="service", project=project["name"],
                                  service=service, network=(networks.get(key) or {}).get("name", key), key=key)


def ipam_problem(entry: dict[str, Any]) -> str | None:
    try:
        network = ipaddress.ip_network(entry["subnet"], strict=True)
    except ValueError:
        return "subnet"
    try:
        if entry.get("gateway") and ipaddress.ip_address(str(entry["gateway"]).split("/", 1)[0]) not in network:
            return "gateway"
    except ValueError:
        return "gateway"
    try:
        if entry.get("ip_range") and not ipaddress.ip_network(entry["ip_range"], strict=False).subnet_of(network):
            return "ip_range"
    except (ValueError, TypeError):
        return "ip_range"
    return None


# Projects -----------------------------------------------------------------

def project_conflicts(snapshot: dict[str, Any]) -> Iterable[dict[str, Any]]:
    networks = {item["name"] for item in snapshot["networks"]}
    volumes = snapshot.get("volumes")
    owners = {item["name"]: item for item in snapshot["containers"]}
    for project in snapshot["projects"].values():
        name = project["name"]
        if project["state"] in {"missing_env", "compose_invalid"}:
            yield finding(project["state"], "warning", resource=project["detail"] or name, project=name)
        model = project.get("model") or {}
        for key, item in (model.get("networks") or {}).items():
            if (item or {}).get("external") and (item.get("name") or key) not in networks:
                yield finding("missing_network", "critical", resource=item.get("name") or key, project=name, key=key)
        for key, item in (model.get("volumes") or {}).items():
            if volumes is not None and (item or {}).get("external") and (item.get("name") or key) not in volumes:
                yield finding("missing_volume", "critical", resource=item.get("name") or key, project=name, key=key)
        for service, config in (model.get("services") or {}).items():
            wanted = config.get("container_name")
            other = owners.get(wanted) if wanted else None
            if other and (other["project"], other["service"]) != (name, service):
                yield finding("container_name", "critical", resource=wanted, other=other["project"] or other["name"], other_kind="container",
                              project=name, service=service)
            for volume in config.get("volumes") or []:
                source = volume.get("source") if isinstance(volume, dict) and volume.get("type") == "bind" else None
                if source and _missing_path(source, project["directory"]):
                    yield finding("missing_path", "warning", resource=source, project=name, service=service)


def _missing_path(source: str, directory: str) -> bool:
    """Only judge paths inside the project directory, which the panel can really see."""
    path = Path(source)
    try:
        path.relative_to(directory)
        return not path.exists()
    except (ValueError, OSError):
        return False


def missing_networks(snapshot: dict[str, Any]) -> Iterable[dict[str, Any]]:
    known = {item["id"] for item in snapshot["networks"]}
    for container in snapshot["containers"]:
        if container["running"]:
            continue
        for name, item in container["networks"].items():
            # The default bridge gets a new ID whenever Docker restarts, so a stopped container
            # always remembers an old one. Docker still starts it on the current bridge.
            if name not in BUILT_IN and item["id"] and item["id"] not in known:
                yield finding("missing_network", "critical" if container["failed"] else "info", resource=name, project=container["project"],
                              service=container["service"], container=container["name"], network=name, latent=not container["failed"])
