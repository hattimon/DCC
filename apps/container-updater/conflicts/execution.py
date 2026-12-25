"""Backup, apply, verify and roll back one approved plan.

The journal state is written before each step. After a crash the last recorded
state therefore names a step that may have happened, and recovery undoes it.
Every step of the rollback is idempotent.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from .compose import file_hash, render_override, write_file
from .detection import detect
from .inventory import compose_project, container_record
from .planning import Planner, find_container, public_plan, relocate, target_hash
from .store import SAFE_TO_DROP, ConflictError, ConflictStore, digest

# Marks ports chosen by a repair, so a later image update cannot bring back the
# default mapping from the application catalog.
PORT_LABEL = "io.dcc.conflict-repair.ports"
STARTING_LIMIT = 300
STABLE_SECONDS = 5
LOG = logging.getLogger(__name__)


class Executor:
    def __init__(self, service: Any, store: ConflictStore, settings: dict[str, Any], root: Path, snapshot: Callable[[], dict[str, Any]], *,
                 own: set[str] = frozenset(), trusted: set[str] = frozenset(), runner=None, binary=None, cancelled: set[str] | None = None,
                 health_seconds: int = 60, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self.service, self.client, self.store, self.settings = service, service.client, store, settings
        self.root, self.snapshot, self.own, self.trusted = Path(root), snapshot, own, trusted
        self.runner, self.binary, self.cancelled = runner, binary, cancelled if cancelled is not None else set()
        self.health_seconds, self.sleep, self.clock = health_seconds, sleep, clock

    # Execute --------------------------------------------------------------

    def execute(self, plan: dict[str, Any], progress: Callable[[str], None] = lambda _m: None, *, automatic: bool = False) -> dict[str, Any]:
        if plan["blockers"]:
            raise ConflictError("plan_blocked")
        if time.time() > plan["expires"]:
            raise ConflictError("plan_expired")
        target, payload = tuple(plan["target"]), plan["payload"]
        progress("conflict_step_verify")
        before = self.snapshot()
        self._still_valid(plan, before)
        ids = {*payload["affected"], *payload["foreign"]}
        involved = [item for item in before["containers"] if item["id"] in ids]
        operation = self.store.begin(":".join(target), {
            "plan": public_plan(plan), "payload": payload, "automatic": automatic, "conflicts": plan["conflicts"],
            "containers": [{key: item[key] for key in ("id", "name", "service", "running", "failed", "health", "image", "networks")} for item in involved]})
        self.store.drop_plan(plan["id"])
        self.store.set_status(plan["conflicts"], "REPAIRING", attempt=True)
        others = {item["id"]: item["running"] for item in before["containers"] if item["id"] not in ids}
        try:
            progress("conflict_step_backup")
            self._backup(operation, plan, before)
            self.store.advance(operation, "BACKUP", "backup_ready")
            if operation in self.cancelled:
                raise ConflictError("cancelled")
        except Exception as exc:
            self._finish(operation, "CANCELLED" if _code(exc) == "cancelled" else "FAILED", exc, plan["conflicts"], "OPEN" if _code(exc) == "cancelled" else "FAILED")
            return self.store.operation(operation)
        try:
            self.store.advance(operation, "APPLYING", "applying")
            progress("conflict_step_apply")
            getattr(self, "_apply_" + target[0])(self.store.operation(operation), before)
            self.store.advance(operation, "VERIFYING", "verifying")
            progress("conflict_step_health")
            self._healthy(operation)
            progress("conflict_step_rescan")
            warnings = self._confirm(plan, others)
        except Exception as exc:
            LOG.warning("Conflict repair %s failed (%s); rolling back.", operation[:8], _code(exc))
            self.store.advance(operation, "ROLLING_BACK", _code(exc), error=_public(exc))
            progress("conflict_step_rollback")
            self._undo(operation, plan["conflicts"], "FAILED")
            return self.store.operation(operation)
        self.store.advance(operation, "RESOLVED", "resolved", notes=warnings)
        self.store.set_status(plan["conflicts"], "RESOLVED")
        self._forget_old()
        return self.store.operation(operation)

    def _still_valid(self, plan: dict[str, Any], snapshot: dict[str, Any]) -> None:
        """Refuse a plan whose target changed or whose choice is no longer free."""
        target = tuple(plan["target"])
        if target_hash(snapshot, target) != plan["state_hash"]:
            raise ConflictError("plan_stale")
        planner = Planner(self.service, snapshot, self.settings, own=self.own, trusted=self.trusted, runner=self.runner, binary=self.binary)
        fresh = planner.build(target, plan["payload"]["edits"], [], manual=plan["manual"])
        if fresh["blockers"] or fresh["changes"] != plan["changes"] or fresh["impact"]["recreate"] != plan["impact"]["recreate"]:
            raise ConflictError("plan_stale")

    def _finish(self, operation: str, state: str, exc: Exception, conflicts: list[str], status: str) -> None:
        self.store.advance(operation, state, _code(exc), error=_public(exc))
        self.store.set_status(conflicts, status)

    def _forget_old(self) -> None:
        for key in self.store.expired_operations():
            shutil.rmtree(self._folder(key), ignore_errors=True)

    # Backup ---------------------------------------------------------------

    def _folder(self, operation: str) -> Path:
        return self.root / "backups" / operation

    def _backup(self, operation: str, plan: dict[str, Any], snapshot: dict[str, Any]) -> None:
        folder, payload = self._folder(operation), plan["payload"]
        folder.mkdir(parents=True, mode=0o700)
        files = []
        if plan["target"][0] == "compose":
            paths = dict.fromkeys([*payload["files"], payload["managed"], str(Path(payload["directory"]) / ".env")])
            for index, name in enumerate(paths):
                path = Path(name)
                if not path.is_file():
                    files.append({"path": name, "existed": False})
                    continue
                content = path.read_bytes()
                copy = f"{index}-{path.name.lstrip('.')}"
                _private(folder / copy, content)
                files.append({"path": name, "existed": True, "copy": copy, "sha256": digest(content)})
        networks = {}
        for name in plan["impact"]["networks"]:
            for item in self.client.networks.list(names=[name]):
                if item.name == name:
                    item.reload()
                    networks[name] = {key: item.attrs.get(key) for key in ("Id", "Driver", "IPAM", "Options", "Labels", "Internal", "Attachable", "EnableIPv6", "Scope")}
        involved = {*payload["affected"], *payload["foreign"]}
        containers = [{key: item[key] for key in ("id", "name", "image", "image_id", "ports", "networks", "volumes", "running")}
                      for item in snapshot["containers"] if item["id"] in involved]
        manifest = {"schema": 1, "operation": operation, "created": time.time(), "target": plan["target"], "files": files, "networks": networks, "containers": containers}
        content = json.dumps(manifest, ensure_ascii=False, indent=1).encode()
        _private(folder / "manifest.json", content)
        _private(folder / "manifest.sha256", digest(content).encode())
        self.read_backup(operation)

    def read_backup(self, operation: str) -> dict[str, Any]:
        """Load a backup only after every checksum matches."""
        folder = self._folder(operation)
        try:
            content = (folder / "manifest.json").read_bytes()
            if digest(content) != (folder / "manifest.sha256").read_text(encoding="utf-8").strip():
                raise ValueError
            manifest = json.loads(content)
            for item in manifest["files"]:
                if item["existed"] and digest((folder / item["copy"]).read_bytes()) != item["sha256"]:
                    raise ValueError
        except (OSError, ValueError, KeyError):
            raise ConflictError("backup_invalid") from None
        return manifest

    # Compose --------------------------------------------------------------

    def _apply_compose(self, operation: dict[str, Any], snapshot: dict[str, Any]) -> None:
        payload, project = operation["payload"], snapshot["projects"][operation["plan"]["target"][1]]
        managed, directory = Path(payload["managed"]), Path(payload["directory"])
        write_file(directory, managed, render_override(payload["state"]).encode(), payload["before"], Path(payload["files"][0]))
        files = payload["files"] if payload["managed"] in payload["files"] else [*payload["files"], payload["managed"]]
        compose = compose_project(self.service, {**project, "files": files}, self.runner, self.binary)
        if digest(compose.model()) != payload["model"]:
            raise ConflictError("compose_unexpected", name=project["name"], detail="")
        self.store.advance(operation["id"], "RECREATING", "recreating")
        self._recreate(operation, compose, {name: item["new"] for name, item in payload["network_changes"].items()}, rollback=False)

    def _undo_compose(self, operation: dict[str, Any], backup: dict[str, Any]) -> None:
        payload = operation["payload"]
        managed, directory = Path(payload["managed"]), Path(payload["directory"])
        saved = next(item for item in backup["files"] if item["path"] == payload["managed"])
        content = (self._folder(operation["id"]) / saved["copy"]).read_bytes() if saved["existed"] else None
        written = digest(render_override(payload["state"]).encode())
        current = file_hash(managed)
        if current != payload["before"]:
            if current != written:  # Somebody edited it after the repair.
                raise ConflictError("files_changed", name=managed.name)
            write_file(directory, managed, content, written, Path(payload["files"][0]))
        if not any(event["state"] == "RECREATING" for event in operation["events"]):
            return  # The file was the only thing touched.
        name = operation["plan"]["target"][1]
        compose = compose_project(self.service, {"name": name, "directory": payload["directory"], "files": payload["files"]}, self.runner, self.binary)
        self._recreate(operation, compose, {name: item["old"] for name, item in payload["network_changes"].items()}, rollback=True)

    def _recreate(self, operation: dict[str, Any], compose: Any, subnets: dict[str, list[dict[str, Any]]], *, rollback: bool) -> None:
        project, services = compose.name, operation["payload"]["services"]
        recorded = {item["service"]: item for item in operation["containers"] if item["service"] in services and item["id"] in operation["payload"]["affected"]}
        foreign = [item for item in operation["containers"] if item["id"] in operation["payload"]["foreign"]]
        if subnets:
            # Compose stops in parallel and respects each stop_grace_period.
            if self._project_containers(project, services):
                compose.run(["stop", *services], timeout=900)
            for name in subnets:
                self._remove_network(name, project, foreign)
        # A service that Docker refused to start is started by the repair, not by the rollback.
        wanted = sorted(name for name, item in recorded.items() if item["running"] or (item["failed"] and not rollback))
        stopped = sorted(set(recorded) - set(wanted))
        flags = ["--no-deps", "--no-build", "--pull", "never", "--force-recreate"]
        if wanted:
            compose.run(["up", "-d", *flags, *wanted], timeout=600)
        if stopped:
            compose.run(["up", "--no-start", *flags, *stopped], timeout=600)
        for name, config in subnets.items():
            old = operation["payload"]["network_changes"][name]["old"]
            self._attach(name, foreign, old, config)

    def _project_containers(self, project: str, services: list[str]) -> list[Any]:
        items = self.client.containers.list(all=True, ignore_removed=True, filters={"label": f"com.docker.compose.project={project}"})
        return [item for item in items if (item.labels or {}).get("com.docker.compose.service") in services]

    def _remove_network(self, name: str, project: str, foreign: list[dict[str, Any]]) -> None:
        for network in self.client.networks.list(names=[name]):
            if network.name != name:
                continue
            network.reload()
            if (network.attrs.get("Labels") or {}).get("com.docker.compose.project") != project:
                raise ConflictError("network_foreign", name=name)
            for item in foreign:
                self._detach(network, item["name"])
            network.remove()

    # Standalone network -----------------------------------------------------

    def _apply_network(self, operation: dict[str, Any], snapshot: dict[str, Any]) -> None:
        payload, name = operation["payload"], operation["plan"]["target"][1]
        self._rebuild_network(operation, name, self.read_backup(operation["id"])["networks"][name], payload["config"], payload["previous"], payload["config"])

    def _undo_network(self, operation: dict[str, Any], backup: dict[str, Any]) -> None:
        payload, name = operation["payload"], operation["plan"]["target"][1]
        self._rebuild_network(operation, name, backup["networks"][name], None, payload["previous"], payload["previous"])

    def _rebuild_network(self, operation: dict[str, Any], name: str, spec: dict[str, Any], config: list[dict[str, Any]] | None,
                         old: list[dict[str, Any]], new: list[dict[str, Any]]) -> None:
        members = operation["containers"]
        current = [item for item in self.client.networks.list(names=[name]) if item.name == name]
        if len(current) > 1:
            raise ConflictError("target_missing", name=name)
        if not (config is None and current and current[0].id == spec["Id"]):
            for network in current:
                for item in members:
                    self._detach(network, item["name"])
                network.reload()
                if network.attrs.get("Containers"):  # Joined after the plan was made.
                    raise ConflictError("network_in_use", name=name)
                network.remove()
            ipam = dict(spec.get("IPAM") or {})
            if config is not None:
                ipam["Config"] = [{"Subnet": e["subnet"], **({"Gateway": e["gateway"]} if e.get("gateway") else {}),
                                   **({"IPRange": e["ip_range"]} if e.get("ip_range") else {})} for e in config]
            self.client.networks.create(name, driver=spec["Driver"], options=spec.get("Options") or None, ipam=ipam, internal=bool(spec.get("Internal")),
                                        labels=spec.get("Labels") or None, enable_ipv6=bool(spec.get("EnableIPv6")), attachable=bool(spec.get("Attachable")))
        self._attach(name, members, old, new)

    def _detach(self, network: Any, name: str) -> None:
        try:
            network.disconnect(name, force=True)
        except Exception as exc:
            text = str(exc).lower()
            if "is not connected" not in text and "no such container" not in text and "not found" not in text:
                raise

    def _attach(self, name: str, members: list[dict[str, Any]], old: list[dict[str, Any]], new: list[dict[str, Any]]) -> None:
        """Reconnect containers with the same aliases and matching addresses."""
        if not members:
            return
        network = next((item for item in self.client.networks.list(names=[name]) if item.name == name), None)
        if network is None:
            raise ConflictError("target_missing", name=name)
        for item in members:
            endpoint = item["networks"].get(name)
            if endpoint is None:
                continue
            container = self.client.containers.get(item["name"])
            joined = ((container.attrs.get("NetworkSettings") or {}).get("Networks") or {}).get(name)
            if joined and joined.get("NetworkID") == network.id:
                continue
            if joined:
                self._detach(network, item["name"])
            options: dict[str, Any] = {"aliases": [value for value in endpoint["aliases"] if value != item["id"][:12]] or None}
            if endpoint["static"]:
                options["ipv4_address"] = relocate(endpoint["static"], old, new)
            network.connect(container, **{key: value for key, value in options.items() if value})

    # Standalone container -----------------------------------------------------

    def _apply_container(self, operation: dict[str, Any], snapshot: dict[str, Any]) -> None:
        self._republish(operation, operation["payload"]["ports"], start_failed=True)

    def _undo_container(self, operation: dict[str, Any], backup: dict[str, Any]) -> None:
        saved = backup["containers"][0]
        everyone = {item.id: item for item in self.client.containers.list(all=True, ignore_removed=True)}
        original = everyone.get(saved["id"])
        named = next((item for item in everyone.values() if item.name == saved["name"]), None)
        if original is not None:
            # Interrupted in the middle of the replacement: the old container still exists.
            if named is not None and named.id != original.id:
                if (named.labels or {}).get(PORT_LABEL) != "1":
                    raise ConflictError("target_changed", name=saved["name"])
                named.remove(force=True, v=False)
            if original.name != saved["name"]:
                original.rename(saved["name"])
            original.reload()
            if saved["running"] and not (original.attrs.get("State") or {}).get("Running"):
                original.start()
            return
        self._republish(operation, operation["payload"]["previous"], start_failed=False)

    def _republish(self, operation: dict[str, Any], ports: list[dict[str, str]], *, start_failed: bool) -> None:
        saved = operation["containers"][0]
        container = self.client.containers.get(saved["name"])
        if not start_failed and not saved["running"] and (container.attrs.get("State") or {}).get("Running"):
            container.stop()  # It was down before the repair; its old port is still taken.
            container.reload()
        bindings: dict[str, Any] = {}
        for item in ports:
            bindings.setdefault(f"{item['target']}/{item['protocol']}", []).append({"HostIp": item["host_ip"], "HostPort": item["published"]})
        config = container.attrs.get("Config") or {}
        self.service.update_one(container, config["Image"], {
            "config": {"labels": {**(config.get("Labels") or {}), PORT_LABEL: "1" if start_failed else "0"}},
            "host_config": {"PortBindings": bindings},
        }, _image_already_pulled=True, _expected_image_id=str(container.attrs.get("Image") or ""))
        if saved["failed"] and start_failed:
            self.client.containers.get(saved["name"]).start()

    # Verification -------------------------------------------------------------

    def _healthy(self, operation: str, *, rollback: bool = False) -> None:
        record = self.store.operation(operation)
        for item in record["containers"]:
            if item["running"] or (item["failed"] and not rollback):
                self._wait(self._find(record, item), strict=item["health"] != "unhealthy")

    def _find(self, record: dict[str, Any], item: dict[str, Any]) -> Any:
        if record["plan"]["target"][0] == "compose" and item["id"] in record["payload"]["affected"]:
            found = self._project_containers(record["plan"]["target"][1], [item["service"]])
            if found:
                return found[0]
            raise ConflictError("health_failed", name=item["service"], detail="missing")
        return self.client.containers.get(item["name"])

    def _wait(self, container: Any, *, strict: bool) -> None:
        started = self.clock()
        stable, restarts = None, None
        while True:
            container.reload()
            item, now = container_record(container), self.clock()
            count = container.attrs.get("RestartCount") or 0
            if item["status"] in {"exited", "dead", "created"} or (strict and item["health"] == "unhealthy"):
                raise ConflictError("health_failed", name=item["name"], detail=item["health"] or item["status"])
            if item["status"] == "running":
                if item["healthcheck"] and strict:
                    if item["health"] == "healthy":
                        return
                else:
                    if stable is None or count != restarts:
                        stable, restarts = now, count
                    if now - stable >= STABLE_SECONDS:
                        return
            else:
                stable = None
            # Slow applications may legitimately report "starting" for minutes.
            if now - started > (STARTING_LIMIT if item["health"] == "starting" else self.health_seconds):
                raise ConflictError("health_failed", name=item["name"], detail="timeout")
            self.sleep(1)

    def _confirm(self, plan: dict[str, Any], others: dict[str, bool]) -> list[dict[str, Any]]:
        """A repair counts only when a new scan no longer finds the conflict."""
        after = self.snapshot()
        remaining = {item["id"] for item in detect(after)} & set(plan["conflicts"])
        if remaining:
            raise ConflictError("not_resolved")
        self._values_applied(plan, after)
        now = {item["id"]: item["running"] for item in after["containers"]}
        changed = [key for key, running in others.items() if now.get(key) != running]
        return [{"code": "unrelated_changed", "params": {"value": len(changed)}}] if changed else []

    @staticmethod
    def _values_applied(plan: dict[str, Any], after: dict[str, Any]) -> None:
        """Compare the real published ports and subnets with the approved ones."""
        kind, name = plan["target"]
        if kind == "container":
            real = {(p["ip"], str(p["port"]), p["target"], p["protocol"]) for p in find_container(after, name)["ports"]}
            wanted = {(p["host_ip"], p["published"], p["target"], p["protocol"]) for p in plan["payload"]["ports"] if "-" not in p["published"]}
            if not wanted <= real:
                raise ConflictError("not_applied", name=name)
        networks = {name: plan["payload"]["config"]} if kind == "network" else {key: item["new"] for key, item in plan["payload"].get("network_changes", {}).items()}
        for network, config in networks.items():
            real_subnets = {entry["subnet"] for item in after["networks"] if item["name"] == network for entry in item["subnets"]}
            if not {entry["subnet"] for entry in config} <= real_subnets:
                raise ConflictError("not_applied", name=network)

    # Rollback and recovery ------------------------------------------------

    def _undo(self, operation: str, conflicts: list[str], status: str) -> None:
        record = self.store.operation(operation)
        try:
            backup = self.read_backup(operation)
            getattr(self, "_undo_" + record["plan"]["target"][0])(record, backup)
            self._healthy(operation, rollback=True)
            self._retry_failed(record)
        except Exception as exc:
            LOG.error("Conflict rollback %s needs attention (%s).", operation[:8], _code(exc))
            self.store.advance(operation, "MANUAL_INTERVENTION", _code(exc), rollback_error=_public(exc))
            self.store.set_status(conflicts, "FAILED")
            return
        self.store.advance(operation, "ROLLED_BACK", "rolled_back")
        self.store.set_status(conflicts, "ROLLED_BACK")

    def _retry_failed(self, record: dict[str, Any]) -> None:
        """Let Docker report the original start error again, so the conflict of
        an application that was down stays visible with its real severity."""
        for item in record["containers"]:
            if item["failed"]:
                try:
                    self._find(record, item).start()
                except Exception as exc:
                    LOG.info("%s still does not start (%s).", item["name"], type(exc).__name__)

    def rollback(self, operation: str, progress: Callable[[str], None] = lambda _m: None) -> dict[str, Any]:
        """Manual rollback of a finished repair, or a retry of a failed rollback."""
        record = self.store.operation(operation)
        if record["state"] not in {"RESOLVED", "MANUAL_INTERVENTION"}:
            raise ConflictError("rollback_unavailable")
        newer = [item for item in self.store.operations(100) if item["target"] == record["target"] and item["created"] > record["created"] and item["state"] == "RESOLVED"]
        if newer:
            raise ConflictError("rollback_newer")
        self.read_backup(operation)
        if record["plan"]["target"][0] == "compose" and record["state"] == "RESOLVED":
            # Check before stopping anything; the user may have edited the file since.
            if file_hash(Path(record["payload"]["managed"])) != digest(render_override(record["payload"]["state"]).encode()):
                raise ConflictError("files_changed", name=Path(record["payload"]["managed"]).name)
        progress("conflict_step_rollback")
        self.store.advance(operation, "ROLLING_BACK", "manual_rollback")
        self._undo(operation, record["conflicts"], "FAILED")
        return self.store.operation(operation)

    def recover(self, progress: Callable[[str], None] = lambda _m: None) -> list[dict[str, Any]]:
        """Finish work that a restart interrupted."""
        result = []
        for record in self.store.unfinished():
            if record["state"] in SAFE_TO_DROP:
                self.store.advance(record["id"], "FAILED", "interrupted", error={"code": "interrupted", "params": {}})
                self.store.set_status(record["conflicts"], "OPEN")
            else:
                progress("conflict_step_recovery")
                self.store.advance(record["id"], "ROLLING_BACK", "interrupted", error={"code": "interrupted", "params": {}})
                self._undo(record["id"], record["conflicts"], "FAILED")
            result.append(self.store.operation(record["id"]))
        return result


def _code(exc: Exception) -> str:
    return exc.code if isinstance(exc, ConflictError) else "docker_error"


def _public(exc: Exception) -> dict[str, Any]:
    """Errors without raw Docker output, which may contain configuration values."""
    if isinstance(exc, ConflictError):
        return {"code": exc.code, "params": exc.params}
    LOG.warning("Docker refused a conflict repair step.", exc_info=exc)
    return {"code": "docker_error", "params": {"detail": type(exc).__name__}}


def _private(path: Path, content: bytes) -> None:
    handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(handle, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
