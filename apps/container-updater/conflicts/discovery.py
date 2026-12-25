"""Read-only discovery of the Docker host's interfaces, routes and sockets.

The panel runs in its own network namespace, so its view says nothing about the
host. A short-lived container from an image that is already present reads the
host namespace through netlink and /proc/net. It has no mounts, no capabilities,
a read-only root filesystem and an unprivileged user, and is always removed.
"""
from __future__ import annotations

import ipaddress
import json
import re
from typing import Any

PROBE_LABEL = "com.hattimon.dcc-updater.host-probe"
PROBE_TIMEOUT = 25
PROBE_REPOSITORIES = ("ghcr.io/hattimon/dcc-container-updater", "ghcr.io/hattimon/dcc-web")

# Runs inside the probe container with the standard library only.
PROBE_SCRIPT = r'''
import ipaddress, json, socket, struct
def dump(kind, family, body):
    out = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as s:
        s.settimeout(5)
        s.send(struct.pack("=IHHII", 16 + len(body), kind, 0x301, 1, 0) + body)
        while True:
            data = s.recv(1 << 18)
            while len(data) >= 16:
                size, kind_, _f, _s, _p = struct.unpack("=IHHII", data[:16])
                if kind_ == 3 or size < 16:
                    return out
                if kind_ == 2:
                    raise OSError("netlink")
                out.append(data[16:size])
                data = data[(size + 3) & ~3:]
def attrs(data):
    out = {}
    while len(data) >= 4:
        size, kind = struct.unpack("=HH", data[:4])
        if size < 4:
            break
        out[kind & 0x3fff] = data[4:size]
        data = data[(size + 3) & ~3:]
    return out
def name(index):
    try:
        return socket.if_indextoname(index)
    except OSError:
        return "if%d" % index
result = {"addresses": [], "routes": [], "sockets": [], "errors": []}
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        for item in dump(22, family, struct.pack("=BBBBI", family, 0, 0, 0, 0)):
            fam, prefix, _fl, _sc, index = struct.unpack("=BBBBI", item[:8])
            a = attrs(item[8:])
            raw = a.get(2) or a.get(1)
            if fam == family and raw:
                result["addresses"].append([name(index), "%s/%d" % (ipaddress.ip_address(raw), prefix)])
        for item in dump(26, family, struct.pack("=BBBBBBBBI", family, 0, 0, 0, 0, 0, 0, 0, 0)):
            fam, prefix, _src, _tos, table, _pr, _sc, kind, _fl = struct.unpack("=BBBBBBBBI", item[:12])
            a = attrs(item[12:])
            if fam != family or kind != 1 or 4 not in a:
                continue
            raw = a.get(1) or bytes(4 if family == socket.AF_INET else 16)
            result["routes"].append([name(struct.unpack("=I", a[4])[0]), "%s/%d" % (ipaddress.ip_address(raw), prefix), 5 in a])
    except OSError as exc:
        result["errors"].append("netlink-%d:%s" % (family, type(exc).__name__))
for proto, path in (("tcp", "tcp"), ("tcp", "tcp6"), ("udp", "udp"), ("udp", "udp6")):
    try:
        with open("/proc/net/" + path) as stream:
            next(stream)
            for line in stream:
                parts = line.split()
                if parts[3] != ("0A" if proto == "tcp" else "07"):
                    continue
                address, port = parts[1].split(":")
                raw = b"".join(struct.pack("=I", int(address[i:i + 8], 16)) for i in range(0, len(address), 8))
                ip = ipaddress.ip_address(raw)
                if ip.version == 6 and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
                entry = [proto, str(ip), int(port, 16)]
                if entry[2] and entry not in result["sockets"]:
                    result["sockets"].append(entry)
    except (OSError, StopIteration, ValueError, IndexError) as exc:
        result["errors"].append(path + ":" + type(exc).__name__)
print("DCC-PROBE " + json.dumps(result))
'''

VPN = re.compile(r"^(wg|tun|tap|tailscale|zt|ppp|utun|nordlynx|proton|ham|ipsec|vti|xfrm|nebula|netbird|wt\d|cscotun|gpd)", re.I)
VIRTUAL = re.compile(r"^(virbr|lxcbr|lxdbr|lxc|incusbr|vmnet|vboxnet|cni|flannel|podman|cilium|kube|vnet|dummy|ifb|services)", re.I)
DOCKER = re.compile(r"^(docker0$|docker_gwbridge$|br-[0-9a-f]{12}$|veth)")


