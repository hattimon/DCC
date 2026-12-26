"""Conflict detection, planning, repair, rollback and scheduling."""
import copy
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from conflict_fixtures import Compose, Engine, Service, binding, port, probe, project
from conflicts import ConflictError, ConflictManager
from conflicts import settings as policy
from conflicts.allocation import addresses_overlap, move_address, pick_address, pick_port, pick_subnet
from conflicts.compose import STANDARD, locate_override, mask, parse_override, render_override
from conflicts.discovery import interface_kind, probe_host, probe_image, relevant_network
from conflicts.execution import PORT_LABEL, Executor
from conflicts.manager import ConflictApi
from conflicts.texts import TEXTS, message
from updater import UpdateService


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "projects"
        self.root.mkdir()
        self.data = Path(folder.name) / "data"
        self.engine, self.events = Engine(), []
        self.compose, self.service, self.probe = Compose(self.engine), Service(self.engine, self.root), probe()
        self.manager = self.restart()

    def restart(self):
        """A new manager on the same data is a restarted panel."""
        self.manager = ConflictManager(self.data, lambda: self.service, emit=lambda **event: self.events.append(event), runner=self.compose, binary=["docker-compose"],
                                       probe=lambda *args: self.probe(*args), health_seconds=0, sleep=lambda _s: None)
        self.clock = 0.0

        def clock():
            self.clock += 3
            return self.clock
        create = self.manager._executor
        self.manager._executor = lambda *args: self._with_clock(create(*args), clock)
        return self.manager

    @staticmethod
    def _with_clock(executor, clock):
        executor.clock, executor.health_seconds = clock, 60
        return executor

    def project(self, name, services, networks=None, **options):
        return project(self.root, self.compose, name, services, networks, **options)

    def scan(self):
        self.manager.scan()
        return self.active()

    def active(self):
        return [item for item in self.manager.store.conflicts() if item["status"] not in {"RESOLVED", "IGNORED"}]

    def only(self, kind=None):
        found = [item for item in self.scan() if kind is None or item["type"] == kind]
        self.assertEqual(len(found), 1, [(i["type"], i["application"], i["resource"]) for i in found])
        return found[0]

    def plan(self, conflict=None):
        result = self.manager.plan([(conflict or self.only())["id"]])
        self.assertEqual(result["failed"], [])
        return result["plans"][0]

    def execute(self, plan):
        return self.manager.execute([{"plan": plan["id"], "confirm": True, "typed": plan["target"][1]}])["operations"][0]

    def settings(self, **changes):
        value = self.manager.settings
        for key, item in changes.items():
            value[key] = {**value[key], **item} if isinstance(value[key], dict) else item
        return self.manager.save_settings(value)

    def codes(self, items):
        return [item["code"] for item in items]


