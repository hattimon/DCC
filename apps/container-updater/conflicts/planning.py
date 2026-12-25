"""Turn conflicts or manual edits into one reviewable plan per target.

Automatic proposals and the manual form use the same edit format, so both go
through identical validation, simulation, risk rating and diffing. Planning
never changes Docker or project files.
"""
from __future__ import annotations

import copy
import difflib
import ipaddress
import posixpath
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import settings as policy
from .allocation import move_address, pick_address, pick_port, pick_subnet
from .compose import EXTRA, file_hash, mask, model_changes, parse_override, render_override
from .detection import detect, ipam_problem, model_networks, port_users
from .inventory import compose_project, port_span
from .store import ConflictError, digest

PLAN_SECONDS = 30 * 60
CRITICAL = re.compile(r"nginx|traefik|caddy|haproxy|proxy|swag|cloudflared|zrok|ngrok|wireguard|wg-easy|tailscale|zerotier|netbird|openvpn|gluetun|vpn|"
                      r"pihole|pi-hole|adguard|unbound|bind9|dnsmasq|dcc-|portainer|dockge|vault|authelia|authentik|keycloak|sshd?\b", re.I)
ADMIN_PORTS = {22, 53, 80, 443, 2375, 2376, 3389}
FORBIDDEN_SOURCES = ("/", "/etc", "/proc", "/sys", "/dev", "/boot", "/run", "/var/run", "/var/lib/docker")
SAFE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
# Findings that a port, address or subnet change neither causes nor cures.
UNRELATED = {"missing_env", "compose_invalid", "missing_path", "missing_network", "missing_volume", "container_name"}
ALLOWED_CHANGE = re.compile(r"services\.(.+)\.(ports|volumes|environment|networks)(\.|$)|networks\.(.+)\.ipam(\.|$)|volumes(\.|$)")


# Targets ------------------------------------------------------------------

def target_of(snapshot: dict[str, Any], conflict: dict[str, Any]) -> tuple[str, str] | None:
    """What a change in the panel would affect, or ``None`` when only advice is possible."""
    if conflict["subject"] == "daemon":
        return None
    if conflict["project"]:
        project = snapshot["projects"].get(conflict["project"])
        return ("compose", conflict["project"]) if project and project["state"] == "ok" else None
    if conflict["subject"] == "network" and conflict["repairable"]:
        return "network", conflict["network"]
    return ("container", conflict["container"]) if conflict["container"] and conflict["type"] == "port" else None


def used_subnets(snapshot: dict[str, Any]) -> list[str]:
    result = [entry["subnet"] for item in snapshot["networks"] for entry in item["subnets"]]
    result += [item["cidr"] for item in snapshot["host"]["networks"]]
    for project in snapshot["projects"].values():
        result += [entry["subnet"] for item in model_networks(project).values() for entry in item["config"]
                   if ipam_problem({"subnet": entry["subnet"]}) is None]
    return result


def configured_ports(snapshot: dict[str, Any]) -> set[tuple[int, str]]:
    """Ports of every container and service, including stopped ones, so that a
    replacement does not create a conflict for later."""
    result = {(port, item["protocol"]) for container in snapshot["containers"] for item in (*container["ports"], *container["published"])
              for port in range(item["port"], min(item["end"], item["port"] + 1024) + 1)}
    for project in snapshot["projects"].values():
        for service in ((project.get("model") or {}).get("services") or {}).values():
            for item in service.get("ports") or []:
                span = port_span(item.get("published"))
                if span:
                    result.update((port, item.get("protocol") or "tcp") for port in range(span[0], min(span[1], span[0] + 1024) + 1))
    return result


def _new_subnet(old: str, statics: list[str], snapshot: dict[str, Any], settings: dict[str, Any], taken: list[str]) -> str:
    network = ipaddress.ip_network(old)
    used = [*used_subnets(snapshot), *taken]
    small = max(network.prefixlen, 24 if network.version == 4 else 64)
    for prefix in dict.fromkeys((small, network.prefixlen)):
        value = pick_subnet(prefix, settings["pools"]["subnets"], used, network.version)
        # A large network may shrink only when every static address still fits.
        if value and all(move_address(item, old, value) for item in statics if ipaddress.ip_address(item) in network):
            return value
    raise ConflictError("no_free_subnet")


