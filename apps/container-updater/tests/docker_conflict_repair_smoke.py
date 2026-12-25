"""Conflict repair against a real engine; started by docker_conflict_repair.sh."""
import json
import os
import subprocess
import sys

import docker

from conflicts import ConflictManager
from updater import UpdateService

client = docker.from_env(timeout=180)
manager = ConflictManager("/data", lambda: UpdateService(docker.from_env(timeout=180), catalog_loader=lambda: []), health_seconds=30)


def container(name):
    return client.containers.get(name)


def ports(name):
    return {(port, item["HostPort"]) for port, items in (container(name).attrs["NetworkSettings"]["Ports"] or {}).items() for item in items or ()}


def network(name):
    return client.networks.list(names=[name])[0].attrs["IPAM"]["Config"][0]["Subnet"]


def conflicts():
    manager.scan()
    return {(item["type"], item["application"]): item for item in manager.overview()["conflicts"] if item["status"] not in {"RESOLVED", "IGNORED"} and not item["latent"]}


def repair(conflict):
    planned = manager.plan([conflict["id"]])
    assert not planned["failed"], planned
    plan = planned["plans"][0]
    assert not plan["blockers"], plan["blockers"]
    result = manager.execute([{"plan": plan["id"], "confirm": True, "typed": plan["target"][1]}])["operations"][0]
    print(plan["target"], plan["risk"], result["state"], result.get("error"), flush=True)
    return result


def crash():
    from conflicts import execution
    real = execution.Executor._remove_network

    def die(self, *args):
        real(self, *args)
        print("Process ends after the network was removed", flush=True)
        os._exit(9)
    execution.Executor._remove_network = die
    repair(conflicts()["subnet_lan", "crash"])


def recover():
    assert manager.needs_recovery()
    manager.recover()
    record = manager.history()["operations"][0]
    assert record["state"] == "ROLLED_BACK", record
    assert network("crash_default") == "192.168.70.0/24"
    assert all(container(f"crash-{name}-1").status == "running" for name in ("app", "db"))
    assert not os.path.exists("/srv/crash/compose.override.yaml")
    assert repair(conflicts()["subnet_lan", "crash"])["state"] == "RESOLVED"


def main_repairs():
    bystander = container("bystander").id, container("bystander").attrs["State"]["StartedAt"]
    single_volume = container("single").attrs["Mounts"][0]["Name"]
    found = conflicts()
    assert manager.overview()["last_scan"]["host"]["probe"] == "ok"
    assert set(found) == {("subnet_lan", "lan"), ("subnet_lan", "fragile"), ("subnet_lan", "crash"), ("subnet_vpn", "vpn-side"),
                          ("port", "tcp"), ("port", "udp"), ("port", "single")}, set(found)

    # The low-risk batch starts applications that are down and leaves running ones alone.
    worker = container("lan-worker-1").id
    batch = manager.repair_safe()
    assert {item["target"][1]: item["state"] for item in batch["operations"]} == {"tcp": "RESOLVED", "udp": "RESOLVED", "single": "RESOLVED"}, batch
    assert container("lan-worker-1").id == worker
    chosen = {port for name in ("tcp-app-1", "single") for _target, port in ports(name)}
    assert len(chosen) == 2 and "8910" not in chosen, chosen
    assert {port for port, _host in ports("udp-app-1")} == {"53/udp"}

    assert repair(found["subnet_lan", "lan"])["state"] == "RESOLVED"
    assert network("lan_default") == "10.200.0.0/24"
    web = container("lan-web-1")
    assert web.attrs["NetworkSettings"]["Networks"]["lan_default"]["IPAddress"] == "10.200.0.20"
    assert web.exec_run(["cat", "/data/marker"]).output == b"kept\n"
    assert "API_TOKEN=abc$def" in web.attrs["Config"]["Env"]
    assert container("lan-sidecar-1").attrs["HostConfig"]["NetworkMode"] == "container:" + web.id

    member = container("member").id
    assert repair(found["subnet_vpn", "vpn-side"])["state"] == "RESOLVED"
    joined = container("member").attrs["NetworkSettings"]["Networks"]["vpn-side"]
    assert container("member").id == member and joined["IPAddress"].endswith(".9") and "member-alias" in joined["Aliases"], joined

    failed = repair(found["subnet_lan", "fragile"])
    assert failed["state"] == "ROLLED_BACK" and failed["error"]["code"] == "health_failed", failed
    assert network("fragile_default") == "192.168.60.0/24" and container("fragile-app-1").status == "running"
    assert not os.path.exists("/srv/fragile/compose.override.yaml")

    operation = next(item for item in manager.history()["operations"] if item["target"][1] == "lan")
    assert manager.rollback(operation["id"])["operations"][0]["ok"]
    assert network("lan_default") == "192.168.50.0/24" and container("lan-web-1").exec_run(["cat", "/data/marker"]).output == b"kept\n"
    assert repair(conflicts()["subnet_lan", "lan"])["state"] == "RESOLVED"
    # A standalone container that was down returns to its reported conflict.
    operation = next(item for item in manager.history()["operations"] if item["target"][1] == "single")
    assert manager.rollback(operation["id"])["operations"][0]["ok"]
    assert container("single").status != "running"
    assert repair(conflicts()["port", "single"])["state"] == "RESOLVED"
    assert container("single").attrs["Mounts"][0]["Name"] == single_volume
    assert bystander == (container("bystander").id, container("bystander").attrs["State"]["StartedAt"])
    print("PASS repairs, automatic rollback and manual rollback", flush=True)


def update():
    """Repaired values must survive a normal image update."""
    before = {name: ports(name) for name in ("tcp-app-1", "single")}
    service = UpdateService(client, catalog_loader=lambda: [])
    for name in ("tcp-app-1", "single"):
        result = service.update_selected([container(name).id])[0]
        assert result["ok"], result
        assert container(name).image.labels["version"] == "2", name
    # The Updater leaves projects with several services to a whole-project update.
    subprocess.run(["docker-compose", "up", "-d", "--pull", "always"], cwd="/srv/lan", check=True, capture_output=True)
    assert container("lan-worker-1").image.labels["version"] == "2"
    assert container("lan-web-1").exec_run(["cat", "/data/marker"]).output == b"kept\n"
    assert before == {name: ports(name) for name in before}
    assert network("lan_default") == "10.200.0.0/24" and "lan_default" in container("lan-worker-1").attrs["NetworkSettings"]["Networks"]
    left = conflicts()
    assert set(left) == {("subnet_lan", "fragile")}, set(left)
    # The project also works without DCC, from its own folder.
    shown = json.loads(subprocess.check_output(["docker-compose", "config", "--format", "json"], cwd="/srv/lan"))
    assert shown["networks"]["default"]["ipam"]["config"][0]["subnet"] == "10.200.0.0/24"
    print("PASS repaired values survive image updates", flush=True)


{"repair": main_repairs, "crash": crash, "recover": recover, "update": update}[sys.argv[1]]()