class AllocationTests(unittest.TestCase):
    def test_subnet_avoids_everything_in_use(self):
        used = ["10.200.0.0/24", "10.200.1.0/25", "192.168.0.0/24"]
        self.assertEqual(pick_subnet(24, ["10.0.0.0/8"], used), "10.200.2.0/24")
        self.assertEqual(pick_subnet(24, ["192.168.0.0/23"], used), "192.168.1.0/24")
        self.assertIsNone(pick_subnet(24, ["192.168.0.0/24"], used))
        self.assertIsNone(pick_subnet(24, ["10.0.0.0/8"], ["0.0.0.0/1", "0.0.0.0/0"]))

    def test_port_is_predictable_and_skips_busy_and_reserved(self):
        self.assertEqual(pick_port(8910, (20000, 29999), lambda _p: False), 28910)
        self.assertEqual(pick_port(8910, (20000, 29999), lambda p: p == 28910, [28911]), 28912)
        self.assertIsNone(pick_port(80, (20000, 20010), lambda _p: True))

    def test_listening_addresses(self):
        self.assertTrue(addresses_overlap("", "127.0.0.1"))
        self.assertTrue(addresses_overlap("0.0.0.0", "192.168.1.5"))
        self.assertFalse(addresses_overlap("127.0.0.1", "192.168.1.5"))
        self.assertFalse(addresses_overlap("::", "0.0.0.0"))
        self.assertTrue(addresses_overlap("127.0.0.1", "::", dual_stack=True))

    def test_static_address_keeps_its_host_part(self):
        self.assertEqual(move_address("192.168.50.20", "192.168.50.0/24", "10.200.0.0/24"), "10.200.0.20")
        self.assertIsNone(move_address("172.18.9.4", "172.18.0.0/16", "10.200.0.0/24"))
        self.assertEqual(pick_address("10.0.0.0/24", ["10.0.0.10"]), "10.0.0.11")

    def test_interfaces_and_routes(self):
        self.assertEqual([interface_kind(name) for name in ("eth0", "wlan0", "wg0", "tailscale0", "docker0", "br-0123456789ab", "lo", "virbr0")],
                         ["lan", "lan", "vpn", "vpn", "docker", "docker", "loopback", "virtual"])
        self.assertEqual(relevant_network("192.168.1.7/24"), "192.168.1.0/24")
        for value in ("0.0.0.0/0", "0.0.0.0/1", "127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "fe80::/64"):
            self.assertIsNone(relevant_network(value), value)


class DetectionTests(Case):
    def test_lan_overlap_uses_the_real_host_network(self):
        self.project("web", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        conflict = self.only("subnet_lan")
        self.assertEqual((conflict["severity"], conflict["target"], conflict["other"], conflict["host"]), ("critical", ["compose", "web"], "192.168.50.0/24", "testhost"))
        self.probe = probe([("172.20.5.1/24", "enp3s0")])  # Another host: the same project is fine there.
        self.assertEqual(self.scan(), [])

    def test_vpn_overlap_by_address_and_route(self):
        self.engine.network("custom", "10.66.0.0/24")
        self.probe = probe([("192.168.50.10/24", "eth0")], routes=[("10.66.0.0/16", "wg0")])
        self.assertEqual(self.only()["type"], "subnet_vpn")

    def test_ipv6_overlap(self):
        self.engine.network("six", "fd00:50::/64")
        self.probe = probe([("fd00:50::5/64", "eth0")])
        self.assertEqual(self.only()["type"], "subnet_lan")

    def test_macvlan_on_the_lan_is_intended(self):
        self.engine.network("iot", "192.168.50.0/24", driver="macvlan")
        self.assertEqual(self.scan(), [])

    def test_two_docker_networks_make_one_conflict(self):
        self.engine.network("first", "172.30.0.0/16")
        self.engine.network("second", "172.30.5.0/24")
        self.assertEqual(self.only()["type"], "subnet_docker")

    def test_own_port_is_not_a_conflict(self):
        self.project("web", {"app": {"ports": [port(8910)]}})
        self.probe = probe(sockets=[("tcp", "0.0.0.0", 8910), ("tcp", "::", 8910)])  # docker-proxy
        self.assertEqual(self.scan(), [])

    def test_tcp_conflict_between_containers(self):
        self.engine.add("holder", ports=binding(8910))
        self.project("web", {"app": {"ports": [port(8910)]}})
        conflict = self.only()
        self.assertEqual((conflict["type"], conflict["severity"], conflict["other"], conflict["other_kind"]), ("port", "critical", "holder", "container"))

    def test_udp_and_tcp_on_one_number_are_separate(self):
        self.engine.add("dns-tcp", ports=binding(5353))
        self.project("dns", {"app": {"ports": [port(5353, protocol="udp")]}})
        self.assertEqual(self.scan(), [])
        self.probe = probe(sockets=[("udp", "0.0.0.0", 6000)])
        self.engine.add("game", ports=binding(6000, protocol="udp"), running=False, error="address already in use")
        self.assertEqual((self.only()["resource"], self.only()["other_kind"]), ("6000/udp", "host"))

    def test_different_listening_addresses_can_share_a_port(self):
        self.engine.add("local", ports=binding(8080, host_ip="127.0.0.1"))
        self.engine.add("lan", ports=binding(8080, host_ip="192.168.50.10"), running=False, error="port is already allocated")
        self.assertEqual(self.scan(), [])

    def test_stopped_container_is_only_a_hint(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("old", ports=binding(8910), running=False)
        conflict = self.only()
        self.assertTrue(conflict["latent"])
        self.assertEqual(conflict["severity"], "info")
        self.assertEqual(self.events, [])
        self.assertEqual(self.manager.repair_safe()["operations"], [])
        self.assertEqual(self.plan(conflict)["changes"][0]["after"], "28910:80/tcp")  # Only on request.

    def test_same_port_twice_in_one_project(self):
        self.project("web", {"one": {"ports": [port(9000)]}, "two": {"ports": [port(9000)]}})
        self.assertEqual((self.only()["service"], self.only()["severity"]), ("two", "critical"))

    def test_static_address_duplicate(self):
        networks = {"default": {"ipam": {"config": [{"subnet": "10.9.0.0/24"}]}}}
        self.project("web", {"one": {"networks": {"default": {"ipv4_address": "10.9.0.5"}}}, "two": {"networks": {"default": {"ipv4_address": "10.9.0.5"}}}}, networks)
        self.assertEqual((self.only()["type"], self.only()["service"]), ("static_ip", "two"))

    def test_shared_project_network_is_not_a_conflict(self):
        self.project("web", {"one": {}, "two": {}, "three": {}})
        self.assertEqual(self.scan(), [])

    def test_bad_gateway_external_resources_names_and_paths(self):
        self.engine.add("taken")
        folder = self.project("web", {"app": {"container_name": "taken", "networks": {"default": None, "proxy": None}, "volumes": [{"type": "bind", "source": str(self.root / "web" / "missing"), "target": "/x"}]}},
                              {"default": {"ipam": {"config": [{"subnet": "10.9.0.0/24", "gateway": "10.8.0.1"}]}}, "proxy": {"external": True, "name": "proxy"}},
                              volumes={"db": {"external": True, "name": "old-db"}})
        self.engine.networks_ = [n for n in self.engine.networks_ if n.name != "proxy"]
        types = {item["type"] for item in self.scan()}
        self.assertLessEqual({"ipam", "container_name", "missing_network", "missing_volume", "missing_path"}, types)
        self.assertTrue(folder.exists())

    def test_default_bridge_of_a_stopped_container_is_not_missing(self):
        """Docker gives its default bridge a new ID on every start and finds it by name."""
        old = lambda: {"NetworkID": "f" * 64, "IPAddress": "", "Aliases": [], "IPAMConfig": None}
        self.engine.add("job", running=False, networks={"bridge": old()})
        self.engine.add("failed", running=False, error="other reason", networks={"bridge": old()})
        self.assertEqual(self.scan(), [])
        self.engine.add("copy", running=False, networks={"removed_default": old()}, mode="removed_default")
        self.assertEqual((self.only()["type"], self.only()["resource"], self.only()["latent"]), ("missing_network", "removed_default", True))
        self.assertEqual(self.only()["advice"], "advice_network_removed")

    def test_false_alarms_of_version_1_2_0_disappear_with_the_next_scan(self):
        self.engine.add("job", running=False, networks={"bridge": {"NetworkID": "f" * 64, "IPAddress": "", "Aliases": [], "IPAMConfig": None}})
        with mock.patch("conflicts.detection.BUILT_IN", set()):
            self.assertEqual(self.only()["resource"], "bridge")
        self.assertEqual((self.scan(), self.manager.store.conflicts()[0]["status"]), ([], "RESOLVED"))
        self.assertEqual(self.events, [])

    def test_stopped_containers_are_counted_apart_from_active_conflicts(self):
        self.engine.add("live", ports=binding(8910))
        self.engine.add("old-copy", ports=binding(8910), running=False)
        self.assertTrue(self.only()["latent"])
        counters = self.manager.overview()["counters"]
        self.assertEqual((counters["total"], counters["critical"], counters["auto"], counters["stopped"]), (0, 0, 0, 1))
        self.engine.add("wanted", ports=binding(8910), running=False, error="port is already allocated")
        self.scan()
        counters = self.manager.overview()["counters"]
        self.assertEqual((counters["total"], counters["critical"], counters["stopped"]), (1, 1, 1))

    def test_missing_variable_and_unreachable_project_are_explained(self):
        self.project("web", {"app": {}})
        self.compose.missing = "DB_PASSWORD"
        self.assertEqual((self.only()["type"], self.only()["resource"]), ("missing_env", "DB_PASSWORD"))
        self.compose.missing = ""
        self.service.compose_roots = ("/nowhere",)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.manager.overview()["last_scan"]["projects"][0]["state"], "unreachable")

    def test_reserved_subnet_works_without_host_access(self):
        self.engine.desktop, self.probe = True, probe([])
        self.engine.network("app", "192.168.0.0/24")
        self.assertEqual(self.scan(), [])
        self.settings(reserved={"subnets": ["192.168.0.0/24"], "ports": []})
        self.assertEqual(self.only()["type"], "subnet_host")

    def test_failed_probe_does_not_resolve_host_conflicts(self):
        self.engine.network("app", "192.168.50.0/24")
        first = self.only()
        self.probe = mock.Mock(side_effect=RuntimeError("no permission"))
        self.assertEqual(self.only()["id"], first["id"])
        self.assertEqual(self.manager.overview()["last_scan"]["host"]["probe"], "unavailable")

    def test_registry_deduplicates_and_survives_recreation(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        first = self.only()
        self.engine.items[-1].remove()
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        second = self.only()
        self.assertEqual((first["id"], first["first_seen"]), (second["id"], second["first_seen"]))
        self.assertGreaterEqual(second["last_seen"], first["last_seen"])


class ProbeTests(unittest.TestCase):
    def test_probe_container_is_read_only_and_always_removed(self):
        container = mock.Mock()
        container.wait.return_value = {"StatusCode": 1}
        container.logs.return_value = b""
        client = mock.Mock()
        client.containers.create.return_value = container
        with self.assertRaises(Exception):
            probe_host(client, "local-image")
        options = client.containers.create.call_args.kwargs
        self.assertEqual((options["network_mode"], options["read_only"], options["cap_drop"]), ("host", True, ["ALL"]))
        self.assertFalse(options.get("privileged"))
        self.assertFalse(options.get("volumes") or options.get("mounts"))
        container.remove.assert_called_once()
        client.images.pull.assert_not_called()

    def test_probe_uses_only_dcc_images_including_local_builds(self):
        def container(image, labels, digest):
            return mock.Mock(attrs={"Image": digest, "State": {"Status": "running"}, "Config": {"Image": image, "Labels": labels}})
        other = container("nginx:1", {}, "sha256:1")
        local_web = container("dcc-web:local-0.4.1", {"io.dcc.web.remote-maintenance": "1"}, "sha256:2")
        updater = container("dcc:qa", {"com.hattimon.dcc-updater": "true"}, "sha256:3")
        self.assertIsNone(probe_image([other]))
        self.assertEqual(probe_image([other, local_web]), "sha256:2")
        self.assertEqual(probe_image([local_web, updater]), "sha256:3")


class PlanTests(Case):
    def test_port_plan_changes_only_the_host_port(self):
        self.engine.add("holder", ports=binding(8910))
        self.project("web", {"app": {"ports": [port(8910, 80, host_ip="192.168.50.10"), port(9443, 443)]}, "db": {}})
        plan = self.plan()
        self.assertEqual([(c["kind"], c["before"], c["after"]) for c in plan["changes"]], [("port", "192.168.50.10:8910:80/tcp", "192.168.50.10:28910:80/tcp")])
        self.assertEqual((plan["risk"], plan["impact"]["recreate"], plan["blockers"]), ("LOW", ["web-app-1"], []))
        self.assertIn('+      - {"host_ip": "192.168.50.10"', plan["diff"])
        self.assertNotIn("payload", plan)
        self.assertFalse((self.root / "web" / STANDARD).exists(), "Planning must not write project files")

    def test_subnet_plan_moves_static_addresses_and_gateway(self):
        self.project("web", {"app": {"networks": {"default": {"ipv4_address": "192.168.50.20"}}}, "db": {}, "side": {"network_mode": "service:app"}, "alone": {"networks": {"other": None}}},
                     {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24", "gateway": "192.168.50.1"}]}}, "other": {"ipam": {"config": [{"subnet": "10.77.0.0/24"}]}}})
        plan = self.plan()
        self.assertEqual([c["after"] for c in plan["changes"]], ["10.200.0.0/24 (gw 10.200.0.1)", "10.200.0.20"])
        self.assertEqual(plan["impact"]["recreate"], ["web-app-1", "web-db-1", "web-side-1"])
        self.assertEqual(plan["risk"], "HIGH")  # A static address changes.

    def test_automatic_subnet_without_static_addresses_is_medium(self):
        self.project("web", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        self.assertEqual(self.plan()["risk"], "MEDIUM")

    def test_reserved_ports_and_stopped_containers_are_avoided(self):
        self.settings(reserved={"subnets": [], "ports": [28910]})
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("sleeping", ports=binding(28911), running=False)
        self.probe = probe(sockets=[("tcp", "0.0.0.0", 28912)])
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        conflict = next(item for item in self.scan() if item["container"] == "app")
        self.assertEqual(self.plan(conflict)["changes"][0]["after"], "28913:80/tcp")

    def test_proxy_shared_network_and_references_need_approval(self):
        self.project("web", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        network = next(n for n in self.engine.networks_ if n.name == "web_default")
        self.engine.add("traefik", networks={"web_default": {"NetworkID": network.id, "IPAddress": "192.168.50.9", "Aliases": [], "IPAMConfig": None}})
        plan = self.plan()
        self.assertEqual(plan["risk"], "HIGH")
        self.assertLessEqual({"network_shared", "critical_service"}, set(self.codes(plan["reasons"])))
        self.assertEqual(plan["impact"]["reconnect"], ["traefik"])

    def test_port_used_in_other_settings_is_high_risk(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("homepage", env=["URL=http://192.168.50.10:8910/api"])
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        plan = self.plan()
        self.assertIn("port_referenced", self.codes(plan["reasons"]))

    def test_protected_application_is_refused_even_manually(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        self.settings(protected={"applications": ["ap*"], "networks": [], "ports": [], "volumes": []})
        plan = self.plan()
        self.assertIn("protected", self.codes(plan["blockers"]))
        with self.assertRaises(ConflictError) as error:
            self.execute(plan)
        self.assertEqual(error.exception.code, "plan_blocked")

    def test_panel_itself_and_changed_image_are_refused(self):
        self.engine.add("holder", ports=binding(8788))
        panel = self.engine.items[0]
        panel.ports, panel.running, panel.status, panel.error = binding(8788), False, "created", "port is already allocated"
        self.assertIn("self_target", self.codes(self.plan()["blockers"]))
        panel.ports = {}
        self.engine.add("app", ports=binding(8788), running=False, error="port is already allocated").image_name = "app:1"
        conflict = self.only()
        self.engine.images.get = lambda _name: mock.Mock(id="sha256:" + "f" * 64)
        self.assertIn("image_drift", self.codes(self.plan(conflict)["blockers"]))

    def test_read_only_project_folder_blocks_with_advice(self):
        self.engine.add("holder", ports=binding(8910))
        self.project("web", {"app": {"ports": [port(8910)]}})
        with mock.patch("conflicts.inventory.os.access", return_value=False):
            conflict = self.only()
            plan = self.plan(conflict)
        self.assertEqual(conflict["advice"], "advice_readonly")
        self.assertIn("files_readonly", self.codes(plan["blockers"]))

    def test_default_bridge_gives_advice_only(self):
        self.engine.network("bridge", "192.168.50.0/24")
        conflict = self.only()
        self.assertEqual((conflict["target"], conflict["auto"], conflict["advice"]), (None, False, "advice_daemon"))
        with self.assertRaises(ConflictError):
            self.manager.plan([conflict["id"]])


class ManualTests(Case):
    def setUp(self):
        super().setUp()
        self.engine.add("holder", ports=binding(8910))
        self.folder = self.project("web", {"app": {"ports": [port(8910)], "environment": {"API_TOKEN": "secret", "MODE": "prod"}, "volumes": [{"type": "volume", "source": "db", "target": "/data"}]}},
                                   {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}}, volumes={"db": {}})
        self.scan()

    def validate(self, services=None, networks=None):
        return self.manager.validate(["compose", "web"], {"services": services or {}, "networks": networks or {}})

    def refused(self, code, *args, **kwargs):
        with self.assertRaises(ConflictError) as error:
            self.validate(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_form_masks_secrets_and_offers_a_proposal(self):
        form = self.manager.form(next(i["id"] for i in self.active() if i["type"] == "port"))
        self.assertEqual(form["proposed"]["services"]["app"]["ports"][0]["published"], "28910")
        self.assertNotIn("secret", json.dumps(form))
        self.assertEqual(form["current"]["services"]["app"]["environment"]["MODE"], "prod")

    def test_live_validation_refuses_confirmed_conflicts(self):
        free = {"app": {"ports": [{"host_ip": "", "published": "8911", "target": "80", "protocol": "tcp"}]}}
        good = {"default": {"config": [{"subnet": "10.50.0.0/24", "gateway": "10.50.0.1"}]}}
        self.assertEqual(self.validate(free, good)["blockers"], [])
        taken = {"app": {"ports": [{"host_ip": "", "published": "8910", "target": "80", "protocol": "udp"}, {"host_ip": "", "published": "8910", "target": "81", "protocol": "tcp"}]}}
        self.assertIn("still_conflicting", self.codes(self.validate(taken, good)["blockers"]))
        self.assertIn("still_conflicting", self.codes(self.validate(free, {"default": {"config": [{"subnet": "192.168.50.128/25"}]}})["blockers"]))

    def test_invalid_values(self):
        self.refused("subnet_invalid", networks={"default": {"config": [{"subnet": "10.0.0.5/24"}]}})
        self.refused("gateway_invalid", networks={"default": {"config": [{"subnet": "10.0.0.0/24", "gateway": "10.0.1.1"}]}})
        self.refused("port_invalid", {"app": {"ports": [{"published": "70000", "target": "80"}]}})
        self.refused("address_invalid", {"app": {"ports": [{"host_ip": "nope", "published": "81", "target": "80"}]}})
        self.refused("edit_invalid", {"ghost": {"ports": []}})
        self.refused("path_forbidden", {"app": {"volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/sock"}]}})
        self.refused("no_changes", {"app": {"environment": {"API_TOKEN": mask("API_TOKEN", "secret")}}})

    def test_environment_and_volume_edits_are_high_risk_and_masked(self):
        plan = self.validate({"app": {"environment": {"API_TOKEN": "brand-new"}, "volumes": [{"type": "bind", "source": "/srv/files", "target": "/data"}]}})
        self.assertEqual(plan["risk"], "HIGH")
        self.assertNotIn("brand-new", json.dumps(plan))
        self.assertIn("volume_data_stays", self.codes(plan["warnings"]))

    def test_manual_plan_is_applied(self):
        plan = self.manager.plan_manual(["compose", "web"], {"services": {"app": {"ports": [{"published": "8912", "target": "80"}]}}, "networks": {"default": {"config": [{"subnet": "10.50.0.0/24"}]}}})["plans"][0]
        self.assertEqual(self.execute(plan)["state"], "RESOLVED")
        self.assertEqual(self.active(), [])
        self.assertIn(("8912", "tcp"), self.engine.find("web-app-1").bindings())


class RepairTests(Case):
    def broken_port(self):
        self.engine.add("holder", ports=binding(8910))
        self.folder = self.project("web", {"app": {"ports": [port(8910)]}, "db": {}})
        return self.engine.find("web-db-1").id

    def broken_lan(self, **services):
        self.folder = self.project("web", services or {"app": {}, "db": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})

    def snapshot_files(self):
        return {path.name: path.read_bytes() for path in self.folder.iterdir()}

    def test_automatic_port_repair_recreates_one_service(self):
        database, original = self.broken_port(), None
        original = (self.folder / "docker-compose.yml").read_bytes()
        result = self.execute(self.plan())
        self.assertEqual(result["state"], "RESOLVED", result)
        self.assertTrue(self.engine.find("web-app-1").running)
        self.assertEqual(self.engine.find("web-app-1").bindings(), {("28910", "tcp")})
        self.assertEqual(self.engine.find("web-db-1").id, database, "Unrelated services stay untouched")
        self.assertEqual((self.folder / "docker-compose.yml").read_bytes(), original)
        self.assertEqual(self.manager.store.conflicts()[0]["status"], "RESOLVED")
        self.assertEqual(self.manager.overview()["counters"]["total"], 0)

    def test_automatic_subnet_repair(self):
        self.broken_lan()
        holder = self.engine.add("unrelated").id
        self.assertEqual(self.execute(self.plan())["state"], "RESOLVED")
        network = next(n for n in self.engine.networks_ if n.name == "web_default")
        self.assertEqual(network.attrs["IPAM"]["Config"][0]["Subnet"], "10.200.0.0/24")
        self.assertEqual(self.engine.find("unrelated").id, holder)
        self.assertNotIn(("stop", "unrelated"), self.engine.log)

    def test_stopped_service_stays_stopped(self):
        self.broken_lan()
        self.engine.find("web-db-1").stop()
        self.assertEqual(self.execute(self.plan())["state"], "RESOLVED")
        self.assertFalse(self.engine.find("web-db-1").running)
        self.assertTrue(self.engine.find("web-app-1").running)

    def test_many_conflicts_of_one_project_need_one_recreation(self):
        self.engine.add("holder", ports=binding(8910))
        self.folder = self.project("web", {"app": {"ports": [port(8910)]}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        conflicts = self.scan()
        self.assertEqual(len(conflicts), 2)
        plan = self.plan(conflicts[0])
        self.assertEqual(len(plan["conflicts"]), 2)
        self.assertEqual(self.execute(plan)["state"], "RESOLVED")
        self.assertEqual([entry for entry in self.engine.log if entry[0] == "up"], [("up", "web-app-1")])
        self.assertEqual(self.active(), [])

    def test_standalone_container_and_label_that_keeps_the_port(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        self.assertEqual(self.execute(self.plan())["state"], "RESOLVED")
        app = self.engine.find("app")
        self.assertTrue(app.running)
        self.assertEqual((app.bindings(), app.labels[PORT_LABEL]), ({("28910", "tcp")}, "1"))
        instructions = {"host_config": {"PortBindings": binding(8910), "Memory": 5}, "config": {"ports": ["80/tcp"], "user": "1"}}
        self.assertEqual(UpdateService._keep_repaired_ports(app, instructions), {"host_config": {"Memory": 5}, "config": {"user": "1"}})
        app.labels = {}
        self.assertEqual(UpdateService._keep_repaired_ports(app, instructions), instructions)

    def test_standalone_rollback_returns_to_the_reported_conflict(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        done = self.execute(self.plan())
        self.assertTrue(self.manager.rollback(done["id"])["operations"][0]["ok"])
        self.assertEqual(self.engine.find("app").bindings(), {("8910", "tcp")})
        self.assertEqual((self.only()["severity"], self.only()["latent"]), ("critical", False))

    def test_standalone_network_reconnects_containers(self):
        network = self.engine.network("shared", "192.168.50.0/24")
        for name, static in (("one", "192.168.50.40"), ("two", "")):
            self.engine.add(name, networks={"shared": {"NetworkID": network.id, "IPAddress": static, "Aliases": [name + "-alias"], "IPAMConfig": {"IPv4Address": static} if static else None}})
        ids = [self.engine.find(name).id for name in ("one", "two")]
        plan = self.plan()
        self.assertEqual((plan["risk"], plan["impact"]["recreate"]), ("HIGH", []))
        self.assertEqual(self.execute(plan)["state"], "RESOLVED")
        self.assertEqual([self.engine.find(name).id for name in ("one", "two")], ids)
        self.assertEqual(self.engine.find("one").networks["shared"]["IPAddress"], "10.200.0.40")
        self.assertEqual(self.engine.find("two").networks["shared"]["Aliases"], ["two-alias"])

    def test_unhealthy_result_is_rolled_back(self):
        self.broken_port()
        files = self.snapshot_files()
        plan = self.plan()
        self.engine.crash.add("web-app-1")
        result = self.execute(plan)
        self.assertEqual((result["state"], result["error"]["code"]), ("ROLLED_BACK", "health_failed"))
        self.assertEqual(self.snapshot_files(), files)
        self.assertEqual(self.engine.find("web-app-1").bindings(), {("8910", "tcp")})
        self.assertEqual([item["status"] for item in self.active()], ["ROLLED_BACK"])
        self.assertEqual(self.events[-1]["code"], "event_rolled_back")

    def test_refused_compose_command_is_rolled_back(self):
        self.broken_lan()
        plan = self.plan()
        self.compose.fail_up = 1
        result = self.execute(plan)
        self.assertEqual((result["state"], result["error"]["code"]), ("ROLLED_BACK", "compose_failed"))
        self.assertTrue(self.engine.find("web-app-1").running)
        self.assertFalse((self.folder / STANDARD).exists())

    def test_failed_rollback_asks_for_help_and_can_be_retried(self):
        self.broken_lan()
        plan = self.plan()
        self.compose.fail_up = 2
        result = self.execute(plan)
        self.assertEqual(result["state"], "MANUAL_INTERVENTION")
        self.assertEqual(len(self.manager.overview()["intervention"]), 1)
        with self.assertRaises(ConflictError) as error:
            self.manager.store.begin("compose:web", {})
        self.assertEqual(error.exception.code, "intervention_required")
        self.assertTrue(self.manager.rollback(result["id"])["operations"][0]["ok"])
        self.assertTrue(self.engine.find("web-app-1").running)

    def test_manual_rollback_restores_the_previous_configuration(self):
        self.broken_lan()
        done = self.execute(self.plan())
        self.assertTrue(self.manager.rollback(done["id"])["operations"][0]["ok"])
        self.assertFalse((self.folder / STANDARD).exists())
        self.assertEqual(self.only()["type"], "subnet_lan")
        with self.assertRaises(ConflictError):
            self.manager.rollback(done["id"])

    def test_rollback_never_overwrites_user_edits(self):
        self.broken_port()
        done = self.execute(self.plan())
        override = self.folder / STANDARD
        override.write_text(override.read_text() + "# mine\n")
        with self.assertRaises(ConflictError) as error:
            self.manager.rollback(done["id"])
        self.assertEqual(error.exception.code, "files_changed")
        self.assertIn("# mine", override.read_text())
        self.assertTrue(self.engine.find("web-app-1").running)

    def test_change_between_plan_and_execution_invalidates_the_plan(self):
        self.broken_port()
        plan = self.plan()
        path = self.folder / "docker-compose.yml"
        data = json.loads(path.read_text())
        data["services"]["app"]["environment"] = {"NEW": "1"}
        path.write_text(json.dumps(data))
        result = self.execute(plan)
        self.assertEqual((result["state"], result["error"]["code"]), ("REFUSED", "plan_stale"))
        self.assertFalse((self.folder / STANDARD).exists())

    def test_port_taken_after_planning_is_noticed(self):
        self.broken_port()
        plan = self.plan()
        self.probe = probe(sockets=[("tcp", "0.0.0.0", 28910)])
        self.assertEqual(self.execute(plan)["error"]["code"], "plan_stale")

    def test_restart_during_repair_rolls_back(self):
        self.broken_lan()
        files, plan = self.snapshot_files(), self.plan()

        def crash():
            self.compose.on_up = None
            raise KeyboardInterrupt  # The process dies; no cleanup code runs.
        self.compose.on_up = crash
        with self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        self.assertNotEqual(self.snapshot_files(), files)
        manager = self.restart()
        self.assertTrue(manager.needs_recovery())
        kind, work = manager.next_job(time.time())
        self.assertEqual(kind, "conflict_recovery")
        work(lambda _m: None)
        self.assertFalse(manager.needs_recovery())
        self.assertEqual(self.snapshot_files(), files)
        self.assertTrue(self.engine.find("web-app-1").running)
        self.assertEqual(manager.history()["operations"][0]["state"], "ROLLED_BACK")

    def test_restart_before_any_change_only_closes_the_operation(self):
        self.broken_port()
        plan = self.plan()
        with mock.patch.object(Executor, "_backup", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(plan)
        self.engine.log.clear()
        self.restart().recover()
        self.assertEqual((self.manager.history()["operations"][0]["state"], self.engine.log), ("FAILED", []))
        self.assertEqual(self.active()[0]["status"], "OPEN")

    def test_backup_is_private_complete_and_verified(self):
        self.broken_port()
        (self.folder / ".env").write_text("TOKEN=x")
        done = self.execute(self.plan())
        folder = self.data / "conflicts" / "backups" / done["id"]
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual({Path(item["path"]).name for item in manifest["files"]}, {"docker-compose.yml", ".env", STANDARD})
        if os.name == "posix":
            self.assertTrue(all(path.stat().st_mode & 0o077 == 0 for path in (folder, *folder.iterdir())))
        next(path for path in folder.iterdir() if path.name.endswith("env")).write_text("changed")
        with self.assertRaises(ConflictError) as error:
            self.manager.rollback(done["id"])
        self.assertEqual(error.exception.code, "backup_invalid")

    def test_repair_survives_a_later_image_update(self):
        self.broken_port()
        self.execute(self.plan())
        # The updater passes the files recorded in the container labels to Compose.
        files = [Path(item) for item in self.engine.find("web-app-1").labels["com.docker.compose.project.config_files"].split(",")]
        self.assertEqual([path.name for path in files], ["docker-compose.yml", STANDARD])
        self.compose.up("web", files, self.compose.model("web", files), ["app"])
        self.assertEqual(self.engine.find("web-app-1").bindings(), {("28910", "tcp")})
        self.assertEqual(self.scan(), [])

    def test_no_destructive_commands(self):
        self.broken_lan()
        self.execute(self.plan())
        words = {word for command in self.compose.commands for word in command}
        self.assertFalse(words & {"down", "-v", "--volumes", "prune", "rm", "--remove-orphans", "--renew-anon-volumes", "-V"})
        self.assertFalse([entry for entry in self.engine.log if entry[0] == "remove"])

    def test_high_risk_needs_the_exact_name(self):
        self.project("traefik", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        plan = self.plan()
        for approval in ({"plan": plan["id"]}, {"plan": plan["id"], "confirm": True}, {"plan": plan["id"], "confirm": True, "typed": "other"}):
            with self.assertRaises(ConflictError) as error:
                self.manager.execute([approval])
            self.assertEqual(error.exception.code, "confirmation_required")
        self.assertEqual(self.execute(plan)["state"], "RESOLVED")

    def test_repair_all_safe_leaves_running_services_alone(self):
        self.broken_port()
        self.project("lan", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        running = self.engine.find("lan-app-1").id
        result = self.manager.repair_safe()
        self.assertEqual([(item["target"][1], item["state"]) for item in result["operations"]], [("web", "RESOLVED")])
        self.assertEqual([(item["target"][1], item["code"]) for item in result["skipped"]], [("lan", "auto_risk")])
        self.assertEqual(self.engine.find("lan-app-1").id, running)


class ScheduleTests(Case):
    def setUp(self):
        super().setUp()
        self.engine.add("holder", ports=binding(8910))
        self.project("web", {"app": {"ports": [port(8910)]}})

    def automation(self, **values):
        return self.settings(automation=values)

    def run_job(self, now):
        job = self.manager.next_job(now)
        self.assertIsNotNone(job)
        return job[0], job[1](lambda _m: None)

    def test_background_scan_is_repeated_when_containers_change_meanwhile(self):
        ticks = iter((0, 1, 1, 1))
        self.manager.changes = lambda: next(ticks)
        self.assertEqual(self.run_job(time.time())[1], {"superseded": True})
        self.assertIsNone(self.manager.overview()["last_scan"])
        self.assertIsNone(self.manager.cached)
        self.assertEqual(self.run_job(time.time())[0], "conflict_scan")
        self.assertIsNotNone(self.manager.overview()["last_scan"])

    def finish_startup(self):
        self.assertEqual(self.run_job(time.time())[0], "conflict_scan")
        self.assertIsNone(self.manager.next_job(time.time()))

    def test_automatic_repair_is_off_by_default(self):
        self.assertEqual(self.manager.settings["automation"]["mode"], "off")
        self.finish_startup()
        self.manager.updates_finished()
        self.assertEqual(self.run_job(time.time() + 86000)[0], "conflict_scan")
        self.assertFalse(self.engine.find("web-app-1").running)

    def test_repair_after_updates_with_delay(self):
        self.automation(mode="repair_safe", after_updates=True, delay_minutes=5)
        self.finish_startup()
        now = time.time()
        self.manager.updates_finished(now)
        self.assertEqual(self.run_job(now + 200)[0], "conflict_scan")
        self.assertFalse(self.engine.find("web-app-1").running)
        kind, result = self.run_job(now + 301)
        self.assertEqual((kind, result["operations"][0]["state"]), ("conflict_schedule", "RESOLVED"))
        self.assertTrue(result["operations"][0]["automatic"])
        self.assertIsNone(self.manager.next_job(now + 302))

    def test_repair_at_a_set_hour_runs_once(self):
        schedule = {**policy.SCHEDULE, "enabled": True, "time": "04:00", "timezone": "Europe/Warsaw"}
        self.automation(mode="repair_safe", schedule=schedule)
        self.finish_startup()
        due = self.manager.overview()["next_repair"]
        self.assertIsNone(self.manager.next_job(due - 1) if self.manager.settings["periodic"]["hours"] * 3600 + time.time() > due else None)
        self.assertEqual(self.run_job(due + 5)[1]["operations"][0]["state"], "RESOLVED")
        self.assertGreater(self.manager.overview()["next_repair"], due + 80000)
        self.restart().startup_scan = False
        self.assertGreater(self.manager.overview()["next_repair"], due + 80000)

    def test_missed_window_only_diagnoses(self):
        self.automation(mode="repair_safe", window_minutes=30, schedule={**policy.SCHEDULE, "enabled": True})
        self.finish_startup()
        due = self.manager.overview()["next_repair"]
        self.assertEqual(self.run_job(due + 3600)[1]["operations"], [])
        self.assertIn("event_window_missed", [event["code"] for event in self.events])

    def test_modes(self):
        now = time.time()
        for mode, plans in (("diagnose", 0), ("notify", 0), ("plan", 1)):
            self.automation(mode=mode, after_updates=True, delay_minutes=0)
            self.manager.updates_finished(now)
            kind, result = self.run_job(now)
            self.assertEqual((kind, result["operations"]), ("conflict_schedule", []))
            self.assertEqual(sum(event["code"] == "event_plan" for event in self.events), plans)
        self.assertFalse(self.engine.find("web-app-1").running)

    def test_policy_mode_limits_and_exclusions(self):
        self.project("lan", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        now = time.time()

        def run(**values):
            self.automation(mode="repair_policy", after_updates=True, delay_minutes=0, **values)
            self.manager.updates_finished(now)
            return [item["target"][1] for item in self.run_job(now)[1]["operations"]]
        self.assertEqual(run(exclude=["*"]), [])
        self.assertEqual(run(exclude=[], allow_ports=False, allow_networks=False), [])
        self.assertEqual(len(run(max_repairs=1, allow_ports=True, allow_networks=True)), 1)
        self.assertEqual(len(run(max_repairs=5)), 1)
        self.assertEqual(self.active(), [])

    def test_attempt_limit(self):
        self.automation(mode="repair_safe", after_updates=True, delay_minutes=0, max_attempts=1)
        self.engine.crash.add("web-app-1")
        now = time.time()
        self.manager.updates_finished(now)
        self.assertEqual(self.run_job(now)[1]["operations"][0]["state"], "ROLLED_BACK")
        self.manager.updates_finished(now)
        self.assertEqual(self.run_job(now)[1]["skipped"][0]["code"], "auto_attempts")

    def test_one_scheduled_repair(self):
        self.finish_startup()
        conflict, at = self.active()[0], time.time() + 1000
        self.manager.schedule_repair(conflict["id"], at)
        self.assertEqual(self.active()[0]["status"], "SCHEDULED")
        self.assertIsNone(self.manager.next_job(at - 5))
        self.restart().startup_scan = False
        self.assertEqual(self.run_job(at + 1)[1]["operations"][0]["state"], "RESOLVED")
        self.assertEqual(self.manager.store.mark("scheduled"), [])

    def test_ignored_conflict_is_neither_repaired_nor_announced(self):
        self.finish_startup()
        self.events.clear()
        conflict = self.active()[0]["id"]
        self.manager.set_status(conflict, "IGNORED")
        self.automation(mode="repair_safe", after_updates=True, delay_minutes=0)
        self.manager.updates_finished(time.time() - 1)
        self.assertEqual(self.run_job(time.time())[1]["operations"], [])
        self.assertEqual((self.events, self.manager.counters()["ignored"]), ([], 1))
        self.manager.set_status(conflict, "OPEN")
        self.assertEqual(len(self.active()), 1)

    def test_docker_outage_waits_before_retrying(self):
        with mock.patch.object(self.engine.containers, "list", side_effect=RuntimeError("down")):
            self.assertIn("error_code", self.run_job(time.time())[1])
        self.assertIsNone(self.manager.next_job(time.time() + 5))

    def test_weekday_filter(self):
        schedule = {**policy.SCHEDULE, "enabled": True, "days": [6]}
        due = policy.next_due(policy._schedule(schedule, "x"), 1798200000)
        self.assertEqual(time.gmtime(due).tm_wday, 6)


class AlertTests(Case):
    def conflict(self, name="app"):
        self.engine.add(name, ports=binding(8910), running=False, error="port is already allocated")

    def setUp(self):
        super().setUp()
        self.engine.add("holder", ports=binding(8910))

    def test_one_alert_per_conflict(self):
        self.conflict()
        for _ in range(3):
            self.scan()
        self.restart()
        self.scan()
        self.assertEqual([(event["code"], event["notify"]) for event in self.events], [("event_critical", True)])

    def test_flapping_conflict_is_announced_once_a_day(self):
        self.conflict()
        self.scan()
        app = self.engine.items.pop()
        self.scan()
        self.engine.items.append(app)
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(len(self.events), 1)

    def test_disabled_alerts_do_not_stop_detection(self):
        self.settings(alerts={"enabled": False})
        self.conflict()
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual([event["notify"] for event in self.events], [False])

    def test_muted_application_type_and_host(self):
        for alerts in ({"muted_applications": ["app*"]}, {"muted_types": ["port"]}, {"muted_hosts": ["testhost"]}):
            self.settings(alerts={"muted_applications": [], "muted_types": [], "muted_hosts": [], **alerts})
            self.conflict("app" + str(len(self.engine.items)))
            self.scan()
        self.assertEqual(self.events, [])


class SettingsTests(Case):
    def test_settings_survive_a_restart_and_unknown_keys_are_dropped(self):
        self.settings(pools={"subnets": ["10.99.0.0/16"], "ports": "30000-31000"}, automation={"mode": "plan"})
        value = self.restart().settings
        self.assertEqual((value["pools"]["ports"], value["automation"]["mode"]), ("30000-31000", "plan"))
        self.assertNotIn("junk", self.manager.save_settings({**value, "junk": 1}))

    def test_invalid_settings(self):
        base = policy.DEFAULTS
        for key, value in (("pools", {"subnets": ["8.8.8.0/24"]}), ("pools", {"subnets": []}), ("pools", {"ports": "80-90"}), ("automation", {"mode": "yes"}), ("automation", {"max_attempts": 0}),
                           ("automation", {"schedule": {"timezone": "Mars/Base"}}), ("alerts", {"new": "yes"}), ("reserved", {"ports": [70000]}), ("protected", {"applications": ["a b"]}), ("periodic", {"hours": 0})):
            with self.subTest(key=key, value=value), self.assertRaises(ConflictError):
                policy.validate({**copy.deepcopy(base), key: {**copy.deepcopy(base[key]), **value}})

    def test_api_actions_are_classified_and_validate_input(self):
        api = ConflictApi(self.manager)
        self.assertEqual(set(api.ACTIONS.values()), {"read", "repair", "configure"})
        for action, payload in (("nope", {}), ("scan", []), ("plan", {"conflicts": ["../x"]}), ("execute", {"plans": []}), ("safe", {}), ("rollback", {"operation": "a" * 32}), ("status", {"conflict": 5}), ("cancel", {})):
            with self.subTest(action=action), self.assertRaises(ConflictError):
                api.act(action, payload)
        kind, work = api.act("scan", {})
        self.assertEqual((kind, work(lambda _m: None)["total"]), ("conflict_scan", 0))


class OverrideTests(unittest.TestCase):
    STATE = {"networks": {"default": [{"subnet": "10.200.0.0/24"}]}, "services": {"app": {"ports": [port(28910)], "environment": {"A": "x$y"}}}, "volumes": []}

    def test_round_trip_and_manual_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / STANDARD
            text = render_override(self.STATE)
            path.write_bytes(text.encode())
            self.assertEqual(parse_override(path), self.STATE)
            self.assertIn("ports: !override", text)
            self.assertIn('"x$$y"', text)
            path.write_bytes(text.replace("28910", "28911", 1).encode())
            with self.assertRaises(ConflictError) as error:
                parse_override(path)
            self.assertEqual(error.exception.code, "override_edited")

    def test_location_respects_user_overrides(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            main = folder / "compose.yaml"
            main.write_text("services: {}")
            self.assertTrue(locate_override(folder, [main])[2])
            (folder / "compose.override.yml").write_text("services: {}")
            path, files, plain = locate_override(folder, [main])
            self.assertEqual((path.name, files[-1].name, plain), ("compose.dcc-conflicts.yaml", "compose.dcc-conflicts.yaml", False))


class TextTests(unittest.TestCase):
    def test_every_code_has_both_languages_and_matching_parameters(self):
        for code, (english, polish) in TEXTS.items():
            self.assertTrue(english and polish, code)
            self.assertEqual(set(re.findall(r"\{\w+\}", english)), set(re.findall(r"\{\w+\}", polish)), code)

    def test_every_raised_code_is_explained(self):
        folder = Path(__file__).parents[1] / "conflicts"
        source = "\n".join(path.read_text(encoding="utf-8") for path in folder.glob("*.py") if path.name != "texts.py")
        codes = set(re.findall(r'(?:ConflictError|note)\("([a-z_]+)"', source)) | set(re.findall(r'"(event_[a-z_]+|conflict_step_[a-z]+|auto_[a-z_]+)"', source))
        codes -= {"event_", "auto_updates"}
        self.assertEqual({code for code in codes if code not in TEXTS}, set())
        for kind in policy.TYPES:
            self.assertIn("type_" + kind, TEXTS)

    def test_frontend_keys_exist(self):
        source = (Path(__file__).parents[1] / "static" / "conflicts.js").read_text(encoding="utf-8")
        keys = set(re.findall(r"\bt\('([a-z_]+[a-z])'", source)) | set(re.findall(r"(?:button|field|toggle|stat)\('([a-z_]+[a-z])'", source))
        self.assertEqual({key for key in keys if key not in TEXTS}, set())

    def test_messages_translate_nested_codes(self):
        self.assertEqual(message("event_failed", "en", {"name": "web", "reason": "write_denied"}), "The repair of web failed before any change: DCC has no write access.")
        self.assertIn("Port hosta jest zajęty", message("update_skipped", "pl", {"type": "port", "resource": "80/tcp"}))


if __name__ == "__main__":
    unittest.main()
