"""In-memory Docker engine and Compose CLI for conflict tests.

Compose files are written as JSON, which is valid YAML. The fake CLI merges the
DCC override from its embedded state, so tests exercise real files, real plans
and the real executor without Docker.
"""
import copy
import ipaddress
import itertools
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from conflicts.compose import MARK
from conflicts.store import digest
from updater import UpdateService

LAN = [("192.168.50.10/24", "eth0")]


def probe(addresses=LAN, sockets=(), routes=()):
    """Host data as returned by ``discovery.parse_probe``."""
    def run(_client, _image):
        return {"addresses": [{"cidr": c, "interface": i} for c, i in addresses], "routes": [{"cidr": c, "interface": i} for c, i in routes],
                "sockets": [{"protocol": p, "ip": ip, "port": port} for p, ip, port in sockets], "errors": []}
    return run


class Network:
    def __init__(self, engine, name, config, labels=None, driver="bridge", **extra):
        self.engine, self.name, self.id = engine, name, f"{next(engine.ids):064x}"
        self.attrs = {"Id": self.id, "Name": name, "Driver": driver, "Labels": labels or {}, "Options": {}, "Scope": "local", "Created": f"2026-01-{next(engine.ids) % 28 + 1:02d}",
                      "IPAM": {"Driver": "default", "Config": config}, "Internal": False, "Attachable": False, "EnableIPv6": False, "Containers": {}, **extra}

    def reload(self):
        self.attrs["Containers"] = {c.id: {} for c in self.engine.items if c.running and c.networks.get(self.name, {}).get("NetworkID") == self.id}

    def remove(self):
        self.reload()
        if self.attrs["Containers"]:
            raise RuntimeError("network has active endpoints")
        self.engine.log.append(("network.remove", self.name))
        self.engine.networks_.remove(self)

    def disconnect(self, container, force=False):
        item = self.engine.find(getattr(container, "name", container))
        if self.name not in item.networks:
            raise RuntimeError("container is not connected to network")
        del item.networks[self.name]

    def connect(self, container, aliases=None, ipv4_address=None):
        item = self.engine.find(getattr(container, "name", container))
        subnet = self.attrs["IPAM"]["Config"][0]["Subnet"]
        if ipv4_address and ipaddress.ip_address(ipv4_address) not in ipaddress.ip_network(subnet):
            raise RuntimeError("no configured subnet contains the address")
        item.networks[self.name] = endpoint(self, ipv4_address or "", aliases or [])


def endpoint(network, static="", aliases=()):
    return {"NetworkID": network.id, "IPAddress": static, "Aliases": list(aliases), "IPAMConfig": {"IPv4Address": static} if static else None}


class Container:
    def __init__(self, engine, name, image="app:1", ports=None, running=True, labels=None, networks=None, error="", env=(), mode="bridge", health=None, mounts=()):
        self.engine, self.name, self.id = engine, name, f"{next(engine.ids):064x}"
        self.image_name, self.ports, self.labels, self.networks = image, ports or {}, labels or {}, networks or {}
        self.running, self.error, self.env, self.mode, self.health, self.mounts = running, error, list(env), mode, health, list(mounts)
        self.status = "running" if running else "created" if error else "exited"

    @property
    def attrs(self):
        state = {"Status": self.status, "Running": self.running, "Error": self.error}
        if self.health:
            state["Health"] = {"Status": self.health}
        return {"Id": self.id, "Image": self.engine.image_ids[self.image_name] if self.image_name in self.engine.image_ids else "sha256:" + "0" * 64,
                "Created": "2026-06-01T10:00:00Z", "State": state, "RestartCount": 0, "Mounts": self.mounts,
                "Config": {"Image": self.image_name, "Labels": self.labels, "Env": self.env, "Healthcheck": {"Test": ["CMD", "true"]} if self.health else None},
                "HostConfig": {"NetworkMode": self.mode, "PortBindings": self.ports, "RestartPolicy": {"Name": "no"}},
                "NetworkSettings": {"Networks": self.networks, "Ports": self.ports if self.running else {}}}

    def reload(self):
        self.engine.find(self.name)

    def bindings(self):
        return {(e["HostPort"], target.split("/")[1]) for target, entries in self.ports.items() for e in entries}

    def start(self):
        self.engine.log.append(("start", self.name))
        for other in self.engine.items:
            if other is not self and other.running and other.bindings() & self.bindings():
                self.status, self.error = "created", "Bind failed: port is already allocated"
                raise RuntimeError(self.error)
        self.running, self.status, self.error = True, "running", ""
        if self.name in self.engine.crash:
            self.running, self.status = False, "exited"

    def stop(self, timeout=None):
        self.engine.log.append(("stop", self.name))
        self.running, self.status = False, "exited"

    def remove(self, force=False, v=False):
        assert v is False
        self.engine.log.append(("remove", self.name))
        self.engine.items.remove(self)

    def rename(self, name):
        self.name = name


