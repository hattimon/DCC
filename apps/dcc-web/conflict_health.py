"""Docker Health for DCC Web: the Container Updater conflict engine, per profile.

Detection, planning, repair and rollback live in apps/container-updater/conflicts.
This module only adds what Web owns: profiles, permissions, one-use confirmations,
the audit log and the per-profile job lock.
"""
import logging
from pathlib import Path
import shutil
import sys
import threading

from flask import abort, g, jsonify, send_from_directory

from security import admin, authorize

UPDATER = Path(__file__).resolve().parents[1] / "container-updater"
SHARED = {"conflicts.js", "conflicts.css"}
KINDS = {"local", "tcp", "ssh", "balena", "tunnel"}
REPAIR = ("containers.write", "networks.write", "compose.write")
LOG = logging.getLogger(__name__)


def _engine():
    if str(UPDATER) not in sys.path:
        sys.path.append(str(UPDATER))  # Never shadow modules of DCC Web.
    import conflicts.manager
    import conflicts.texts
    return conflicts


def _no_probe(*_arguments):
    raise RuntimeError("This profile may not start the host network probe")


class ConflictHealth:
    def __init__(self, state, updater_service):
        self.state, self.updater_service = state, updater_service
        self.managers, self.lock = {}, threading.Lock()

    def _service(self, profile_id):
        profile = self.state.profile(profile_id, private=True)
        if profile["kind"] not in KINDS:
            raise ValueError("Conflict detection requires a local, TLS, SSH or localhost tunnel profile")
        try:
            service = self.updater_service(profile)[0]
        except Exception as error:
            LOG.warning("Docker of profile %s is unavailable (%s).", profile_id, type(error).__name__, exc_info=True)
            raise _engine().ConflictError("host_unavailable", detail=type(error).__name__) from error
        # Project files belong to this machine. A path reported by a remote engine
        # must never be matched with a local folder of the same name.
        own = str(Path(self.state.directory).resolve() / "compose")
        service.compose_roots = (own, *service.compose_roots) if profile["kind"] == "local" and not profile.get("context") else ()
        return service

    def _probe(self, profile_id):
        def probe(client, image):
            allowed = "containers.write" in self.state.profile(profile_id, private=True).get("permissions", [])
            return (_engine().manager.probe_host if allowed else _no_probe)(client, image)
        return probe

    def manager(self, profile_id):
        with self.lock:
            if profile_id not in self.managers:
                compose = shutil.which("docker-compose")
                self.managers[profile_id] = _engine().ConflictManager(
                    self.folder(profile_id), lambda: self._service(profile_id), probe=self._probe(profile_id),
                    binary=[compose] if compose else ["docker", "compose"], close_clients=True, scheduling=False)
            return self.managers[profile_id]

    def folder(self, profile_id):
        return Path(self.state.directory) / "conflict-health" / profile_id

    def after_change(self, profile_id):
        """Diagnose after an installation or configuration change. Never fails it."""
        try:
            manager = self.manager(profile_id)
            if manager.settings["detection"]:
                return manager.scan(reason="change")
        except Exception as error:
            LOG.warning("Conflict scan after a change is unavailable (%s).", type(error).__name__)
        return None

    def update_blocker(self, profile_id, container, language):
        """Recreating a container with an active conflict would only stop it."""
        try:
            blocks = self.manager(profile_id).update_blocks()
        except Exception as error:
            LOG.warning("Conflict diagnosis before an update is unavailable (%s).", type(error).__name__)
            return ""
        conflict = blocks.get(container)
        return _engine().texts.message("update_skipped", language, conflict) if conflict else ""

    def recover(self, jobs):
        """Finish repairs that a restart interrupted."""
        for folder in sorted((Path(self.state.directory) / "conflict-health").glob("*/conflicts/conflicts.sqlite")):
            profile_id = folder.parents[1].name
            try:
                manager = self.manager(profile_id)
                if manager.needs_recovery():
                    jobs.execute(profile_id, manager.recover)
            except Exception as error:
                LOG.warning("An interrupted conflict repair is waiting for its Docker host (%s).", type(error).__name__)

    def known(self, profile_id):
        """Results of the last scan for read-only integrations. Does not contact Docker."""
        overview = self.manager(profile_id).overview()
        scan = overview["last_scan"] or {}
        fields = ("type", "severity", "status", "application", "service", "container", "network", "resource", "other", "latent", "auto")
        return {"last_scan": scan.get("at"), "host_probe": (scan.get("host") or {}).get("probe"), "counters": overview["counters"],
                "conflicts": [{key: item.get(key) for key in fields} for item in overview["conflicts"] if item["status"] != "RESOLVED"][:200]}


def register_conflicts(app, state, body, profile, confirmed, start_job, updater_service, ui_language):
    health = ConflictHealth(state, updater_service)
    app.extensions["dcc_conflicts"] = health

    def refused(error):
        return jsonify(error=_engine().texts.message(error.code, ui_language().lower(), error.params), code=error.code, params=error.params), 400

    @app.get("/shared/<name>")
    def shared_asset(name):
        if name not in SHARED:
            abort(404)
        return send_from_directory(UPDATER / "static", name, max_age=0)

    @app.get("/api/conflicts/<view>")
    @app.get("/api/conflicts/<view>/<key>")
    def conflicts_read(view, key=""):
        admin()
        if view == "texts":
            return jsonify(_engine().texts.catalogue(ui_language().lower()))
        selected = profile()
        if selected["kind"] not in KINDS:
            abort(409, "Conflict detection requires a local, TLS, SSH or localhost tunnel profile")
        engine = _engine()
        try:
            return jsonify(engine.manager.ConflictApi(health.manager(selected["id"])).read(view, key))
        except engine.ConflictError as error:
            return refused(error)

    @app.post("/api/conflicts/<action>")
    def conflicts_act(action):
        admin()
        data = body()
        engine = _engine()
        api_class = engine.manager.ConflictApi
        if action not in api_class.ACTIONS:
            abort(404)
        selected = profile(data.get("profile"))
        if selected["kind"] not in KINDS:
            abort(409, "Conflict detection requires a local, TLS, SSH or localhost tunnel profile")
        if api_class.ACTIONS[action] == "repair":
            for capability in REPAIR:
                authorize(selected, capability)
        manager = health.manager(selected["id"])
        payload = {key: value for key, value in data.items() if key not in {"profile", "confirmation"}}
        try:
            result = api_class(manager).act(action, payload)
        except engine.ConflictError as error:
            return refused(error)
        if action in {"execute", "safe", "rollback"}:
            target = {"execute": lambda: ".".join(item["plan"] for item in payload["plans"]), "safe": lambda: "low-risk", "rollback": lambda: payload["operation"]}[action]()
            confirmed(data, "conflicts." + action, selected["id"], target)
        if isinstance(result, dict):
            state.audit(g.user["id"], "conflicts." + action, selected["id"], 200)
            return jsonify(result)
        _kind, work = result

        def run(report):
            progress = lambda text: report(message=text)
            if api_class.ACTIONS[action] == "repair" and manager.needs_recovery():
                manager.recover(progress)
            return work(progress)
        return start_job(selected, "conflicts." + action, run, progress=True)

    return health