def _moved_entry(entry: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    result = {"subnet": new}
    if entry.get("gateway"):
        moved = move_address(str(entry["gateway"]).split("/", 1)[0], old, new)
        if moved:
            result["gateway"] = moved
    if entry.get("ip_range"):
        span = ipaddress.ip_network(entry["ip_range"], strict=False)
        start = move_address(str(span.network_address), old, new)
        end = move_address(str(span.broadcast_address), old, new)
        if start and end:
            result["ip_range"] = f"{start}/{span.prefixlen}"
    return result


def _new_port(snapshot: dict[str, Any], settings: dict[str, Any], port: int, protocol: str, taken: set[int]) -> int:
    configured = configured_ports(snapshot)
    blocked = {*settings["reserved"]["ports"], *settings["protected"]["ports"], *taken}
    value = pick_port(port, policy.port_range(settings["pools"]["ports"]),
                      lambda item: (item, protocol) in configured or bool(port_users(snapshot, "", item, protocol)), blocked)
    if value is None:
        raise ConflictError("no_free_port")
    taken.add(value)
    return value


# Automatic proposals ------------------------------------------------------

def propose(snapshot: dict[str, Any], settings: dict[str, Any], target: tuple[str, str], conflicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Smallest edits that clear the given conflicts of one target."""
    kind, name = target
    if kind == "compose":
        return _propose_compose(snapshot, settings, snapshot["projects"][name], conflicts)
    if kind == "container":
        ports, taken = public_ports(find_container(snapshot, name)["ports"]), set()
        for conflict in conflicts:
            current = conflict["current"]
            for item in ports:
                if (item["published"], item["protocol"]) == (str(current["port"]), current["protocol"]):
                    item["published"] = str(_new_port(snapshot, settings, current["port"], item["protocol"], taken))
        return {"ports": ports}
    network = find_network(snapshot, name)
    statics = [item["static"] for container in snapshot["containers"] for key, item in container["networks"].items() if key == name and item["static"]]
    entries, taken_subnets = [], []
    for entry in network["subnets"]:
        if any(conflict["resource"] == entry["subnet"] for conflict in conflicts):
            new = _new_subnet(entry["subnet"], statics, snapshot, settings, taken_subnets)
            taken_subnets.append(new)
            entries.append(_moved_entry(entry, entry["subnet"], new))
        else:
            entries.append({key: value for key, value in entry.items() if value})
    return {"config": entries}


def service_addresses(project: dict[str, Any], key: str) -> dict[str, str]:
    return {service: str(item["ipv4_address"]) for service, config in project["model"]["services"].items()
            for network, item in (config.get("networks") or {}).items() if network == key and (item or {}).get("ipv4_address")}


def _propose_compose(snapshot: dict[str, Any], settings: dict[str, Any], project: dict[str, Any], conflicts: list[dict[str, Any]]) -> dict[str, Any]:
    networks: dict[str, Any] = {}
    services: dict[str, Any] = {}
    taken: list[str] = []
    ports_taken: set[int] = set()
    owned = model_networks(project)
    for conflict in sorted(conflicts, key=lambda item: not item["type"].startswith("subnet")):
        key = conflict["key"]
        if conflict["type"].startswith("subnet") and key in owned:
            statics = service_addresses(project, key)
            entries = networks.get(key) or compose_subnets(snapshot, project, key)
            for index, entry in enumerate(entries):
                if entry["subnet"] != conflict["resource"]:
                    continue
                new = _new_subnet(entry["subnet"], list(statics.values()), snapshot, settings, taken)
                taken.append(new)
                entries[index] = _moved_entry(entry, entry["subnet"], new)
                for service, address in statics.items():
                    moved = move_address(address, entry["subnet"], new)
                    if moved:
                        services.setdefault(service, {}).setdefault("addresses", {})[key] = moved
            networks[key] = entries
        elif conflict["type"] == "port":
            current = conflict["current"]
            edit = services.setdefault(conflict["service"], {})
            ports = edit.setdefault("ports", public_ports(project["model"]["services"][conflict["service"]].get("ports")))
            item = next((item for item in ports if (item["published"], item["protocol"], item["host_ip"])
                         == (str(current["port"]), current["protocol"], current["ip"])), None)
            if item:
                item["published"] = str(_new_port(snapshot, settings, current["port"], item["protocol"], ports_taken))
        elif conflict["type"] == "static_ip" and key in owned:
            entries = networks.get(key) or compose_subnets(snapshot, project, key)
            subnet = next((entry["subnet"] for entry in entries if ":" not in entry["subnet"]), None)
            if not subnet:
                continue
            used = [value for container in snapshot["containers"] for name, item in container["networks"].items()
                    if name == owned[key]["name"] for value in (item["ip"], item["static"])]
            used += service_addresses(project, key).values()
            used += [item["addresses"][key] for item in services.values() if key in item.get("addresses", {})]
            used += [str(entry.get("gateway") or "").split("/", 1)[0] for entry in entries]
            value = pick_address(subnet, used)
            if value is None:
                raise ConflictError("no_free_address")
            services.setdefault(conflict["service"], {}).setdefault("addresses", {})[key] = value
    return {"networks": networks, "services": services}


# Current values -----------------------------------------------------------

def find_container(snapshot: dict[str, Any], name: str) -> dict[str, Any]:
    item = next((item for item in snapshot["containers"] if item["name"] == name), None)
    if item is None:
        raise ConflictError("target_missing", name=name)
    return item


def find_network(snapshot: dict[str, Any], name: str) -> dict[str, Any]:
    found = [item for item in snapshot["networks"] if item["name"] == name]
    if len(found) != 1:  # Docker allows several networks with one name.
        raise ConflictError("target_missing", name=name)
    return found[0]


def public_ports(items: Any) -> list[dict[str, str]]:
    result = []
    for item in items or []:
        published = item.get("published")
        if published is None and "port" in item:
            published = str(item["port"]) if item["port"] == item["end"] else f"{item['port']}-{item['end']}"
        result.append({"host_ip": str(item.get("host_ip") or item.get("ip") or ""), "published": str(published or ""),
                       "target": str(item.get("target") or ""), "protocol": str(item.get("protocol") or "tcp")})
    return result


def compose_subnets(snapshot: dict[str, Any], project: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Explicit IPAM settings, or the subnet Docker assigned by itself."""
    item = model_networks(project).get(key)
    if item is None:
        return []
    if item["config"]:
        return [{name: str(entry[name]) for name in ("subnet", "gateway", "ip_range") if entry.get(name)} for entry in item["config"]]
    record = next((network for network in snapshot["networks"] if network["name"] == item["name"]), None)
    return [{"subnet": entry["subnet"]} for entry in (record or {}).get("subnets", [])]


def current_values(snapshot: dict[str, Any], target: tuple[str, str]) -> dict[str, Any]:
    """Everything the manual form can show. Secret values are masked."""
    kind, name = target
    if kind == "container":
        item = find_container(snapshot, name)
        return {"ports": public_ports(item["ports"]), "container": name, "image": item["image"], "running": item["running"]}
    if kind == "network":
        item = find_network(snapshot, name)
        return {"config": [{k: v for k, v in entry.items() if v} for entry in item["subnets"]], "driver": item["driver"],
                "attached": [c["name"] for c in snapshot["containers"] if name in c["networks"]]}
    project = snapshot["projects"].get(name)
    if not project or project["state"] != "ok":
        raise ConflictError("project_unreachable", name=name)
    services = {}
    for service, config in project["model"]["services"].items():
        members = members_of(snapshot, name, service)
        services[service] = {
            "container": members[0]["name"] if members else "", "running": any(item["running"] for item in members),
            "image": str(config.get("image") or ""), "ports": public_ports(config.get("ports")),
            "volumes": [{"type": str(v.get("type") or ""), "source": str(v.get("source") or ""), "target": str(v.get("target") or ""),
                         "read_only": bool(v.get("read_only"))} for v in config.get("volumes") or []],
            "environment": {key: mask(key, "" if value is None else value) for key, value in (config.get("environment") or {}).items()},
            "addresses": {key: str((item or {}).get("ipv4_address") or "") for key, item in (config.get("networks") or {}).items()},
        }
    return {"networks": {key: {"name": item["name"], "driver": item["driver"], "config": compose_subnets(snapshot, project, key)}
                         for key, item in model_networks(project).items()}, "services": services,
            "files": project["files"], "managed": project["managed"], "writable": project["writable"]}


def members_of(snapshot: dict[str, Any], project: str, service: str | None = None) -> list[dict[str, Any]]:
    return [item for item in snapshot["containers"]
            if item["project"] == project and not item["oneoff"] and (service is None or item["service"] == service)]


# Validation of edits ------------------------------------------------------

def _clean_ports(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list) or len(items) > 200:
        raise ConflictError("edit_invalid", field="ports")
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ConflictError("edit_invalid", field="ports")
        published, target = str(item.get("published") or "").strip(), str(item.get("target") or "").strip()
        host_ip, protocol = str(item.get("host_ip") or "").strip().strip("[]"), str(item.get("protocol") or "tcp").strip().lower()
        if (published and port_span(published) is None) or port_span(target) is None or protocol not in {"tcp", "udp", "sctp"}:
            raise ConflictError("port_invalid", value=(published or target)[:20])
        if host_ip:
            try:
                ipaddress.ip_address(host_ip)
            except ValueError:
                raise ConflictError("address_invalid", value=host_ip[:60]) from None
        result.append({"host_ip": host_ip, "published": published, "target": target, "protocol": protocol})
    return result


def _clean_config(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list) or not 1 <= len(items) <= 8:
        raise ConflictError("edit_invalid", field="subnet")
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ConflictError("edit_invalid", field="subnet")
        entry = {key: str(item[key]).strip() for key in ("subnet", "gateway", "ip_range") if str(item.get(key) or "").strip()}
        problem = ipam_problem(entry) if "subnet" in entry else "subnet"
        if problem:
            raise ConflictError(problem + "_invalid", value=entry.get(problem, "")[:60])
        network = ipaddress.ip_network(entry["subnet"])
        if (network.version == 4 and not 8 <= network.prefixlen <= 29) or network.is_loopback or network.is_multicast or network.is_link_local:
            raise ConflictError("subnet_invalid", value=entry["subnet"])
        result.append(entry)
    return result


def _clean_volumes(items: Any, current: list[dict[str, Any]], directory: str) -> list[dict[str, Any]]:
    if not isinstance(items, list) or len(items) > 100:
        raise ConflictError("edit_invalid", field="volumes")
    existing = {str(item.get("target")): item for item in current}
    known = {str(item.get("source")) for item in current}
    result, targets = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ConflictError("edit_invalid", field="volumes")
        kind, source, target = (str(item.get(key) or "").strip() for key in ("type", "source", "target"))
        if kind not in {"volume", "bind", "tmpfs"} or not target.startswith("/") or target in targets or any(ord(c) < 32 for c in source + target):
            raise ConflictError("volume_invalid", value=target[:120])
        targets.add(target)
        if kind == "volume" and source and not SAFE_NAME.fullmatch(source):
            raise ConflictError("volume_invalid", value=source[:120])
        if kind == "bind" and source not in known:
            if source.startswith("./"):
                source = posixpath.join(Path(directory).as_posix(), source[2:])
            normal = posixpath.normpath(source)
            if (not source.startswith("/") or ".." in source.split("/") or normal in FORBIDDEN_SOURCES
                    or normal.startswith(tuple(path + "/" for path in FORBIDDEN_SOURCES[1:]))):
                raise ConflictError("path_forbidden", value=source[:200])
        before = existing.get(target) or {}
        entry = copy.deepcopy(before) if before.get("type") == kind else {}
        entry.update(type=kind, target=target)
        entry.pop("read_only", None)
        if source:
            entry["source"] = source
        if item.get("read_only") is True:
            entry["read_only"] = True
        result.append(entry)
    return result


def _ports_with_details(new: list[dict[str, str]], old: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep port options that the form does not show, such as names and modes."""
    pool, result = list(old), []
    for item in new:
        source = next((entry for entry in pool if str(entry.get("target")) == item["target"] and (entry.get("protocol") or "tcp") == item["protocol"]), None)
        if source is not None:
            pool.remove(source)
        entry = {key: value for key, value in (source or {}).items() if key not in {"host_ip", "published", "target", "protocol"}}
        entry.update(target=int(item["target"]) if item["target"].isdigit() else item["target"], protocol=item["protocol"])
        if item["published"]:
            entry["published"] = item["published"]
        if item["host_ip"]:
            entry["host_ip"] = item["host_ip"]
        result.append(entry)
    return result


# Plans --------------------------------------------------------------------

class Planner:
    def __init__(self, service: Any, snapshot: dict[str, Any], settings: dict[str, Any], *, own: set[str] = frozenset(),
                 trusted: set[str] = frozenset(), runner=None, binary=None) -> None:
        self.service, self.snapshot, self.settings = service, snapshot, settings
        self.own, self.trusted, self.runner, self.binary = own, trusted, runner, binary

    def build(self, target: tuple[str, str], edits: Any, conflicts: list[dict[str, Any]], *, manual: bool) -> dict[str, Any]:
        if not isinstance(edits, dict):
            raise ConflictError("edit_invalid", field="changes")
        result = getattr(self, "_" + target[0])(target[1], edits)
        if not result["changes"]:
            raise ConflictError("no_changes")
        affected, notes = result["affected"], result["notes"]
        self._protection(affected, result)
        self._simulate(target, result, affected)
        risk, reasons = self._risk(affected, result)
        now = time.time()
        return {
            "id": uuid.uuid4().hex, "created": now, "expires": now + PLAN_SECONDS, "target": list(target), "manual": manual,
            # A manual edit may leave other conflicts of the same project open.
            "conflicts": [item["id"] for item in conflicts if item["id"] not in result["remaining"]], "changes": result["changes"], "diff": result["diff"], "details": result["details"],
            "risk": risk, "reasons": reasons, "blockers": unique(notes["blockers"]), "warnings": unique(notes["warnings"]),
            "impact": {"recreate": [item["name"] for item in affected if result["recreate"]],
                       "reconnect": [item["name"] for item in ([] if result["recreate"] else affected) + result["foreign"]],
                       "networks": result["networks"], "start": [item["name"] for item in affected if item["failed"]],
                       "unaffected": len(self.snapshot["containers"]) - len(affected) - len(result["foreign"])},
            "verified": self.snapshot["host"]["probe"] == "ok",
            "payload": {**result["payload"], "edits": edits, "affected": [item["id"] for item in affected], "foreign": [item["id"] for item in result["foreign"]]},
            "state_hash": target_hash(self.snapshot, target),
        }

    @staticmethod
    def _result(**values: Any) -> dict[str, Any]:
        return {"affected": [], "changes": [], "details": [], "diff": "", "networks": [], "foreign": [], "recreate": True, "moved": [],
                "addresses": False, "sensitive": False, "payload": {}, "notes": {"blockers": [], "warnings": []}, **values}

    def _attached(self, name: str) -> list[dict[str, Any]]:
        return [item for item in self.snapshot["containers"] if name in item["networks"]]

    # One standalone container: only its host ports change.
    def _container(self, name: str, edits: dict[str, Any]) -> dict[str, Any]:
        container = find_container(self.snapshot, name)
        old, new = public_ports(container["ports"]), _clean_ports(edits.get("ports"))
        if any(not item["published"] for item in new):
            raise ConflictError("port_invalid", value="")
        pairs = lambda ports: sorted((item["target"], item["protocol"]) for item in ports)
        if pairs(old) != pairs(new):
            raise ConflictError("port_target_changed")
        result = self._result(affected=[container], payload={"ports": new, "previous": old})
        result["changes"], result["moved"] = port_changes(name, old, new)
        result["diff"] = text_diff(name, {"ports": [port_text(item) for item in old]}, {"ports": [port_text(item) for item in new]})
        raw = self.service.client.containers.get(container["id"])
        everyone = self.service.client.containers.list(all=True, ignore_removed=True)
        if self.service.update_blocker(raw, everyone):
            result["notes"]["blockers"].append(note("container_unsupported", name=name))
        elif self.service.automatic_dependency_blocker(raw, everyone):
            result["notes"]["blockers"].append(note("container_dependents", name=name))
        self._images([container], result)
        return result

    # One user-created network: recreate it and reconnect the same containers.
    def _network(self, name: str, edits: dict[str, Any]) -> dict[str, Any]:
        network = find_network(self.snapshot, name)
        old = [{k: v for k, v in entry.items() if v} for entry in network["subnets"]]
        new, attached = _clean_config(edits.get("config")), self._attached(name)
        result = self._result(affected=attached, recreate=False, networks=[name], payload={"config": new, "previous": old, "network": network["id"]})
        blockers = result["notes"]["blockers"]
        if network["driver"] not in {"bridge", "macvlan", "ipvlan"} or name in {"bridge", "host", "none"}:
            blockers.append(note("network_unsupported", name=name))
        if old != new:
            result["changes"].append(change("subnet", network=name, before=config_text(old), after=config_text(new)))
        addresses = {}
        for item in attached:
            static = item["networks"][name]["static"]
            moved = relocate(static, old, new) if static else ""
            if static and moved is None:
                blockers.append(note("address_unmovable", name=item["name"], value=static))
            elif static and moved != static:
                addresses[item["id"]], result["addresses"] = moved, True
                result["changes"].append(change("address", container=item["name"], network=name, before=static, after=moved))
        result["payload"]["addresses"] = addresses
        result["diff"] = text_diff(name, {"ipam": old}, {"ipam": new})
        return result

    def _compose(self, name: str, edits: dict[str, Any]) -> dict[str, Any]:
        project = self.snapshot["projects"].get(name)
        if not project or project["state"] != "ok":
            raise ConflictError("project_unreachable", name=name)
        model, owned = project["model"], model_networks(project)
        previous = parse_override(Path(project["managed"]))
        state, result = copy.deepcopy(previous), self._result()
        wanted_networks, wanted_services = edits.get("networks") or {}, edits.get("services") or {}
        if (not isinstance(wanted_networks, dict) or not isinstance(wanted_services, dict)
                or set(wanted_networks) - set(owned) or set(wanted_services) - set(model["services"])):
            raise ConflictError("edit_invalid", field="name")
        changed_networks, changed_services = set(), set()
        for key, value in wanted_networks.items():
            old, new = compose_subnets(self.snapshot, project, key), _clean_config(value.get("config") if isinstance(value, dict) else value)
            if old == new:
                continue
            state["networks"][key] = new
            changed_networks.add(key)
            result["changes"].append(change("subnet", network=owned[key]["name"], before=config_text(old), after=config_text(new)))
            result["networks"].append(owned[key]["name"])
        for service, value in wanted_services.items():
            if not isinstance(value, dict):
                raise ConflictError("edit_invalid", field=service)
            self._service_edits(service, value, state, project, owned, result, changed_services)
        if not result["changes"]:
            return result
        for key in changed_networks:
            # A static address must follow its network, also when a manual edit forgot it.
            for service, address in service_addresses(project, key).items():
                wanted = state["services"].get(service, {}).get("addresses", {}).get(key, {}).get("ipv4_address", address)
                if not any(ipaddress.ip_address(wanted) in ipaddress.ip_network(entry["subnet"]) for entry in state["networks"][key]):
                    result["notes"]["blockers"].append(note("address_outside", name=service, value=wanted))
        content = render_override(state).encode()
        compose = compose_project(self.service, project, self.runner, self.binary)
        with tempfile.TemporaryDirectory(prefix="dcc-conflict-") as folder:
            path = Path(folder) / EXTRA
            path.write_bytes(content)
            candidate = compose.model([item for item in compose.files if str(item) != project["managed"]] + [path])
        result["details"] = model_changes(model, candidate)
        for item in result["details"]:
            if not ALLOWED_CHANGE.match(item["path"]):
                raise ConflictError("compose_unexpected", name=name, detail=item["path"][:120])
        affected = dependents(model, changed_services | {service for service, config in model["services"].items()
                                                         if set(config.get("networks") or {}) & changed_networks})
        result["affected"] = [item for item in members_of(self.snapshot, name) if item["service"] in affected]
        ids = {item["id"] for item in result["affected"]}
        moves = {owned[key]["name"]: {"old": compose_subnets(self.snapshot, project, key), "new": state["networks"][key]} for key in changed_networks}
        for network, move in moves.items():
            for item in self._attached(network):
                if item["id"] in ids:
                    continue
                static = item["networks"][network]["static"]
                if static and relocate(static, move["old"], move["new"]) is None:
                    result["notes"]["blockers"].append(note("address_unmovable", name=item["name"], value=static))
                if item not in result["foreign"]:
                    result["foreign"].append(item)
        result["payload"] = {"state": state, "previous": previous, "before": file_hash(Path(project["managed"])),
                             "directory": project["directory"], "files": project["files"], "managed": project["managed"],
                             "services": sorted({item["service"] for item in result["affected"]}), "network_changes": moves, "model": digest(candidate)}
        result["candidate"] = candidate
        result["diff"] = override_diff(Path(project["managed"]).name, previous, state)
        self._compose_checks(name, project, compose, result, affected)
        return result

    def _service_edits(self, service: str, value: dict[str, Any], state: dict[str, Any], project: dict[str, Any],
                       owned: dict[str, Any], result: dict[str, Any], changed: set[str]) -> None:
        config, changes = project["model"]["services"][service], result["changes"]
        target = state["services"].setdefault(service, {})
        members = members_of(self.snapshot, project["name"], service)
        label = {"service": service, "container": members[0]["name"] if members else ""}
        count = len(changes)
        if "ports" in value:
            old, new = public_ports(config.get("ports")), _clean_ports(value["ports"])
            if old != new:
                target["ports"] = _ports_with_details(new, config.get("ports") or [])
                items, moved = port_changes(label["container"], old, new, service)
                changes += items
                result["moved"] += moved
        if value.get("addresses"):
            attached = config.get("networks") or {}
            if not isinstance(value["addresses"], dict) or set(value["addresses"]) - (set(attached) & set(owned)):
                raise ConflictError("edit_invalid", field="addresses")
            for key, address in value["addresses"].items():
                before = str((attached.get(key) or {}).get("ipv4_address") or "")
                if str(address or "") == before:
                    continue
                try:
                    ipaddress.IPv4Address(address)
                except ValueError:
                    raise ConflictError("address_invalid", value=str(address)[:60]) from None
                target.setdefault("addresses", {})[key] = {"ipv4_address": address}
                changes.append(change("address", **label, network=owned[key]["name"], before=before, after=address))
                result["addresses"] = True
        if value.get("environment"):
            if not isinstance(value["environment"], dict) or len(value["environment"]) > 200:
                raise ConflictError("edit_invalid", field="environment")
            for key, text in value["environment"].items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,200}", str(key)) or not isinstance(text, str) or len(text) > 8000 or "\0" in text:
                    raise ConflictError("edit_invalid", field="environment")
                before = (config.get("environment") or {}).get(key)
                # An untouched masked field comes back as dots, never as a new value.
                if text == before or text == mask(key, "" if before is None else before):
                    continue
                target.setdefault("environment", {})[key] = text
                changes.append(change("environment", **label, name=key, before=mask(key, before or ""), after=mask(key, text)))
                result["sensitive"] = True
        if "volumes" in value:
            old = config.get("volumes") or []
            new = _clean_volumes(value["volumes"], old, project["directory"])
            shape = lambda items: [(v.get("type"), v.get("source"), v.get("target"), bool(v.get("read_only"))) for v in items]
            if shape(new) != shape(old):
                target["volumes"] = new
                declared = set(project["model"].get("volumes") or {})
                state["volumes"] = sorted({*state["volumes"], *(v["source"] for v in new if v["type"] == "volume" and v.get("source") and v["source"] not in declared)})
                changes.append(change("volume", **label, before="\n".join(map(volume_text, old)), after="\n".join(map(volume_text, new))))
                result["notes"]["warnings"].append(note("volume_data_stays", name=service))
                result["sensitive"] = True
        if len(changes) > count:
            changed.add(service)
        if not target:
            state["services"].pop(service)

    def _compose_checks(self, name: str, project: dict[str, Any], compose: Any, result: dict[str, Any], affected: set[str]) -> None:
        blockers, warnings = result["notes"]["blockers"], result["notes"]["warnings"]
        if not project["writable"]:
            blockers.append(note("files_readonly", name=project["directory"]))
        for service in sorted(affected):
            config, members = project["model"]["services"][service], members_of(self.snapshot, name, service)
            scale = int((config.get("deploy") or {}).get("replicas") or config.get("scale") or 1)
            if len(members) > 1 and len(members) != scale:
                blockers.append(note("replicas", name=service))
        if not project["plain"]:
            warnings.append(note("override_extra", name=Path(project["managed"]).name))
        if name in self.trusted:
            warnings.append(note("bundle_trusted", name=name))
        self._images(result["affected"], result)
        try:
            output, _warnings = compose.run(["config", "--hash", "*"], profiles=True)
            hashes = dict(line.split() for line in output.splitlines() if len(line.split()) == 2)
        except ConflictError:
            hashes = {}
        for item in result["affected"]:
            # Recreation would also apply edits somebody made but never deployed.
            if (item["config_hash"] and hashes.get(item["service"], item["config_hash"]) != item["config_hash"]
                    and project.get("newest", 0) > timestamp(item["created"])):
                warnings.append(note("config_drift", name=item["service"]))

    def _images(self, containers: list[dict[str, Any]], result: dict[str, Any]) -> None:
        for item in containers:
            try:
                current = str(self.service.client.images.get(item["image"]).id)
            except Exception:
                current = ""
            if current != item["image_id"]:
                result["notes"]["blockers"].append(note("image_drift", name=item["name"]))

    def _protection(self, affected: list[dict[str, Any]], result: dict[str, Any]) -> None:
        blockers = result["notes"]["blockers"]
        for item in (*affected, *result["foreign"]):
            if item["is_self"] or item["id"] in self.own:
                blockers.append(note("self_target", name=item["name"]))
            if item["swarm"]:
                blockers.append(note("swarm", name=item["name"]))
            if policy.protected(self.settings, names=(item["name"], item["project"], item["service"]), networks=item["networks"],
                                ports=[port["port"] for port in item["ports"]], volumes=[v["source"] for v in item["volumes"]]):
                blockers.append(note("protected", name=item["name"]))
        if policy.protected(self.settings, networks=result["networks"], ports=result["moved"]) and not any(b["code"] == "protected" for b in blockers):
            blockers.append(note("protected", name=", ".join(result["networks"]) or ", ".join(map(str, result["moved"]))))

    def _simulate(self, target: tuple[str, str], result: dict[str, Any], affected: list[dict[str, Any]]) -> None:
        """Run the real detector on the state the plan would produce."""
        before = {item["id"] for item in detect(self.snapshot)}
        names, scope = set(result["networks"]), {item["name"] for item in affected}
        services = {(item["project"], item["service"]) for item in affected if item["project"]}
        services |= {(target[1], item["service"]) for item in result["changes"] if item.get("service")}
        notes, found = result["notes"], detect(simulate(self.snapshot, target, result, affected))
        result["remaining"] = {item["id"] for item in found}
        for item in found:
            touched = (item["project"], item["service"]) in services or item["container"] in scope or item["network"] in names
            if item["type"] in UNRELATED or (item["id"] in before and (item["latent"] or not touched)):
                continue
            entry = note("still_conflicting", type=item["type"], value=item["resource"], other=item["other"])
            notes["warnings" if item["latent"] else "blockers"].append(entry)
        subnets = any(item["kind"] == "subnet" for item in result["changes"])
        if self.snapshot["host"]["probe"] != "ok" and (subnets or result["moved"]):
            notes["warnings"].append(note("host_unverified"))
        elif self.snapshot["host"]["desktop"] and subnets:
            notes["warnings"].append(note("desktop_lan"))
        reserved = set(self.settings["reserved"]["ports"])
        for item in result["changes"]:
            span = port_span(item.get("port_after"))
            if span and reserved & set(range(span[0], span[1] + 1)):
                notes["blockers"].append(note("port_reserved", value=item["port_after"]))

    def _risk(self, affected: list[dict[str, Any]], result: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        high, everyone = [], [*affected, *result["foreign"]]
        for item in everyone:
            if CRITICAL.search(" ".join((item["name"], item["image"], item["service"]))):
                high.append(note("critical_service", name=item["name"]))
        shared = result["foreign"] or ([] if result["recreate"] or len(affected) < 2 else affected)
        if shared:
            high.append(note("network_shared", name=", ".join(item["name"] for item in shared)[:200]))
        moved, own = set(result["moved"]), {item["id"] for item in affected}
        if ADMIN_PORTS & moved:
            high.append(note("admin_port", value=", ".join(map(str, sorted(ADMIN_PORTS & moved)))))
        users = [item["name"] for item in self.snapshot["containers"] if item["id"] not in own and set(item["references"]) & moved]
        if users:
            high.append(note("port_referenced", name=", ".join(users)[:200]))
        if result["addresses"]:
            high.append(note("address_changed"))
        if result["sensitive"]:
            high.append(note("data_settings"))
        high += [item for item in result["notes"]["warnings"] if item["code"] in {"bundle_trusted", "config_drift", "host_unverified"}]
        if high:
            return "HIGH", unique(high)
        running = sum(item["running"] for item in affected)
        return ("MEDIUM", [note("running_recreated", value=running)]) if running else ("LOW", [note("nothing_running")])


def dependents(model: dict[str, Any], services: set[str]) -> set[str]:
    """Add sidecars that live in another service's network namespace."""
    result = set(services)
    while True:
        more = {name for name, config in model["services"].items()
                if str(config.get("network_mode") or "").removeprefix("service:") in result} - result
        if not more:
            return result
        result |= more


def simulate(snapshot: dict[str, Any], target: tuple[str, str], result: dict[str, Any], affected: list[dict[str, Any]]) -> dict[str, Any]:
    after = {**snapshot, "host": {**snapshot["host"]}, "projects": dict(snapshot["projects"])}
    ids, names = {item["id"] for item in affected}, set(result["networks"])
    recreated = [port for item in affected if item["running"] and result["recreate"] for port in (item["published"] or item["ports"])]
    # The target's own listeners disappear while it is being recreated.
    after["host"]["sockets"] = [socket for socket in snapshot["host"]["sockets"] if not any(
        port["protocol"] == socket["protocol"] and port["port"] <= socket["port"] <= port["end"] for port in recreated)]
    if target[0] == "compose":
        after["projects"][target[1]] = {**snapshot["projects"][target[1]], "model": result["candidate"]}
        after["networks"] = [item for item in snapshot["networks"] if item["name"] not in names]
    elif target[0] == "network":
        new = [{"subnet": e["subnet"], "gateway": e.get("gateway", ""), "ip_range": e.get("ip_range", "")} for e in result["payload"]["config"]]
        after["networks"] = [{**item, "subnets": new} if item["name"] in names else item for item in snapshot["networks"]]
    containers = []
    for item in snapshot["containers"]:
        if item["id"] in ids or names & set(item["networks"]):
            item = copy.deepcopy(item)
            if target[0] == "compose":
                item["networks"] = {name: value for name, value in item["networks"].items() if name not in names}
            elif item["id"] in result["payload"].get("addresses", {}):
                value = item["networks"][target[1]]
                value["static"] = value["ip"] = result["payload"]["addresses"][item["id"]]
        if item["id"] in ids and result["recreate"]:
            item.update(running=False, failed=True, published=[])
            if target[0] == "container":
                item["ports"] = [{"ip": port["host_ip"], "port": port_span(port["published"])[0], "end": port_span(port["published"])[1],
                                  "protocol": port["protocol"], "target": port["target"]} for port in result["payload"]["ports"]]
        containers.append(item)
    after["containers"] = containers
    return after


def target_hash(snapshot: dict[str, Any], target: tuple[str, str]) -> str:
    """Everything that, when changed by somebody else, invalidates a plan."""
    kind, name = target
    containers = snapshot["containers"]
    if kind == "compose":
        project = snapshot["projects"].get(name)
        if not project:
            return ""
        paths = {*project["files"], project["managed"], str(Path(project["directory"]) / ".env")} - {""}
        names = {item["name"] for item in model_networks(project).values()}
        return digest([{path: file_hash(Path(path)) for path in paths},
                       sorted((item["id"], item["running"]) for item in members_of(snapshot, name)),
                       sorted((item["id"], network) for item in containers for network in item["networks"] if network in names),
                       sorted((item["id"], item["subnets"]) for item in snapshot["networks"] if item["name"] in names)])
    if kind == "container":
        item = next((item for item in containers if item["name"] == name), None)
        return digest([item["id"], item["running"], item["ports"], item["image_id"]]) if item else ""
    return digest([[(item["id"], item["subnets"]) for item in snapshot["networks"] if item["name"] == name],
                   sorted((item["id"], item["running"], item["networks"][name]["static"]) for item in containers if name in item["networks"])])


# Presentation helpers -----------------------------------------------------

def note(code: str, **params: Any) -> dict[str, Any]:
    return {"code": code, "params": params}


def unique(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for index, item in enumerate(notes) if item not in notes[:index]]


def change(kind: str, **values: Any) -> dict[str, Any]:
    return {"kind": kind, **{key: value for key, value in values.items() if value != "" or key in {"before", "after"}}}


def port_text(item: dict[str, str]) -> str:
    address = f"[{item['host_ip']}]" if ":" in item["host_ip"] else item["host_ip"]
    return ":".join(filter(None, (address, item["published"], item["target"]))) + "/" + item["protocol"]


def volume_text(item: dict[str, Any]) -> str:
    return f"{item.get('source') or item.get('type')}:{item.get('target')}" + (":ro" if item.get("read_only") else "")


def config_text(items: list[dict[str, Any]]) -> str:
    return ", ".join(item["subnet"] + (f" (gw {item['gateway']})" if item.get("gateway") else "")
                     + (f" (range {item['ip_range']})" if item.get("ip_range") else "") for item in items)


def port_changes(name: str, old: list[dict[str, str]], new: list[dict[str, str]], service: str = "") -> tuple[list[dict[str, Any]], list[int]]:
    """Pair ports by container port, so the reader sees 8910 -> 28910."""
    left, right = [item for item in old if item not in new], [item for item in new if item not in old]
    changes, moved = [], []
    for item in left:
        match = next((entry for entry in right if (entry["target"], entry["protocol"]) == (item["target"], item["protocol"])), None)
        if match:
            right.remove(match)
        changes.append(change("port", container=name, service=service, before=port_text(item), after=port_text(match) if match else "",
                              port_after=match["published"] if match else ""))
        span = port_span(item["published"])
        if span and (not match or match["published"] != item["published"]):
            moved += range(span[0], span[1] + 1)
    changes += [change("port", container=name, service=service, before="", after=port_text(item), port_after=item["published"]) for item in right]
    return changes, moved


def _lines(value: dict[str, list[Any]]) -> list[str]:
    result = []
    for key, items in value.items():
        result.append(f"{key}:")
        result += [f"  - {item}" if isinstance(item, str) else "  - " + ", ".join(f"{k}: {v}" for k, v in item.items()) for item in items]
    return result


def text_diff(name: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    return "\n".join(difflib.unified_diff(_lines(before), _lines(after), f"a/{name}", f"b/{name}", lineterm=""))


def override_diff(name: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    def lines(state: dict[str, Any]) -> list[str]:
        if not any(state.values()):
            return []
        shown = copy.deepcopy(state)
        for service in shown["services"].values():
            for key, value in service.get("environment", {}).items():
                service["environment"][key] = mask(key, value)
        return [line for line in render_override(shown).splitlines() if not line.startswith("#")]
    return "\n".join(difflib.unified_diff(lines(before), lines(after), f"a/{name}", f"b/{name}", lineterm=""))


def relocate(address: str, old: list[dict[str, Any]], new: list[dict[str, Any]]) -> str | None:
    value = ipaddress.ip_address(address)
    if any(value in ipaddress.ip_network(entry["subnet"]) for entry in new):
        return address
    for before, after in zip(old, new):
        if value in ipaddress.ip_network(before["subnet"]):
            return move_address(address, before["subnet"], after["subnet"])
    return None


def timestamp(value: str) -> float:
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in plan.items() if key not in {"payload", "state_hash"}}


def automation_reasons(plan: dict[str, Any], settings: dict[str, Any]) -> list[str]:
    """Why the scheduler must leave a plan to a person. Empty means allowed."""
    auto, reasons = settings["automation"], []
    if auto["mode"] not in policy.REPAIR_MODES:
        reasons.append("auto_off")
    if plan["blockers"]:
        reasons.append("auto_blocked")
    if plan["risk"] == "HIGH" or (plan["risk"] == "MEDIUM" and auto["mode"] != "repair_policy"):
        reasons.append("auto_risk")
    if not plan["verified"]:
        reasons.append("auto_unverified")
    kinds = {item["kind"] for item in plan["changes"]}
    if (("port" in kinds and not auto["allow_ports"]) or (kinds & {"subnet", "address"} and not auto["allow_networks"])
            or kinds & {"environment", "volume"}):
        reasons.append("auto_kind")
    if not policy.selected(auto, plan["target"][1], *plan["impact"]["recreate"]):
        reasons.append("auto_excluded")
    return reasons