class Engine:
    """The subset of docker.DockerClient that the conflict package uses."""

    def __init__(self):
        self.ids, self.items, self.networks_, self.log, self.crash = itertools.count(0xabc000), [], [], [], set()
        self.image_ids = {"app:1": "sha256:" + "a" * 64, "ghcr.io/hattimon/dcc-container-updater:latest": "sha256:" + "d" * 64}
        self.volume_names, self.desktop, self.closed = ["data"], False, 0
        self.containers = SimpleNamespace(list=self._containers, get=self.find)
        self.networks = SimpleNamespace(list=lambda names=None: [n for n in self.networks_ if not names or n.name in names], create=self._network)
        self.images = SimpleNamespace(get=lambda name: SimpleNamespace(id=self.image_ids[name]))
        self.volumes = SimpleNamespace(list=lambda: [SimpleNamespace(name=name) for name in self.volume_names])
        self.add("dcc-container-updater", image="ghcr.io/hattimon/dcc-container-updater:latest", labels={"com.hattimon.dcc-updater": "true"})

    def info(self):
        return {"Name": "testhost", "OperatingSystem": "Docker Desktop" if self.desktop else "Debian"}

    def close(self):
        self.closed += 1

    def add(self, name, **values):
        self.items.append(Container(self, name, **values))
        return self.items[-1]

    def network(self, name, subnet, **values):
        self.networks_.append(Network(self, name, [{"Subnet": subnet}], **values))
        return self.networks_[-1]

    def _network(self, name, driver, ipam, labels=None, **_options):
        self.log.append(("network.create", name))
        self.networks_.append(Network(self, name, copy.deepcopy(ipam["Config"]), labels, driver))
        return self.networks_[-1]

    def _containers(self, all=False, ignore_removed=False, filters=None):
        label = (filters or {}).get("label", "")
        key, _, value = label.partition("=")
        return [item for item in self.items if not label or item.labels.get(key) == value]

    def find(self, name):
        for item in self.items:
            if name in (item.name, item.id):
                return item
        raise RuntimeError("No such container: " + str(name))


class Service:
    """UpdateService as seen by the conflict package."""
    _path_is_under = staticmethod(UpdateService._path_is_under)
    automatic_dependency_blocker = staticmethod(UpdateService.automatic_dependency_blocker)
    compose_bin = "docker-compose"

    def __init__(self, engine, root):
        self.client, self.compose_roots, self.fail_update = engine, (str(root),), False

    def update_blocker(self, container, _all):
        return "custom network" if set(container.networks) - {"bridge"} else None

    def update_one(self, container, image, instructions, *, _image_already_pulled, _expected_image_id):
        assert _image_already_pulled and container.attrs["Image"] == _expected_image_id
        if self.fail_update:
            raise RuntimeError("replacement failed")
        engine = self.client
        engine.items.remove(container)
        fresh = engine.add(container.name, image=image, ports=instructions["host_config"]["PortBindings"], running=False, labels=instructions["config"]["labels"], env=container.env)
        engine.log.append(("recreate", container.name))
        if container.running:
            fresh.start()


