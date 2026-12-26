"""Facade used by both web applications: scans, plans, repairs and schedules.

The caller owns the job queue. Mutating methods are meant to run inside one
serial job, which is what keeps repairs and updates from overlapping.
"""
from __future__ import annotations

import logging
import re
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import settings as policy
from .detection import detect
from .discovery import probe_host
from .execution import Executor
from .inventory import build_snapshot
from .planning import Planner, automation_reasons, current_values, propose, public_plan, target_of
from .store import FINISHED, SAFE_TO_DROP, ConflictError, ConflictStore, digest

LOG = logging.getLogger(__name__)
SNAPSHOT_SECONDS = 600
MISSED_SECONDS = 3600
RETRY_SECONDS = 120
ACTIVE = {"OPEN", "ACKNOWLEDGED", "SCHEDULED", "FAILED", "ROLLED_BACK", "REPAIRING"}
Progress = Callable[[str], None]
quiet: Progress = lambda _message: None


class ConflictManager:
    def __init__(self, data_dir: Path | str, service_factory: Callable[[], Any], *, emit: Callable[..., None] = lambda **_event: None,
                 trusted: Callable[[], set[str]] = set, runner=None, binary=None, probe: Callable = probe_host, close_clients: bool = False,
                 scheduling: bool = True, health_seconds: int = 60, sleep: Callable[[float], None] = time.sleep) -> None:
        self.root = Path(data_dir) / "conflicts"
        self.store = ConflictStore(self.root / "conflicts.sqlite")
        self.service_factory, self.emit, self.trusted = service_factory, emit, trusted
        self.runner, self.binary, self.probe = runner, binary, probe
        self.close_clients, self.scheduling, self.health_seconds, self.sleep = close_clients, scheduling, health_seconds, sleep
        self.lock = threading.RLock()
        self.cached: tuple[float, dict[str, Any]] | None = None
        self.cancelled: set[str] = set()
        self.startup_scan = True
        self.active = False
        self.retry_at = 0.0
        self.changes: Callable[[], int] = lambda: 0  # Counts jobs that may change containers.

    # Settings -------------------------------------------------------------

    @property
    def settings(self) -> dict[str, Any]:
        try:
            return policy.validate(self.store.mark("settings", {}))
        except ConflictError:
            LOG.warning("Stored conflict settings are invalid; automatic repair stays off.")
            return policy.validate({})

    def save_settings(self, payload: Any) -> dict[str, Any]:
        value = policy.validate(payload)
        self.store.set_mark("settings", value)
        return value

    # Scanning -------------------------------------------------------------

    def _service(self):
        return _Client(self.service_factory(), self.close_clients)

    def _snapshot(self, service: Any, progress: Progress = quiet) -> dict[str, Any]:
        snapshot = build_snapshot(service, reserved=self.settings["reserved"]["subnets"], runner=self.runner, binary=self.binary,
                                  probe=self.probe, progress=progress)
        with self.lock:
            self.cached = (time.time(), snapshot)
        return snapshot

    def _own(self, snapshot: dict[str, Any]) -> set[str]:
        host = socket.gethostname()
        return {item["id"] for item in snapshot["containers"] if item["is_self"] or (len(host) >= 12 and item["id"].startswith(host))}

    def _record(self, snapshot: dict[str, Any], reason: str, *, alert: bool = True) -> list[dict[str, Any]]:
        findings = detect(snapshot)
        for item in findings:
            target = target_of(snapshot, item)
            item["target"] = list(target) if target else None
            item["auto"] = bool(target and item["repairable"])
            item["advice"] = advice(snapshot, item)
        blind = {name for name, project in snapshot["projects"].items() if project["state"] != "ok"}
        fresh = self.store.record_scan(findings, host_complete=snapshot["host"]["probe"] == "ok", blind=blind)
        host = snapshot["host"]
        self.store.set_mark("last_scan", {
            "at": time.time(), "reason": reason, "containers": len(snapshot["containers"]), "networks": len(snapshot["networks"]),
            "host": {key: host[key] for key in ("name", "desktop", "probe", "networks", "interfaces")},
            "projects": [{key: item[key] for key in ("name", "state", "detail", "writable")} for item in snapshot["projects"].values()]})
        if alert:
            self._announce(fresh, host["name"])
        return findings

    def scan(self, progress: Progress = quiet, reason: str = "manual", *, alert: bool = True) -> dict[str, Any]:
        progress("conflict_step_scan")
        with self._service() as service:
            self._record(self._snapshot(service, progress), reason, alert=alert)
        return self.counters()

    def _announce(self, conflicts: list[dict[str, Any]], host: str) -> None:
        alerts, now = self.settings["alerts"], time.time()
        for severity_alert, chosen in (("critical", [c for c in conflicts if c["severity"] == "critical"]),
                                       ("new", [c for c in conflicts if c["severity"] != "critical"])):
            visible = [c for c in chosen if not c["latent"] and not self._muted(alerts, host, c["type"], c["application"])
                       and self.store.claim_notice(c["id"], now)]
            if visible:
                self.emit(kind="conflict_detected", status="error" if severity_alert == "critical" else "warning", code="event_" + severity_alert,
                          params={"value": len(visible), "name": ", ".join(dict.fromkeys(f"{c['application']} ({c['resource']})" for c in visible))[:400]},
                          notify=alerts["enabled"] and alerts[severity_alert])

    @staticmethod
    def _muted(alerts: dict[str, Any], host: str, kind: str, application: str) -> bool:
        return kind in alerts["muted_types"] or policy.matches(alerts["muted_applications"], application) or policy.matches(alerts["muted_hosts"], host)

    def _event(self, alert: str, status: str, code: str, target: str, **params: Any) -> None:
        alerts = self.settings["alerts"]
        host = ((self.store.mark("last_scan") or {}).get("host") or {}).get("name", "")
        muted = policy.matches(alerts["muted_applications"], target) or policy.matches(alerts["muted_hosts"], host)
        self.emit(kind="conflict_" + alert, status=status, code=code, params={"name": target, **params}, notify=alerts["enabled"] and alerts[alert] and not muted)

    # Reading --------------------------------------------------------------

    def counters(self) -> dict[str, int]:
        items = self.store.conflicts()
        found = [item for item in items if item["status"] in ACTIVE]
        active = [item for item in found if not item["latent"]]
        return {"total": len(active), "critical": sum(item["severity"] == "critical" for item in active),
                "auto": sum(bool(item.get("auto")) for item in active), "stopped": len(found) - len(active),
                "ignored": sum(item["status"] == "IGNORED" for item in items)}

    def overview(self) -> dict[str, Any]:
        settings, cutoff = self.settings, time.time() - 7 * 86400
        planned = {item["conflict"]: item["at"] for item in self.store.mark("scheduled", [])}
        conflicts = [{**item, "scheduled_at": planned.get(item["id"])} for item in self.store.conflicts()
                     if item["status"] != "RESOLVED" or (item["resolved_at"] or 0) > cutoff]
        operations = self.store.operations(1)
        return {"conflicts": conflicts, "counters": self.counters(), "settings": settings, "last_scan": self.store.mark("last_scan"),
                "next_scan": self._next_scan(settings), "next_repair": self._next_repair(settings), "scheduling": self.scheduling,
                "last_repair": summary(operations[0]) if operations else None,
                "intervention": [summary(item) for item in self.store.operations(100) if item["state"] == "MANUAL_INTERVENTION"]}

    def history(self) -> dict[str, Any]:
        return {"operations": [summary(item) for item in self.store.operations(50)]}

    def operation(self, key: str) -> dict[str, Any]:
        record = self.store.operation(key)
        return {**summary(record), "plan": record["plan"], "events": record["events"]}

    def form(self, conflict: str) -> dict[str, Any]:
        """Current values plus the automatic proposal, for the manual editor."""
        item = self.store.get(conflict)
        with self._service() as service:
            snapshot = self._recent(service)
            target = target_of(snapshot, item)
            if target is None:
                raise ConflictError("manual_unavailable")
            values = current_values(snapshot, target)
            try:
                proposed = propose(snapshot, self.settings, target, [item]) if item["repairable"] else {}
            except ConflictError:
                proposed = {}
        return {"conflict": item, "target": list(target), "current": values, "proposed": proposed}

    def _recent(self, service: Any) -> dict[str, Any]:
        with self.lock:
            if self.cached and time.time() - self.cached[0] < SNAPSHOT_SECONDS:
                return self.cached[1]
        return self._snapshot(service)

    # Planning -------------------------------------------------------------

    def _planner(self, service: Any, snapshot: dict[str, Any]) -> Planner:
        return Planner(service, snapshot, self.settings, own=self._own(snapshot), trusted=self.trusted(), runner=self.runner, binary=self.binary)

    def _groups(self, snapshot: dict[str, Any], wanted: set[str] | None = None) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Repairable conflicts by target. A chosen conflict brings its whole
        target along, because recreating twice would double the downtime."""
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in self.store.conflicts():
            if item["status"] not in ACTIVE - {"REPAIRING"} or not item["repairable"] or (item["latent"] and item["id"] not in (wanted or set())):
                continue
            target = target_of(snapshot, item)
            if target:
                groups.setdefault(target, []).append(item)
        return {target: items for target, items in groups.items() if wanted is None or wanted & {item["id"] for item in items}}

    def _propose(self, service: Any, snapshot: dict[str, Any], groups: dict, progress: Progress = quiet) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        planner, plans, failed = self._planner(service, snapshot), [], []
        for target, conflicts in groups.items():
            progress("conflict_step_plan")
            try:
                plans.append(self.store.save_plan(planner.build(target, propose(snapshot, self.settings, target, conflicts), conflicts, manual=False)))
            except ConflictError as exc:
                failed.append({"target": list(target), "code": exc.code, "params": exc.params})
        return plans, failed

    def plan(self, conflicts: list[str], progress: Progress = quiet) -> dict[str, Any]:
        for key in conflicts:
            self.store.get(key)
        progress("conflict_step_scan")
        with self._service() as service:
            snapshot = self._snapshot(service, progress)
            self._record(snapshot, "plan")
            groups = self._groups(snapshot, set(conflicts))
            if not groups:
                raise ConflictError("nothing_to_repair")
            plans, failed = self._propose(service, snapshot, groups, progress)
        return {"plans": [public_plan(item) for item in plans], "failed": failed}

    def _manual(self, service: Any, snapshot: dict[str, Any], target: Any, edits: Any) -> dict[str, Any]:
        if not isinstance(target, list) or len(target) != 2 or target[0] not in {"compose", "container", "network"} or not isinstance(target[1], str):
            raise ConflictError("edit_invalid", field="target")
        key = (target[0], target[1])
        related = [item for item in self.store.conflicts() if item["status"] in ACTIVE and target_of(snapshot, item) == key]
        return self._planner(service, snapshot).build(key, edits, related, manual=True)

    def validate(self, target: Any, edits: Any) -> dict[str, Any]:
        """Live check of the manual form against the most recent snapshot."""
        with self._service() as service:
            return public_plan(self._manual(service, self._recent(service), target, edits))

    def plan_manual(self, target: Any, edits: Any, progress: Progress = quiet) -> dict[str, Any]:
        progress("conflict_step_scan")
        with self._service() as service:
            snapshot = self._snapshot(service, progress)
            self._record(snapshot, "plan")
            progress("conflict_step_plan")
            return {"plans": [public_plan(self.store.save_plan(self._manual(service, snapshot, target, edits)))], "failed": []}

    # Repair ---------------------------------------------------------------

    def _executor(self, service: Any, snapshot: dict[str, Any] | None = None) -> Executor:
        own = self._own(snapshot) if snapshot else set()
        return Executor(service, self.store, self.settings, self.root, lambda: self._snapshot(service), own=own, trusted=self.trusted(),
                        runner=self.runner, binary=self.binary, cancelled=self.cancelled, health_seconds=self.health_seconds, sleep=self.sleep)

    def _run(self, service: Any, snapshot: dict[str, Any], plan: dict[str, Any], progress: Progress, *, automatic: bool) -> dict[str, Any]:
        name, self.active = plan["target"][1], True
        try:
            record = self._executor(service, snapshot).execute(plan, progress, automatic=automatic)
        except ConflictError as exc:
            self._event("failed", "warning", "event_refused", name, reason=exc.code)
            return {"target": plan["target"], "state": "REFUSED", "ok": False, "error": {"code": exc.code, "params": exc.params}}
        finally:
            self.active = False
        state = record["state"]
        if state == "RESOLVED":
            self._event("repaired", "success", "event_repaired", name)
        elif state == "ROLLED_BACK":
            self._event("rollback", "warning", "event_rolled_back", name, reason=(record.get("error") or {}).get("code", ""))
        elif state == "MANUAL_INTERVENTION":
            self._event("failed", "error", "event_intervention", name)
        elif state != "CANCELLED":
            self._event("failed", "error", "event_failed", name, reason=(record.get("error") or {}).get("code", ""))
        return {**summary(record), "ok": state == "RESOLVED"}

    def execute(self, approvals: list[dict[str, Any]], progress: Progress = quiet) -> dict[str, Any]:
        """Run reviewed plans. High-risk plans need the target name typed in."""
        plans = [self.store.plan(str(item.get("plan"))) for item in approvals]
        self.check_approvals(approvals)
        results = []
        with self._service() as service:
            for plan in plans:
                results.append(self._run(service, self._recent(service), plan, progress, automatic=False))
            progress("conflict_step_rescan")
            self._record(self._snapshot(service), "repair")
        return {"operations": results, "counters": self.counters()}

    def check_approvals(self, approvals: list[dict[str, Any]]) -> None:
        for item in approvals:
            plan = self.store.plan(str(item.get("plan")))
            if plan["blockers"]:
                raise ConflictError("plan_blocked")
            if item.get("confirm") is not True or (plan["risk"] == "HIGH" and str(item.get("typed") or "").strip() != plan["target"][1]):
                raise ConflictError("confirmation_required", name=plan["target"][1])

    def repair_safe(self, progress: Progress = quiet) -> dict[str, Any]:
        """Repair every conflict whose plan is low risk; report the rest."""
        results, skipped = [], []
        with self._service() as service:
            snapshot = self._snapshot(service, progress)
            self._record(snapshot, "repair")
            for target in list(self._groups(snapshot)):
                snapshot = self._snapshot(service)  # Each repair can free or occupy resources.
                group = self._groups(snapshot).get(target)
                if not group:
                    continue
                plans, failed = self._propose(service, snapshot, {target: group}, progress)
                skipped += failed
                for plan in plans:
                    if plan["risk"] == "LOW" and not plan["blockers"] and plan["verified"]:
                        results.append(self._run(service, snapshot, plan, progress, automatic=False))
                    else:
                        code = "auto_blocked" if plan["blockers"] else "auto_risk" if plan["risk"] != "LOW" else "auto_unverified"
                        skipped.append({"target": plan["target"], "code": code, "params": {}})
            self._record(self._snapshot(service), "repair")
        return {"operations": results, "skipped": skipped, "counters": self.counters()}

    def rollback(self, operation: str, progress: Progress = quiet) -> dict[str, Any]:
        with self._service() as service:
            record = self._executor(service).rollback(operation, progress)
            ok = record["state"] == "ROLLED_BACK"
            self._event("rollback", "success" if ok else "error", "event_manual_rollback" if ok else "event_intervention", record["plan"]["target"][1])
            self._record(self._snapshot(service), "rollback")
        return {"operations": [{**summary(record), "ok": ok}], "counters": self.counters()}

    def close_intervention(self, operation: str) -> None:
        """The administrator fixed the application by hand."""
        if self.store.operation(operation)["state"] != "MANUAL_INTERVENTION":
            raise ConflictError("state_invalid")
        self.store.advance(operation, "FAILED", "intervention_closed")

    def cancel(self, key: str) -> None:
        """Drop an unused plan, or stop an operation that has not changed anything yet."""
        if self.store.drop_plan(key):
            return
        record = self.store.operation(key)
        if record["state"] not in SAFE_TO_DROP:
            raise ConflictError("cancel_too_late")
        self.cancelled.add(key)

    def needs_recovery(self) -> bool:
        """True when a previous process stopped in the middle of a repair."""
        return not self.active and bool(self.store.unfinished())

    def recover(self, progress: Progress = quiet) -> dict[str, Any]:
        with self._service() as service:
            records = self._executor(service).recover(progress)
        for record in records:
            ok = record["state"] != "MANUAL_INTERVENTION"
            self._event("rollback" if ok else "failed", "warning" if ok else "error", "event_recovered" if ok else "event_intervention", record["plan"]["target"][1])
        return {"operations": [{**summary(item), "ok": item["state"] != "MANUAL_INTERVENTION"} for item in records]}

    # Conflict status ------------------------------------------------------

    def set_status(self, conflict: str, status: str) -> None:
        if status not in {"OPEN", "ACKNOWLEDGED", "IGNORED"}:
            raise ConflictError("state_invalid")
        if self.store.get(conflict)["status"] in {"REPAIRING", "RESOLVED"}:
            raise ConflictError("state_invalid")
        self._unschedule(conflict)
        self.store.set_status([conflict], status)

    def _unschedule(self, conflict: str) -> None:
        self.store.set_mark("scheduled", [item for item in self.store.mark("scheduled", []) if item["conflict"] != conflict])

    def schedule_repair(self, conflict: str, at: Any) -> None:
        """One repair at a chosen time. High-risk plans still wait for a person."""
        item = self.store.get(conflict)
        if not self.scheduling:
            raise ConflictError("schedule_unavailable")
        if not item.get("auto") or item["status"] not in ACTIVE - {"REPAIRING"}:
            raise ConflictError("manual_unavailable")
        if type(at) not in {int, float} or not time.time() < at < time.time() + 90 * 86400:
            raise ConflictError("schedule_invalid", field="at")
        self._unschedule(conflict)
        self.store.set_mark("scheduled", [*self.store.mark("scheduled", []), {"conflict": conflict, "at": float(at)}])
        self.store.set_status([conflict], "SCHEDULED")

    # Scheduler ------------------------------------------------------------

    def _claim_time(self, name: str, schedule: dict[str, Any], now: float) -> dict[str, Any]:
        """Next run, stored so that a restart neither repeats nor loses it."""
        mark, version = self.store.mark(name), digest(schedule)
        if not mark or mark["version"] != version:
            mark = {"version": version, "at": policy.next_due(schedule, now) if schedule["enabled"] else None}
            self.store.set_mark(name, mark)
        return mark

    def _next_scan(self, settings: dict[str, Any]) -> float | None:
        if not self.scheduling:
            return None
        times = [self._claim_time("next_scan", settings["scan_schedule"], time.time())["at"]]
        if settings["detection"] and settings["periodic"]["enabled"]:
            times.append((self.store.mark("last_scan") or {}).get("at", time.time()) + settings["periodic"]["hours"] * 3600)
        return min((value for value in times if value), default=None)

    def _next_repair(self, settings: dict[str, Any]) -> float | None:
        if not self.scheduling:
            return None
        times = [item["at"] for item in self.store.mark("scheduled", [])]
        if settings["automation"]["mode"] != "off":
            times += [self._claim_time("next_repair", settings["automation"]["schedule"], time.time())["at"], self.store.mark("after_updates")]
        return min((value for value in times if value), default=None)

    def updates_finished(self, now: float | None = None) -> None:
        """Called after container updates: rescan soon and queue the follow-up."""
        now, settings = time.time() if now is None else now, self.settings
        self.startup_scan = True
        if settings["automation"]["mode"] != "off" and settings["automation"]["after_updates"]:
            self.store.set_mark("after_updates", now + settings["automation"]["delay_minutes"] * 60)

    def next_job(self, now: float) -> tuple[str, Callable[[Progress], Any]] | None:
        """The one job that is due. Times are claimed when the job starts."""
        if not self.scheduling or now < self.retry_at:
            return None
        job = self._due_job(now)
        return (job[0], self._background(job[1])) if job else None

    def _background(self, work: Callable[[Progress], Any]) -> Callable[[Progress], Any]:
        """Docker may be down for a while; wait instead of failing every few seconds."""
        def run(progress: Progress = quiet) -> Any:
            result = _guard(work)(progress)
            self.retry_at = time.time() + RETRY_SECONDS if "error_code" in result else 0.0
            return result
        return run

    def _due_job(self, now: float) -> tuple[str, Callable[[Progress], Any]] | None:
        if self.needs_recovery():
            return "conflict_recovery", self.recover
        settings = self.settings
        if any(item["at"] <= now for item in self.store.mark("scheduled", [])):
            return "conflict_schedule", lambda progress: self._run_scheduled(now, progress)
        auto = settings["automation"]
        if auto["mode"] != "off":
            after = self.store.mark("after_updates")
            due = self._claim_time("next_repair", auto["schedule"], now)["at"]
            if (after and after <= now) or (due and due <= now):
                return "conflict_schedule", lambda progress: self._run_automation(now, progress)
        due = self._claim_time("next_scan", settings["scan_schedule"], now)["at"]
        periodic = (self.store.mark("last_scan") or {}).get("at", 0) + settings["periodic"]["hours"] * 3600
        if (due and due <= now) or (settings["detection"] and (self.startup_scan or (settings["periodic"]["enabled"] and periodic <= now))):
            return "conflict_scan", lambda progress: self._run_scan(now, progress)
        return None

    def _advance_time(self, name: str, schedule: dict[str, Any], now: float) -> float | None:
        """Claim a due time before the work starts and return it."""
        mark = self._claim_time(name, schedule, now)
        if not mark["at"] or mark["at"] > now:
            return None
        self.store.set_mark(name, {**mark, "at": policy.next_due(schedule, now)})
        return mark["at"]

    def _run_scan(self, now: float, progress: Progress) -> dict[str, Any]:
        """Background diagnosis. It never blocks other work, so a change made meanwhile voids it."""
        reason = "scheduled" if self._advance_time("next_scan", self.settings["scan_schedule"], now) else "startup" if self.startup_scan else "periodic"
        self.startup_scan, changes = False, self.changes()
        with self._service() as service:
            snapshot = self._snapshot(service, progress)
            if self.changes() != changes:
                self.startup_scan = True  # Containers changed while they were read. Scan again.
                with self.lock:
                    self.cached = None
                return {"superseded": True}
            self._record(snapshot, reason)
        return self.counters()

    def _run_scheduled(self, now: float, progress: Progress) -> dict[str, Any]:
        items = self.store.mark("scheduled", [])
        due = [item["conflict"] for item in items if item["at"] <= now]
        self.store.set_mark("scheduled", [item for item in items if item["at"] > now])
        self.store.set_status([key for key in due if self.store.get(key)["status"] == "SCHEDULED"], "OPEN")
        with self._service() as service:
            snapshot = self._snapshot(service, progress)
            self._record(snapshot, "scheduled")
            active = {key for key in due if self.store.get(key)["status"] in ACTIVE}
            plans, failed = self._propose(service, snapshot, self._groups(snapshot, active), progress)
            results = []
            for plan in plans:
                if plan["blockers"] or plan["risk"] == "HIGH":
                    self._event("plan", "warning", "event_plan", plan["target"][1], risk=plan["risk"])
                else:
                    results.append(self._run(service, snapshot, plan, progress, automatic=True))
            self._record(self._snapshot(service), "repair")
        return {"operations": results, "skipped": failed, "counters": self.counters()}

    def _run_automation(self, now: float, progress: Progress) -> dict[str, Any]:
        settings = self.settings
        auto = settings["automation"]
        due = self._advance_time("next_repair", auto["schedule"], now)
        after = self.store.mark("after_updates")
        if after and after <= now:
            self.store.set_mark("after_updates", None)
        else:
            after = None
        started, window = max(filter(None, (due, after)), default=now), auto["window_minutes"] * 60
        late = now > started + (window or MISSED_SECONDS)
        results, skipped = [], []
        with self._service() as service:
            progress("conflict_step_scan")
            snapshot = self._snapshot(service, progress)
            self._record(snapshot, "automation", alert=auto["mode"] != "diagnose")
            if auto["mode"] in {"diagnose", "notify"}:
                return {"operations": [], "counters": self.counters()}
            if late:
                # The panel was off during the maintenance window; do not repair at a random hour.
                self._event("failed", "warning", "event_window_missed", snapshot["host"]["name"])
                return {"operations": [], "counters": self.counters()}
            for target in list(self._groups(snapshot)):
                if len(results) >= auto["max_repairs"] or (window and time.time() >= started + window):
                    break
                snapshot = self._snapshot(service) if results else snapshot
                group = self._groups(snapshot).get(target)
                if not group or not policy.selected(auto, target[1]):
                    continue
                if max(item["attempts"] for item in group) >= auto["max_attempts"]:
                    skipped.append({"target": list(target), "code": "auto_attempts", "params": {}})
                    continue
                plans, failed = self._propose(service, snapshot, {target: group}, progress)
                skipped += failed
                for plan in plans:
                    reasons = automation_reasons(plan, settings)
                    if not reasons:
                        results.append(self._run(service, snapshot, plan, progress, automatic=True))
                        continue
                    skipped.append({"target": plan["target"], "code": reasons[0] if auto["mode"] != "plan" else "auto_plan_only", "params": {}})
                    self._announce_plan(plan)
            if results:
                self._record(self._snapshot(service), "repair")
        return {"operations": results, "skipped": skipped, "counters": self.counters()}

    def _announce_plan(self, plan: dict[str, Any]) -> None:
        """Tell about a waiting plan once per set of conflicts and per day."""
        known = {key: at for key, at in self.store.mark("announced_plans", {}).items() if at > time.time() - 86400}
        key = digest(sorted(plan["conflicts"]))[:20]
        if key not in known:
            self._event("plan", "warning", "event_plan", plan["target"][1], risk=plan["risk"])
        self.store.set_mark("announced_plans", {**known, key: known.get(key, time.time())})

    # Updates --------------------------------------------------------------

    def update_blocks(self, progress: Progress = quiet) -> dict[str, dict[str, Any]]:
        """Containers whose confirmed conflict would make a recreation fail."""
        if not self.settings["detection"]:
            return {}
        try:
            self.scan(progress, "update")
        except Exception as exc:
            LOG.warning("Conflict diagnosis before updates is unavailable (%s).", type(exc).__name__)
            return {}
        return {item["container"]: item for item in self.store.conflicts()
                if item["status"] in ACTIVE and item["container"] and not item["latent"] and item["type"] in {"port", "static_ip", "missing_network"}}


class _Client:
    """Close Docker clients that were opened only for this call."""

    def __init__(self, service: Any, close: bool) -> None:
        self.service, self.close = service, close

    def __enter__(self) -> Any:
        return self.service

    def __exit__(self, *_error: Any) -> None:
        if self.close:
            self.service.client.close()


def advice(snapshot: dict[str, Any], conflict: dict[str, Any]) -> str:
    """Why DCC cannot repair this by itself, or what a person should check."""
    if conflict["subject"] == "daemon":
        return "advice_daemon"
    if conflict["type"] == "missing_network" and conflict["container"]:
        return "advice_network_removed"  # Docker looks for the old network ID, so a new network is not enough.
    project = snapshot["projects"].get(conflict["project"]) if conflict["project"] else None
    if conflict["project"] and (project is None or project["state"] == "unreachable"):
        return "advice_unreachable"
    if project and conflict["repairable"] and not project["writable"]:
        return "advice_readonly"
    return "" if conflict["repairable"] else "advice_" + conflict["type"]


def summary(record: dict[str, Any]) -> dict[str, Any]:
    plan = record["plan"]
    return {"id": record["id"], "target": plan["target"], "state": record["state"], "created": record["created"], "updated": record["updated"],
            "automatic": record.get("automatic", False), "manual": plan["manual"], "risk": plan["risk"], "changes": plan["changes"],
            "error": record.get("error"), "rollback_error": record.get("rollback_error"), "notes": record.get("notes", []),
            "can_rollback": record["state"] in {"RESOLVED", "MANUAL_INTERVENTION"}, "finished": record["state"] in FINISHED}


ID = re.compile(r"[0-9a-f]{16,40}")


class ConflictApi:
    """Transport-neutral API shared by both panels.

    ``read`` never changes anything. ``act`` returns either a finished result or
    a job for the caller's queue; authentication and permissions stay with the caller.
    """

    # What each action needs, in terms a host application can map to its own roles.
    ACTIONS = {"scan": "read", "validate": "read", "plan": "read", "manual": "read", "cancel": "repair", "status": "repair", "schedule": "repair",
               "execute": "repair", "safe": "repair", "rollback": "repair", "close": "repair", "settings": "configure"}

    def __init__(self, manager: ConflictManager) -> None:
        self.manager = manager

    def read(self, view: str, key: str = "") -> dict[str, Any]:
        if view == "overview":
            return self.manager.overview()
        if view == "history":
            return self.manager.history()
        if view in {"operation", "form"}:
            return getattr(self.manager, view)(_identifier(key))
        raise ConflictError("action_unknown")

    def act(self, action: str, payload: Any) -> dict[str, Any] | tuple[str, Callable[[Progress], Any]]:
        manager = self.manager
        if action not in self.ACTIONS:
            raise ConflictError("action_unknown")
        if not isinstance(payload, dict):
            raise ConflictError("edit_invalid", field="payload")
        if action == "scan":
            return "conflict_scan", _guard(lambda progress: manager.scan(progress))
        if action == "plan":
            keys = payload.get("conflicts")
            if not isinstance(keys, list) or not 1 <= len(keys) <= 50:
                raise ConflictError("edit_invalid", field="conflicts")
            keys = [_identifier(key) for key in keys]
            return "conflict_plan", _guard(lambda progress: manager.plan(keys, progress))
        if action == "manual":
            return "conflict_plan", _guard(lambda progress: manager.plan_manual(payload.get("target"), payload.get("changes"), progress))
        if action == "validate":
            return {"plan": manager.validate(payload.get("target"), payload.get("changes"))}
        if action == "execute":
            approvals = payload.get("plans")
            if not isinstance(approvals, list) or not 1 <= len(approvals) <= 20 or not all(isinstance(item, dict) for item in approvals):
                raise ConflictError("edit_invalid", field="plans")
            manager.check_approvals(approvals)
            return "conflict_repair", _guard(lambda progress: manager.execute(approvals, progress))
        if action == "safe":
            if payload.get("confirm") is not True:
                raise ConflictError("confirmation_required", name="")
            return "conflict_repair", _guard(manager.repair_safe)
        if action == "rollback":
            key = _identifier(payload.get("operation"))
            if payload.get("confirm") is not True:
                raise ConflictError("confirmation_required", name="")
            return "conflict_rollback", _guard(lambda progress: manager.rollback(key, progress))
        if action == "settings":
            return {"settings": manager.save_settings(payload.get("settings"))}
        if action == "cancel":
            manager.cancel(_identifier(payload.get("id")))
        elif action == "close":
            manager.close_intervention(_identifier(payload.get("operation")))
        elif action == "status":
            manager.set_status(_identifier(payload.get("conflict")), str(payload.get("status")))
        else:
            manager.schedule_repair(_identifier(payload.get("conflict")), payload.get("at"))
        return manager.overview()


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ConflictError("edit_invalid", field="id")
    return value


def _guard(work: Callable[[Progress], Any]) -> Callable[[Progress], Any]:
    """Jobs report expected refusals as data, so the panel can explain them."""
    def run(progress: Progress = quiet) -> Any:
        try:
            return work(progress)
        except ConflictError as exc:
            return {"error_code": exc.code, "error_params": exc.params}
        except Exception as exc:
            reference = uuid.uuid4().hex[:8]
            LOG.exception("Conflict job failed (%s).", reference)
            return {"error_code": "internal", "error_params": {"detail": f"{type(exc).__name__} {reference}"}}
    return run
