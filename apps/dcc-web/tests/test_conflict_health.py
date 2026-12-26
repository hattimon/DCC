"""DCC Web integration of the shared conflict engine."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

APP_ROOT = Path(__file__).resolve().parents[1]
UPDATER = APP_ROOT.parent / "container-updater"
for path in (UPDATER, UPDATER / "tests", Path(__file__).parent, APP_ROOT.parents[1], APP_ROOT):
    sys.path.insert(0, str(path))

from conflict_fixtures import Compose, Engine, Service, binding, port, probe, project
from fixtures import FakeBackend
from mcp_preview import MCPService, READ_TOOLS
from security import CAPABILITIES
from web import create_app
from werkzeug.security import generate_password_hash

PASSWORD = "correct horse battery"


class ConflictHealthTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name).resolve()
        self.app = create_app({"TESTING": True, "DATA_DIR": str(self.data), "ALLOWED_HOSTS": {"localhost"}}, FakeBackend)
        self.state, self.health = self.app.extensions["dcc_state"], self.app.extensions["dcc_conflicts"]
        for identifier, name, role in (("1", "admin", "admin"), ("2", "worker", "operator")):
            self.state.execute("INSERT INTO users VALUES(?,?,?,?)", (identifier, name, generate_password_hash(PASSWORD), role))
        self.state.save_profile("local", {"name": "Local", "kind": "local", "permissions": sorted(CAPABILITIES)})
        self.state.save_profile("reader", {"name": "Reader", "kind": "local", "permissions": ["read"]})
        self.state.save_profile("far", {"name": "Far", "kind": "ssh", "host": "192.0.2.1", "username": "x", "permissions": sorted(CAPABILITIES)})
        self.engine = Engine()
        self.root = self.data / "compose"
        self.root.mkdir(exist_ok=True)
        self.compose, self.service = Compose(self.engine), Service(self.engine, self.root)
        self.health.updater_service = lambda _profile: (self.service, self.engine)
        for identifier in ("local", "reader", "far"):
            manager = self.health.manager(identifier)
            manager.runner, manager.health_seconds, manager.sleep = self.compose, 1, lambda _s: None
            if identifier != "reader":
                manager.probe = probe()
        stable = patch("conflicts.execution.STABLE_SECONDS", 0)
        stable.start()
        self.addCleanup(stable.stop)
        self.login("admin")

    def login(self, name):
        self.client = self.app.test_client()
        self.client.get("/login")
        with self.client.session_transaction() as session:
            token = session["csrf"]
        self.client.post("/login", data={"username": name, "password": PASSWORD, "csrf": token})
        with self.client.session_transaction() as session:
            self.headers = {"X-CSRF-Token": session["csrf"]}

    def post(self, path, data, headers=None):
        return self.client.post("/api/" + path, json={"profile": "local", **data}, headers=self.headers if headers is None else headers)

    def job(self, response):
        self.assertEqual(response.status_code, 202, response.json)
        for _ in range(300):
            value = self.client.get(f"/api/jobs/{response.json['id']}?profile={response.json['profile']}").json
            if value["status"] != "running":
                self.assertEqual(value["status"], "success", value)
                return value["result"]
            time.sleep(0.02)
        self.fail("Job did not finish")

    def approve(self, action, target, profile="local"):
        return self.post("confirmations", {"action": "conflicts." + action, "target": target, "profile": profile}).json["confirmation"]

    def conflict(self):
        self.engine.add("holder", ports=binding(8910))
        self.engine.add("app", ports=binding(8910), running=False, error="port is already allocated")
        self.assertEqual(self.job(self.post("conflicts/scan", {}))["total"], 1)
        return self.client.get("/api/conflicts/overview?profile=local").json["conflicts"][0]

    def test_scan_plan_confirm_repair_and_rollback(self):
        plan = self.job(self.post("conflicts/plan", {"conflicts": [self.conflict()["id"]]}))["plans"][0]
        payload = {"plans": [{"plan": plan["id"], "confirm": True, "typed": "app"}]}
        self.assertEqual(self.post("conflicts/execute", payload).status_code, 409)
        self.assertEqual(self.post("conflicts/execute", {**payload, "confirmation": self.approve("execute", "f" * 32)}).status_code, 409)
        self.assertFalse(self.engine.find("app").running)
        confirmation = self.approve("execute", plan["id"])
        result = self.job(self.post("conflicts/execute", {**payload, "confirmation": confirmation}))["operations"][0]
        self.assertEqual(result["state"], "RESOLVED", result)
        self.assertEqual(self.engine.find("app").bindings(), {("28910", "tcp")})
        self.assertEqual(self.client.get("/api/conflicts/history?profile=local").json["operations"][0]["id"], result["id"])
        rolled = self.job(self.post("conflicts/rollback", {"operation": result["id"], "confirm": True, "confirmation": self.approve("rollback", result["id"])}))
        self.assertTrue(rolled["operations"][0]["ok"])
        self.assertEqual(self.engine.find("app").bindings(), {("8910", "tcp")})
        self.assertIn("conflicts.execute", [row["action"] for row in self.client.get("/api/audit").json["events"]])

    def test_project_saved_by_dcc_web_is_repaired(self):
        project(self.root, self.compose, "shop", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        self.job(self.post("conflicts/scan", {}))
        conflict = self.client.get("/api/conflicts/overview?profile=local").json["conflicts"][0]
        plan = self.job(self.post("conflicts/plan", {"conflicts": [conflict["id"]]}))["plans"][0]
        result = self.job(self.post("conflicts/execute", {"plans": [{"plan": plan["id"], "confirm": True, "typed": "shop"}], "confirmation": self.approve("execute", plan["id"])}))
        self.assertEqual(result["operations"][0]["state"], "RESOLVED", result)
        self.assertTrue((self.root / "shop" / "compose.override.yaml").is_file())

    def test_remote_engine_never_uses_local_project_files(self):
        project(self.root, self.compose, "shop", {"app": {}}, {"default": {"ipam": {"config": [{"subnet": "192.168.50.0/24"}]}}})
        self.compose.commands.clear()
        self.job(self.post("conflicts/scan", {"profile": "far"}))
        overview = self.client.get("/api/conflicts/overview?profile=far").json
        self.assertEqual((overview["last_scan"]["projects"][0]["state"], overview["conflicts"][0]["target"]), ("unreachable", None))
        self.assertEqual(self.compose.commands, [])

    def test_permissions(self):
        conflict = self.conflict()
        self.assertEqual(self.post("conflicts/scan", {}, headers={}).status_code, 403)
        for action, payload in (("execute", {"plans": [{"plan": "a" * 32}]}), ("safe", {"confirm": True}), ("status", {"conflict": conflict["id"], "status": "IGNORED"})):
            self.assertEqual(self.post("conflicts/" + action, {"profile": "reader", **payload}).status_code, 403, action)
        self.assertEqual(self.post("conflicts/nope", {}).status_code, 404)
        self.job(self.post("conflicts/scan", {"profile": "reader"}))
        self.assertEqual(self.client.get("/api/conflicts/overview?profile=reader").json["last_scan"]["host"]["probe"], "unavailable")
        self.login("worker")
        self.assertEqual(self.client.get("/api/conflicts/overview?profile=local").status_code, 403)
        self.assertEqual(self.post("conflicts/scan", {}).status_code, 403)
        anonymous = self.app.test_client()
        self.assertIn(anonymous.get("/api/conflicts/overview").status_code, {302, 401})

    def test_settings_texts_and_shared_files(self):
        settings = self.client.get("/api/conflicts/overview?profile=local").json["settings"]
        settings["pools"]["ports"] = "31000-32000"
        self.assertEqual(self.post("conflicts/settings", {"settings": settings}).status_code, 200)
        self.assertEqual(self.client.get("/api/conflicts/overview?profile=local").json["settings"]["pools"]["ports"], "31000-32000")
        self.assertNotEqual(self.client.get("/api/conflicts/overview?profile=reader").json["settings"]["pools"]["ports"], "31000-32000")
        refused = self.post("conflicts/settings", {"settings": {**settings, "pools": {"subnets": [], "ports": "x"}}})
        self.assertEqual((refused.status_code, "code" in refused.json), (400, True))
        self.assertEqual(self.client.get("/api/conflicts/texts?lang=PL").json["scan_now"], "Skanuj teraz")
        for name in ("conflicts.js", "conflicts.css"):
            response = self.client.get("/shared/" + name)
            self.assertEqual((response.status_code, response.data.replace(b"\r\n", b"\n")), (200, (UPDATER / "static" / name).read_bytes().replace(b"\r\n", b"\n")))
            response.close()
        self.assertEqual(self.client.get("/shared/app.js").status_code, 404)

    def test_update_is_refused_while_the_container_has_a_conflict(self):
        self.conflict()
        message = self.health.update_blocker("local", "app", "en")
        self.assertIn("8910/tcp", message)
        self.assertEqual(self.health.update_blocker("local", "holder", "en"), "")

    def test_interrupted_repair_is_recovered(self):
        plan = self.job(self.post("conflicts/plan", {"conflicts": [self.conflict()["id"]]}))["plans"][0]
        manager = self.health.manager("local")
        self.service.update_one = lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            manager.execute([{"plan": plan["id"], "confirm": True, "typed": "app"}])
        self.assertTrue(manager.needs_recovery())
        self.health.recover(self.app.extensions["dcc_jobs"])
        self.assertFalse(manager.needs_recovery())
        self.assertEqual(manager.history()["operations"][0]["state"], "ROLLED_BACK")

    def test_an_unreachable_docker_host_is_explained(self):
        def broken(_profile):
            raise OSError("private detail")
        self.health.updater_service = broken
        with self.assertLogs("conflict_health", "WARNING"):
            result = self.job(self.post("conflicts/scan", {"profile": "far"}))
        self.assertEqual(result, {"error_code": "host_unavailable", "error_params": {"detail": "OSError"}})

    def test_mcp_tool_reads_the_last_scan_only(self):
        self.conflict()
        self.engine.log.clear()
        self.assertIn("list_conflicts", READ_TOOLS)
        service = MCPService.__new__(MCPService)
        service.state, service.factory = self.state, FakeBackend
        value = service.docker_call("list_conflicts", {}, "reader", {"mode": "read"})
        self.assertEqual(value["last_scan"], None)
        value = service.docker_call("list_conflicts", {}, "local", {"mode": "read"})
        self.assertEqual((value["counters"]["total"], value["conflicts"][0]["resource"]), (1, "8910/tcp"))
        self.assertNotIn("settings", json.dumps(value))
        self.assertEqual(self.engine.log, [])


if __name__ == "__main__":
    unittest.main()