class Compose:
    """``docker-compose`` replacement working on JSON project files."""

    def __init__(self, engine):
        self.engine, self.commands, self.fail_up, self.on_up, self.missing = engine, [], 0, None, ""

    def __call__(self, command, **_options):
        self.commands.append(command)
        files = [Path(command[i + 1]) for i, value in enumerate(command) if value == "--file"]
        project = command[command.index("--project-name") + 1]
        rest = [value for index, value in enumerate(command) if index > max(i for i, v in enumerate(command) if v == "--file") + 1]
        done = lambda out="", err="", code=0: subprocess.CompletedProcess(command, code, out, err)
        if self.missing:
            return done("{}", f'level=warning msg="The \\"{self.missing}\\" variable is not set. Defaulting to a blank string."')
        try:
            model = self.model(project, files)
        except ValueError:
            return done(err="yaml: invalid", code=1)
        if rest[:1] == ["config"]:
            return done("\n".join(f"{name} {digest(item)}" for name, item in model["services"].items()) if "--hash" in rest else json.dumps(model))
        if rest[0] == "stop":
            for item in self.engine.items:
                if item.running and item.labels.get("com.docker.compose.project") == project and item.labels.get("com.docker.compose.service") in rest[1:]:
                    item.stop()
            return done()
        assert rest[0] == "up" and "--no-deps" in rest and "--force-recreate" in rest and rest[rest.index("--pull") + 1] == "never", rest
        if self.on_up:
            self.on_up()
        if self.fail_up:
            self.fail_up -= 1
            return done(err="driver failed", code=1)
        services = [value for value in rest if value in model["services"]]
        try:
            self.up(project, files, model, services, start="--no-start" not in rest)
        except RuntimeError as exc:
            return done(err=str(exc), code=1)
        return done()

    @staticmethod
    def model(project, files):
        base = {"name": project, "services": {}, "networks": {}, "volumes": {}}
        for path in files:
            text = path.read_text(encoding="utf-8")
            line = next((line for line in text.splitlines() if line.startswith(MARK)), None)
            if line is None:
                data = json.loads(text)
                for key in ("services", "networks", "volumes"):
                    base[key].update(copy.deepcopy(data.get(key) or {}))
                continue
            state = json.loads(line[len(MARK):])
            for key, config in state["networks"].items():
                base["networks"][key].setdefault("ipam", {})["config"] = config
            for name, item in state["services"].items():
                service = base["services"][name]
                for key in ("ports", "volumes"):
                    if key in item:
                        service[key] = item[key]
                service.setdefault("environment", {}).update(item.get("environment", {}))
                for network, value in item.get("addresses", {}).items():
                    service["networks"][network] = {**(service["networks"].get(network) or {}), **value}
            base["volumes"].update({name: {} for name in state["volumes"]})
        for key, item in base["networks"].items():
            item.setdefault("name", f"{project}_{key}")
        return base

    def up(self, project, files, model, services, start=True):
        for name in services:
            config, networks = model["services"][name], {}
            for key, value in (config.get("networks") or {}).items():
                item = model["networks"][key]
                network = next((n for n in self.engine.networks_ if n.name == item["name"]), None)
                if network is None:
                    subnet = (item.get("ipam") or {}).get("config") or [{"subnet": "172.31.0.0/16"}]
                    network = self.engine.network(item["name"], subnet[0]["subnet"], labels={"com.docker.compose.project": project, "com.docker.compose.network": key})
                networks[item["name"]] = endpoint(network, (value or {}).get("ipv4_address", ""), [name])
            old = [c for c in self.engine.items if c.labels.get("com.docker.compose.project") == project and c.labels.get("com.docker.compose.service") == name]
            self.engine.items = [c for c in self.engine.items if c not in old]
            ports = {}
            for port in config.get("ports") or []:
                ports.setdefault(f"{port['target']}/{port.get('protocol', 'tcp')}", []).append({"HostIp": port.get("host_ip", ""), "HostPort": str(port["published"])})
            item = self.engine.add(f"{project}-{name}-1", image=config["image"], ports=ports, running=False, networks=networks, mode=config.get("network_mode", f"{project}_default"), labels={
                "com.docker.compose.project": project, "com.docker.compose.service": name, "com.docker.compose.project.config_files": ",".join(map(str, files)),
                "com.docker.compose.project.working_dir": str(files[0].parent), "com.docker.compose.config-hash": digest(config)})
            self.engine.log.append(("up", item.name))
            if start:
                item.start()


def project(root, compose, name, services, networks=None, volumes=None, *, start=True):
    """Write a project and bring it up, tolerating refused starts like Docker does."""
    folder = Path(root) / name
    folder.mkdir()
    path = folder / "docker-compose.yml"
    data = {"services": {key: {"image": "app:1", **({} if "network_mode" in value else {"networks": {"default": None}}), **value} for key, value in services.items()},
            "networks": networks if networks is not None else {"default": {}}, "volumes": volumes or {}}
    path.write_text(json.dumps(data), encoding="utf-8")
    model = compose.model(name, [path])
    for service in services:
        try:
            compose.up(name, [path], model, [service], start=start)
        except RuntimeError:
            pass
    compose.engine.log.clear()
    return folder


def port(published, target=80, protocol="tcp", host_ip=""):
    return {"mode": "ingress", "target": target, "published": str(published), "protocol": protocol, **({"host_ip": host_ip} if host_ip else {})}


def binding(published, target=80, protocol="tcp", host_ip=""):
    return {f"{target}/{protocol}": [{"HostIp": host_ip, "HostPort": str(published)}]}