def interface_kind(name: str, bridges: set[str] | frozenset[str] = frozenset()) -> str:
    if name == "lo":
        return "loopback"
    if name in bridges or DOCKER.match(name):
        return "docker"
    if VPN.match(name):
        return "vpn"
    return "virtual" if VIRTUAL.match(name) else "lan"


def relevant_network(value: str) -> str | None:
    """Return a comparable CIDR, or None for default, local and multicast routes."""
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return None
    # /0 and the /1 pairs used by full-tunnel VPNs are default routes: Docker's
    # more specific subnet wins, so they never identify a colliding LAN.
    if network.prefixlen <= (1 if network.version == 4 else 3):
        return None
    if network.is_loopback or network.is_multicast or network.is_link_local:
        return None
    if network == ipaddress.ip_network("255.255.255.255/32"):
        return None
    return str(network)


def probe_image(containers: list[Any]) -> str | None:
    """Pick the local DCC image. Never pull anything to run diagnostics."""
    ranked = []
    for container in containers:
        config = container.attrs.get("Config") or {}
        labels = config.get("Labels") or {}
        image = str(config.get("Image") or "")
        repository = image.split("@", 1)[0]
        if ":" in repository.rsplit("/", 1)[-1]:
            repository = repository.rsplit(":", 1)[0]
        rank = 0 if labels.get("com.hattimon.dcc-updater") == "true" else (
            PROBE_REPOSITORIES.index(repository) + 1 if repository in PROBE_REPOSITORIES else
            len(PROBE_REPOSITORIES) + 1 if labels.get("io.dcc.web.remote-maintenance") == "1" else None)
        if rank is None or not container.attrs.get("Image"):
            continue
        running = (container.attrs.get("State") or {}).get("Status") == "running"
        ranked.append((not running, rank, str(container.attrs["Image"])))
    return min(ranked)[2] if ranked else None


def probe_host(client: Any, image: str) -> dict[str, Any]:
    """Run the probe and return its parsed output. Raises when it is unavailable."""
    options = dict(
        entrypoint=["python"], command=["-c", PROBE_SCRIPT], network_mode="host", read_only=True,
        cap_drop=["ALL"], security_opt=["no-new-privileges"], user="65534:65534", mem_limit="96m",
        pids_limit=32, labels={PROBE_LABEL: "true"}, detach=True, healthcheck={"test": ["NONE"]},
    )
    container = client.containers.create(image, **options)
    try:
        container.start()
        status = container.wait(timeout=PROBE_TIMEOUT)
        output = container.logs(stdout=True, stderr=False)
        text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        line = next((item for item in text.splitlines() if item.startswith("DCC-PROBE ")), "")
        if not line or (status or {}).get("StatusCode") != 0:
            raise RuntimeError("Host probe returned no data")
        return parse_probe(json.loads(line[len("DCC-PROBE "):]))
    finally:
        container.remove(force=True, v=True)


def parse_probe(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the bounded probe output before it reaches the detector."""
    result: dict[str, Any] = {"addresses": [], "routes": [], "sockets": [], "errors": [str(e)[:80] for e in data.get("errors", [])[:8]]}
    for name, cidr in data.get("addresses", [])[:2000]:
        ipaddress.ip_interface(cidr)
        result["addresses"].append({"interface": str(name)[:32], "cidr": str(cidr)})
    for name, cidr, gateway in data.get("routes", [])[:5000]:
        ipaddress.ip_network(cidr, strict=False)
        result["routes"].append({"interface": str(name)[:32], "cidr": str(cidr), "gateway": bool(gateway)})
    for protocol, address, port in data.get("sockets", [])[:20000]:
        if protocol in {"tcp", "udp"} and 0 < int(port) < 65536:
            result["sockets"].append({"protocol": protocol, "ip": str(ipaddress.ip_address(address)), "port": int(port)})
    if not result["routes"] and not result["addresses"]:
        raise RuntimeError("Host probe returned no interfaces")
    return result
