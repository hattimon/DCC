"""Password-protected web panel for selected Docker image updates."""

from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import json
import logging
import os
import posixpath
import shlex
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

import docker
from flask import Flask, jsonify, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from updater import UpdateService, normalized_repository
from i18n import localize_payload, strings, translate_text
from scheduler import ScheduleStore, validate_config
from reports import ReportStore
from notifications import NotificationService
from registry_access import RegistryAccessStore
from compose_manager import SafeComposeManager
from compose_config import ComposeBlocked
from conflicts import ConflictError, ConflictManager
from conflicts.manager import ConflictApi
from conflicts.texts import catalogue as conflict_catalogue, message as conflict_message
from cinema_windows import export_script as export_windows_cinema_script
from image_identity import sha256
from file_storage import atomic_write as _atomic_write

UPDATER_VERSION = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()
SESSION_SECONDS = 8 * 60 * 60


class JobManager:
    def __init__(self, on_complete=None) -> None:
        self.changes = 0  # Started jobs that may change containers.
        self._lock = threading.RLock()
        self.instance = secrets.token_urlsafe(12)
        self.on_complete = on_complete
        self.mutation_guard = None
        self.panel_guard = None
        self.recovery_guard = None
        self._history: dict[str, dict[str, Any]] = {}
        self._state: dict[str, Any] = {"id": None, "instance": self.instance, "kind": None, "status": "idle", "progress": "", "results": []}

    def snapshot(self, job_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = self._state if job_id is None or self._state["id"] == job_id else self._history.get(job_id)
            if state is None:
                raise KeyError(job_id)
            return json.loads(json.dumps(state))

    def start(self, kind: str, work: Callable[[Callable[[str], None]], Any]) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self._state["status"] in {"queued", "running"}:
                return False, self.snapshot()
            if kind in {'update', 'auto_update', 'self_update', 'schedule', 'compose_execute', 'compose_schedule',
                        'conflict_repair', 'conflict_rollback', 'conflict_schedule', 'conflict_recovery'}:
                if self.panel_guard and self.panel_guard():
                    return False, {**self.snapshot(), 'error': 'Trwa aktualizacja panelu.'}
                if kind != 'conflict_recovery' and self.recovery_guard and self.recovery_guard():
                    return False, {**self.snapshot(), 'error': 'conflict_step_recovery'}
                if kind not in {'compose_schedule', 'conflict_recovery'} and self.mutation_guard and self.mutation_guard():
                    return False, {**self.snapshot(), 'error': 'compose_admin_intervention'}
                self.changes += 1
            if self._state["id"]:
                self._history[self._state["id"]] = self.snapshot()
                if len(self._history) > 20:
                    self._history.pop(next(iter(self._history)))
            job_id = secrets.token_urlsafe(12)
            self._state = {
                "id": job_id,
                "instance": self.instance,
                "kind": kind,
                "status": "queued",
                "progress": "Zadanie oczekuje na wykonanie.",
                "results": [],
                "started_at": time.time(),
            }

        def progress(message: str) -> None:
            with self._lock:
                if self._state.get("id") == job_id:
                    self._state["status"] = "running"
                    self._state["progress"] = str(message)[:300]

        def run() -> None:
            progress("Uruchamianie zadania…")
            try:
                result = work(progress)
                completed = {"status": "done", "progress": "Gotowe.", "results": result or []}
            except Exception as exc:
                completed = {"status": "error", "progress": f"Zadanie nie powiodło się ({type(exc).__name__}).", "results": []}
            try:
                if self.on_complete:
                    self.on_complete({**self.snapshot(job_id), **completed})
            except Exception:
                logging.getLogger(__name__).exception("Could not record completed updater job.")
            finally:
                # Readers and subsequent jobs can rely on the report having been handled.
                with self._lock:
                    if self._state.get("id") == job_id:
                        self._state.update(completed)

        threading.Thread(target=run, name=f"dcc-updater-{kind}", daemon=True).start()
        return True, self.snapshot()


class AdminSessions:
    """Revocable cookie sessions for the existing single administrator login."""

    def __init__(self, path: Path, password_path: Path) -> None:
        self.path, self.password_path = path, password_path
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, password_id TEXT, expires REAL)')

    @staticmethod
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def issue(self, password_hash: str) -> str:
        token = secrets.token_urlsafe(32)
        now, password_id = time.time(), self.digest(password_hash)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM sessions WHERE expires<=?', (now,))
            db.execute('DELETE FROM sessions WHERE token IN (SELECT token FROM sessions ORDER BY expires DESC LIMIT -1 OFFSET 127)')
            db.execute('INSERT INTO sessions VALUES (?,?,?)', (self.digest(token), password_id, now + SESSION_SECONDS))
        return token

    def valid(self, token: str) -> bool:
        if not isinstance(token, str) or len(token) != 43:
            return False
        password_id = self.digest(self.password_path.read_text(encoding='utf-8').strip())
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT 1 FROM sessions WHERE token=? AND password_id=? AND expires>?',
                              (self.digest(token), password_id, time.time())).fetchone() is not None

    def revoke(self, token: str) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM sessions WHERE token=?', (self.digest(token),))


class AutoUpdateStore:
    """Persist opt-in startup updates by stable container name and image repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Nieprawidłowy format ustawień automatycznych aktualizacji.")
        containers = payload.get("containers", {})
        if not isinstance(containers, dict):
            raise ValueError("Nieprawidłowy format ustawień automatycznych aktualizacji.")
        return {
            str(name): str(repository)
            for name, repository in containers.items()
            if isinstance(name, str) and isinstance(repository, str) and name and repository
        }

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            try:
                return self._read()
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "Could not read DCC updater startup-update settings (%s); automatic updates are treated as disabled.",
                    type(exc).__name__,
                )
                return {}

    def is_enabled(self, name: str, image: str) -> bool:
        repository = normalized_repository(image) if image else ""
        return bool(repository and self.snapshot().get(name) == repository)

    def set(self, name: str, image: str, enabled: bool) -> dict[str, str]:
        with self._lock:
            containers = self._read()
            if enabled:
                repository = normalized_repository(image)
                if not name or not image or not repository:
                    raise ValueError("Nie można zapisać automatycznej aktualizacji bez nazwy i obrazu kontenera.")
                containers[name] = repository
            else:
                containers.pop(name, None)
            _atomic_write(
                self.path,
                json.dumps({"schema": 1, "containers": containers}, ensure_ascii=False, indent=2) + "\n",
            )
            return containers


def create_app(
    data_dir: str | Path | None = None,
    service_factory: Callable[[], UpdateService] | None = None,
    *,
    print_credentials: bool = True,
    startup_auto_updates: bool = False,
    startup_self_update: bool = False,
    start_scheduler: bool = False,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    data_path = Path(data_dir or os.environ.get("DCC_UPDATER_DATA", "/data"))
    data_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    password_path = data_path / "admin_password_hash"
    secret_path = data_path / "secret_key"
    auto_update_store = AutoUpdateStore(data_path / "auto_update_containers.json")
    registry_access = RegistryAccessStore(data_path / "registry_credentials.json")
    app.extensions['dcc_updater_registry_access'] = registry_access
    language_path = data_path / "language"
    language_lock = threading.RLock()
    preferences_path = data_path / "preferences.json"
    preferences_lock = threading.RLock()
    preferences = {"theme": "red", "sounds_enabled": True, "sound_style": "soft", "show_unavailable": False}
    themes = ("red", "green", "blue", "navy", "violet", "amber")
    sound_styles = ("soft", "chime", "digital")
    try:
        saved_preferences = json.loads(preferences_path.read_text(encoding="utf-8"))
        if isinstance(saved_preferences, dict):
            if saved_preferences.get("theme") in themes:
                preferences["theme"] = saved_preferences["theme"]
            if isinstance(saved_preferences.get("sounds_enabled"), bool):
                preferences["sounds_enabled"] = saved_preferences["sounds_enabled"]
            if isinstance(saved_preferences.get("show_unavailable"), bool):
                preferences["show_unavailable"] = saved_preferences["show_unavailable"]
            if saved_preferences.get("sound_style") in sound_styles:
                preferences["sound_style"] = saved_preferences["sound_style"]
    except (OSError, ValueError, TypeError):
        pass
    infrastructure_lock = threading.RLock()
    infrastructure_cache = {"expires": 0, "result": {"available": False}}

    def current_language() -> str:
        selected = session.get("language")
        if selected in {"en", "pl"}:
            return selected
        try:
            saved = language_path.read_text(encoding="utf-8").strip()
        except OSError:
            saved = "en"
        return saved if saved in {"en", "pl"} else "en"

    @app.context_processor
    def language_context():
        language = current_language()
        with preferences_lock:
            appearance = dict(preferences)
        return {"lang": language, "ui": strings(language), "translate": lambda text: translate_text(text, language),
                "preferences": appearance, "themes": themes, "sound_styles": sound_styles,
                "updater_version": UPDATER_VERSION, "conflict_texts": conflict_catalogue(language)}

    if not secret_path.exists():
        _atomic_write(secret_path, secrets.token_urlsafe(48))
    app.config.update(
        SECRET_KEY=secret_path.read_text(encoding="utf-8").strip(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=os.environ.get("DCC_UPDATER_SECURE_COOKIE", "0") == "1",
        MAX_CONTENT_LENGTH=16 * 1024,
        PERMANENT_SESSION_LIFETIME=SESSION_SECONDS,
    )

    initial_password = None
    if not password_path.exists():
        initial_password = secrets.token_urlsafe(18)
        _atomic_write(password_path, generate_password_hash(initial_password, method="scrypt"))
        if print_credentials:
            print(f"DCC_UPDATER_INITIAL_CREDENTIALS username=admin password={initial_password}", flush=True)
    admin_sessions = AdminSessions(data_path / 'admin_sessions.sqlite3', password_path)
    password_lock = threading.Lock()

    report_store = ReportStore(data_path / "reports.json")
    notifier = NotificationService(data_path / "notifications.json", report_store)
    report_store.on_event = notifier.enqueue

    def job_completed(job: dict[str, Any]) -> None:
        report_store.record_job(job)
        results = job.get("results")
        updated = isinstance(results, dict) and any(item.get("ok") for item in results.get("updates") or [])
        if updated or (job["kind"] in {"compose_execute", "compose_schedule"} and job["status"] == "done"):
            conflict_manager.updates_finished()

    manager = JobManager(on_complete=job_completed)
    app.extensions["dcc_updater_reports"] = report_store
    app.extensions["dcc_updater_notifications"] = notifier
    schedule_store = ScheduleStore(data_path / "schedule.json")
    app.extensions["dcc_updater_schedule"] = schedule_store
    app.extensions["dcc_updater_jobs"] = manager
    app.extensions["dcc_updater_data_dir"] = data_path
    app.extensions["dcc_updater_initial_password"] = initial_password
    app.extensions["dcc_updater_sessions"] = admin_sessions
    app.extensions["dcc_updater_auto_updates"] = auto_update_store
    startup_lock = threading.RLock()
    startup_state = {
        "scheduled": startup_auto_updates or startup_self_update,
        "auto_updates_pending": startup_auto_updates,
        "awaiting_panel_decision": False,
    }
    scan_cache_lock = threading.RLock()
    scan_cache_path = data_path / "last_scan.json"
    scan_settings_path = data_path / "scan_settings.json"
    scan_settings = {"auto_scan_on_refresh": False}
    try:
        saved_settings = json.loads(scan_settings_path.read_text(encoding="utf-8"))
        if isinstance(saved_settings, dict):
            scan_settings["auto_scan_on_refresh"] = saved_settings.get("auto_scan_on_refresh") is True
    except (OSError, ValueError, TypeError):
        pass
    scan_cache: dict[str, Any] = {"containers": [], "scanned_at": None}
    try:
        saved_scan = json.loads(scan_cache_path.read_text(encoding="utf-8"))
        timestamp = saved_scan.get("scanned_at") if isinstance(saved_scan, dict) else None
        saved_containers = saved_scan.get("containers") if isinstance(saved_scan, dict) else None
        if (isinstance(timestamp, (int, float)) and 0 < timestamp < 1e12
                and isinstance(saved_containers, list) and all(isinstance(item, dict) for item in saved_containers)):
            scan_cache.update(containers=saved_containers, scanned_at=timestamp)
    except (OSError, ValueError, TypeError):
        pass

    def remember_scan(results: list[dict[str, Any]], *, partial: bool = False) -> list[dict[str, Any]]:
        with scan_cache_lock:
            checked_at = time.time()
            for item in results:
                item.setdefault("checked_at", checked_at)
            if partial:
                previous = {item.get("id"): item for item in scan_cache["containers"]}
                for item in results:
                    if item.get("missing") and item["id"] in previous:
                        item["name"] = previous[item["id"]].get("name", item["name"])
                    previous[item["id"]] = item
                saved = list(previous.values())
            else:
                saved = results
            scan_cache.update(containers=json.loads(json.dumps(saved)), scanned_at=checked_at)
            try:
                _atomic_write(scan_cache_path, json.dumps(scan_cache, ensure_ascii=False))
            except OSError:
                logging.getLogger(__name__).warning("Could not persist the last scan; retaining it in memory.")
        return results

    def finish_startup(result: dict[str, Any]) -> dict[str, Any]:
        with startup_lock:
            startup_state["auto_updates_pending"] = False
        return result

    def get_service() -> UpdateService:
        if service_factory:
            return service_factory()
        try:
            docker_timeout = max(30, min(int(os.environ.get("DCC_UPDATER_DOCKER_TIMEOUT", "180")), 600))
        except ValueError:
            docker_timeout = 180
        client = docker.from_env(timeout=docker_timeout)
        return UpdateService(client, wait_seconds=int(os.environ.get("DCC_UPDATER_HEALTH_TIMEOUT", "60")), registry_auth_loader=registry_access.for_image, backup_directory=data_path / "web-backups")

    compose_manager = SafeComposeManager(data_path, get_service, report_store)
    app.extensions['dcc_updater_compose'] = compose_manager
    manager.mutation_guard = compose_manager.store.requires_intervention

    def conflict_event(*, kind: str, status: str, code: str, params: dict[str, Any], notify: bool) -> None:
        text = {language: conflict_message(code, language, params) for language in ("en", "pl")}
        report_store.append(kind, status, message=text["pl"], text=text, notify=notify)

    def trusted_projects() -> set[str]:
        return {path.parent.name for path in compose_manager.trust_root.glob("*/approval.json")}

    conflict_manager = ConflictManager(data_path, get_service, emit=conflict_event, trusted=trusted_projects,
                                       close_clients=service_factory is None)
    conflict_api = ConflictApi(conflict_manager)
    app.extensions["dcc_updater_conflicts"] = conflict_manager
    manager.recovery_guard = conflict_manager.needs_recovery

    def update_containers(service: UpdateService, ids: list[str], progress: Callable[[str], None], *, automatic: bool = False) -> list[dict[str, Any]]:
        """Diagnose first: recreating a container with a conflict would only stop it."""
        blocks = conflict_manager.update_blocks(progress)
        skipped = []
        if blocks:
            names = {str(item["id"]): item["name"] for item in service.inventory()}
            for container_id in [value for value in ids if names.get(value) in blocks]:
                conflict = blocks[names[container_id]]
                text = {language: conflict_message("update_skipped", language, conflict) for language in ("en", "pl")}
                skipped.append({"name": names[container_id], "ok": False, "result": text["pl"], "text": text})
                ids = [value for value in ids if value != container_id]
        return skipped + (service.update_selected(ids, progress, **({"automatic": True} if automatic else {})) if ids else [])

    def panel_handoff_pending(now: float | None = None) -> bool:
        if not report_store.panel_pending():
            return False
        try:
            status = get_service().panel_update_status()
            return bool(report_store.panel_check(status, now=now).get("update_pending"))
        except Exception:
            return True

    manager.panel_guard = panel_handoff_pending

    def annotate_auto_update_state(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        enabled = auto_update_store.snapshot()
        for item in results:
            name = str(item.get("name") or "")
            image = str(item.get("current_image") or "")
            repository = normalized_repository(image) if image else ""
            auto_supported = item.get("auto_update_supported", item.get("supported", False))
            item["auto_update_on_startup"] = bool(
                auto_supported and name and repository and enabled.get(name) == repository
            )
        return results

    def run_startup_auto_updates(
        progress: Callable[[str], None], *, skip_panel_check: bool = False, scan_all: bool = False,
    ) -> dict[str, Any]:
        service = None
        deadline = time.monotonic() + max(30, min(int(os.environ.get("DCC_UPDATER_DOCKER_WAIT", "180")), 600))
        while True:
            try:
                service = get_service()
                ping = getattr(service.client, "ping", None)
                if callable(ping):
                    ping()
                else:
                    service.client.containers.list(all=True, ignore_removed=True)
                break
            except Exception as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Docker nie uruchomił się przed upływem limitu oczekiwania.") from exc
                progress("Oczekiwanie na gotowość Docker po restarcie hosta…")
                time.sleep(3)

        if startup_self_update and not skip_panel_check:
            try:
                self_update = report_store.panel_check(service.check_self_update(progress))
                if self_update.get("update_available") and not (self_update.get("retry_required") or self_update.get("update_pending")):
                    with startup_lock:
                        startup_state["awaiting_panel_decision"] = True
                    progress("Dostępna aktualizacja panelu. Otwórz panel i wybierz Aktualizuj albo Nie teraz.")
                    return {
                        "self_update": self_update,
                        "awaiting_panel_decision": True,
                        "updates": [],
                        "containers": [],
                    }
                elif not self_update.get("checked"):
                    progress(self_update.get("message", "Nie udało się sprawdzić aktualizacji panelu; obecny panel działa dalej."))
            except Exception as exc:
                progress(f"Nie udało się sprawdzić aktualizacji panelu ({type(exc).__name__}); obecny panel działa dalej.")

        if not startup_auto_updates and not scan_all:
            return finish_startup({"updates": [], "containers": []})

        enabled = auto_update_store.snapshot() if startup_auto_updates else {}
        if not enabled and not scan_all:
            progress("Panel sprawdzony; automatyczne aktualizacje innych kontenerów nie są włączone.")
            return finish_startup({"updates": [], "containers": []})

        scanned = service.scan(progress)

        by_name = {str(item.get("name") or ""): item for item in scanned}
        queued: list[dict[str, Any]] = []
        for name, repository in enabled.items():
            item = by_name.get(name)
            if not item or normalized_repository(str(item.get("current_image") or "")) != repository:
                continue
            if item.get("auto_update_supported", item.get("supported")) and item.get("update_available"):
                queued.append(item)

        if not queued:
            progress("Kolejka automatyczna zakończona: brak dostępnych aktualizacji.")
            return finish_startup({"updates": [], "containers": remember_scan(annotate_auto_update_state(scanned))})

        progress(f"Kolejka automatyczna: {len(queued)} kontenerów; aktualizacja po jednym kontenerze naraz.")
        outcomes = update_containers(service, [str(item["id"]) for item in queued], progress, automatic=True)
        progress("Kolejka zakończona. Ponowne skanowanie kontenerów…")
        updated = remember_scan(annotate_auto_update_state(service.scan(progress)))
        return finish_startup({"updates": outcomes, "containers": updated})

    def schedule_startup_auto_updates() -> threading.Thread:
        try:
            default_delay = "0" if startup_self_update else "12"
            delay = max(0, min(int(os.environ.get(
                "DCC_UPDATER_SELF_UPDATE_STARTUP_DELAY" if startup_self_update else "DCC_UPDATER_STARTUP_DELAY",
                default_delay,
            )), 300))
        except ValueError:
            delay = 0 if startup_self_update else 12

        def wait_for_queue() -> None:
            time.sleep(delay)
            def startup_work(progress):
                with startup_lock:
                    if not startup_state["scheduled"]:
                        return {"updates": [], "containers": []}
                    startup_state["scheduled"] = False
                    if schedule_store.snapshot()["pending"]:
                        startup_state["auto_updates_pending"] = False
                        return {"updates": [], "containers": []}
                return run_startup_auto_updates(progress)

            while True:
                with startup_lock:
                    if not startup_state["scheduled"]:
                        return
                started, _state = manager.start("auto_update", startup_work)
                if started:
                    return
                # Startup work waits behind any scan or manual update already in progress.
                time.sleep(1)

        thread = threading.Thread(target=wait_for_queue, name="dcc-updater-startup-queue", daemon=True)
        thread.start()
        return thread

    def run_scheduled_work(progress, now: float) -> dict[str, Any]:
        pending = schedule_store.snapshot()["pending"]
        if pending:
            if pending["phase"] != "awaiting_restart":
                schedule_store.finish("error", "Poprzednie wykonanie harmonogramu zostało przerwane; nie ponowiono zmian kontenerów.")
                return {"updates": [], "ok": False, "message": schedule_store.snapshot()["last_run"]["message"]}
            previous = report_store.panel_attempt(pending.get("expected_image"))
            if previous and previous.get("status") == "error":
                schedule_store.finish("error", previous["message"])
                return {"updates": [], "ok": False, "message": previous["message"]}
            if now >= pending.get("deadline", 0):
                schedule_store.finish("error", "Panel nie zakończył aktualizacji w terminie. Kontenerów nie zaktualizowano.")
                return {"updates": [], "ok": False, "message": schedule_store.snapshot()["last_run"]["message"]}
            service = get_service()
            panel = service._find_self_container()
            attrs = getattr(panel, "attrs", {})
            health = (attrs.get("State") or {}).get("Health") or {}
            if (attrs.get("Image") != pending.get("expected_image")
                    or (attrs.get("State") or {}).get("Status") != "running"
                    or (health and health.get("Status") != "healthy")):
                return {"updates": [], "waiting": True, "message": "Oczekiwanie na uruchomienie nowej wersji panelu; kontenery pozostają bez zmian."}
            schedule_store.phase("containers", manager.instance)
            report_store.resolve_panel(attrs.get("Image"))
        else:
            pending = schedule_store.claim(manager.instance, now)
            if pending is None:
                return {"updates": []}
            service = get_service()
        config = pending["config"]
        try:
            if config["panel_first"] and pending["phase"] == "running":
                checked = report_store.panel_check(service.check_self_update(progress))
                if checked.get("retry_required") or checked.get("update_pending"):
                    raise RuntimeError(checked.get("message") or "Poprzednia aktualizacja panelu wymaga decyzji użytkownika.")
                if not checked.get("checked"):
                    raise RuntimeError(checked.get("message") or "Nie udało się sprawdzić wersji panelu; harmonogram wstrzymany.")
                if checked.get("update_available"):
                    if not checked.get("supported"):
                        raise RuntimeError(checked.get("message") or "Aktualizacja panelu jest zablokowana; kontenerów nie zaktualizowano.")
                    def prepare(image, digest=None):
                        report_store.panel_started(image, digest)
                        schedule_store.phase("awaiting_restart", manager.instance, expected_image=image, deadline=time.time() + 600)
                    result = service.start_self_update(
                        progress, prepare_restart=prepare, expected_digest=checked.get("target_digest"),
                        authorize=report_store.panel_check, archive_helper=report_store.archive_panel_helper,
                    )
                    if result.get("started"):
                        return result
                    if result.get("handoff_failed"):
                        report_store.resolve_panel(failed_message=result.get("message"), digest=result.get("target_digest"))
                    if result.get("update_available") or not result.get("checked"):
                        raise RuntimeError(result.get("message") or "Aktualizacja panelu nie powiodła się; kontenery pozostają bez zmian.")
            schedule_store.phase("containers", manager.instance)
            scanned = remember_scan(annotate_auto_update_state(service.scan(progress)))
            outcomes = []
            if config["action"] in {"update", "update_all"}:
                by_name = {item["name"]: item for item in scanned}
                selected = []
                # All mode is resolved from this run's scan, including services
                # installed after the schedule was saved. The panel stays separate.
                targets = config["targets"] if config["action"] == "update" else [
                    {"name": item["name"], "repository": normalized_repository(item.get("current_image", ""))}
                    for item in scanned if not item.get("is_panel") and (item.get("update_available") or item.get("check_error"))
                ]
                for target in targets:
                    item = by_name.get(target["name"])
                    if item is None or normalized_repository(item.get("current_image", "")) != target["repository"]:
                        outcomes.append({"name": target["name"], "ok": False, "result": "Kontener zniknął lub zmienił repozytorium obrazu; pominięto aktualizację."})
                    elif item.get("is_panel") or item.get("is_compose") or not item.get("supported") or not item.get("auto_update_supported", item.get("supported")):
                        reason = ("Automatyczna aktualizacja Compose jest wyłączona. Usługi Compose aktualizuj ręcznie po sprawdzeniu zależności i konfiguracji."
                                  if item.get("is_compose") else item.get("auto_update_reason") or item.get("message") or "Automatyczna aktualizacja tego kontenera jest zablokowana.")
                        outcomes.append({"name": target["name"], "ok": False, "result": reason})
                    elif item.get("check_error"):
                        outcomes.append({"name": target["name"], "ok": False, "result": item.get("message") or "Nie udało się sprawdzić obrazu kontenera."})
                    elif item.get("update_available"):
                        selected.append(item["id"])
                if selected:
                    outcomes.extend(update_containers(service, selected, progress, automatic=True))
                    scanned = remember_scan(annotate_auto_update_state(service.scan(progress)))
            failed = [item for item in outcomes if not item.get("ok")]
            message = "Harmonogram zakończony."
            if failed:
                message = " | ".join(f"{item['name']}: {item['result']}" for item in failed)[:3000]
            schedule_store.finish("error" if failed else "success", message)
            return {"updates": outcomes, "containers": scanned, "message": message, "ok": not failed, "action": config["action"]}
        except Exception as exc:
            message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else f"Harmonogram zatrzymany ({type(exc).__name__})."
            schedule_store.finish("error", message[:3000])
            return {"updates": [], "message": message, "ok": False}

    def scheduler_tick(now: float | None = None) -> bool:
        moment = time.time() if now is None else now
        if panel_handoff_pending(moment):
            return False
        if not schedule_store.due(manager.instance, moment):
            if compose_manager.store.due(moment):
                started, _state = manager.start('compose_schedule', lambda progress: compose_manager.run_due(moment, progress))
                return started
            return False
        def work(progress):
            try:
                return run_scheduled_work(progress, moment)
            except Exception as exc:
                message = f"Harmonogram zatrzymany ({type(exc).__name__})."
                if schedule_store.snapshot()["pending"]:
                    schedule_store.finish("error", message)
                return {"updates": [], "message": message, "ok": False}
        started, _state = manager.start("schedule", work)
        return started

    def conflict_tick(now: float | None = None) -> bool:
        moment = time.time() if now is None else now
        if (panel_handoff_pending(moment) or schedule_store.snapshot()["pending"] or schedule_store.due(manager.instance, moment)
                or manager.snapshot()["status"] in {"queued", "running"}):
            return False  # Repairs wait until updates are finished.
        due = conflict_manager.next_job(moment)
        if due and due[0] == "conflict_scan":
            return conflict_scan(due[1])
        return manager.start(*due)[0] if due else False

    def conflict_scan(work: Callable[[Callable[[str], None]], Any]) -> bool:
        """Diagnose beside the job queue, so the panel accepts other actions meanwhile."""
        if any(thread.is_alive() for thread in scan_threads):
            return False
        thread = threading.Thread(target=work, args=(lambda _message: None,), name="dcc-updater-conflict-scan", daemon=True)
        scan_threads[:] = [thread]
        thread.start()
        return True

    scan_threads: list[threading.Thread] = []
    conflict_manager.changes = lambda: manager.changes
    app.extensions["dcc_updater_conflict_scans"] = scan_threads
    app.extensions["dcc_updater_scheduler_tick"] = scheduler_tick
    app.extensions["dcc_updater_conflict_tick"] = conflict_tick
    scheduler_stop = threading.Event()
    app.extensions["dcc_updater_scheduler_stop"] = scheduler_stop

    def schedule_loop() -> None:
        while not scheduler_stop.is_set():
            try:
                scheduler_tick() or conflict_tick()
            except Exception:
                logging.getLogger(__name__).exception("Scheduled updater work could not be queued.")
            scheduler_stop.wait(5)

    def validate_container_name(value: Any) -> str:
        name = str(value or "").strip().lstrip("/")
        if not name or len(name) > 128 or any(char in name for char in "\r\n\0"):
            raise ValueError("Nieprawidłowa nazwa kontenera.")
        return name

    login_attempts: dict[str, list[float]] = {}

    def csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    def csrf_valid() -> bool:
        supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
        return bool(supplied and hmac.compare_digest(str(session.get("csrf_token", "")), str(supplied)))

    def authenticated() -> bool:
        return admin_sessions.valid(session.get("sid", ""))

    @app.before_request
    def protect_routes():
        if request.endpoint in {"health", "login", "static", "set_language"}:
            return None
        if not authenticated():
            if request.path.startswith("/api/"):
                return jsonify({"error": "Wymagane logowanie."}), 401
            return redirect(url_for("login"))
        if request.method == "POST" and not csrf_valid():
            return jsonify({"error": "Nieprawidłowy token bezpieczeństwa. Odśwież stronę i spróbuj ponownie."}), 400
        return None

    @app.after_request
    def security_headers(response):
        if response.is_json:
            response.set_data(app.json.dumps(localize_payload(response.get_json(), current_language())))
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if authenticated():
            return redirect(url_for("index"))
        message = ""
        token = csrf_token()
        if request.method == "POST":
            if not csrf_valid():
                return make_response(translate_text("Nieprawidłowy token bezpieczeństwa. Odśwież stronę.", current_language()), 400)
            now = time.time()
            remote = request.remote_addr or "unknown"
            attempts = [stamp for stamp in login_attempts.get(remote, []) if now - stamp < 600]
            login_attempts[remote] = attempts
            if len(attempts) >= 8:
                message = "Zbyt wiele prób. Odczekaj 10 minut i spróbuj ponownie."
            else:
                password = request.form.get("password", "")
                stored_hash = password_path.read_text(encoding="utf-8").strip()
                if check_password_hash(stored_hash, password):
                    language = current_language()
                    session.clear()
                    session["sid"] = admin_sessions.issue(stored_hash)
                    session["language"] = language
                    session["csrf_token"] = secrets.token_urlsafe(32)
                    session.permanent = True
                    with language_lock:
                        _atomic_write(language_path, language)
                    login_attempts.pop(remote, None)
                    return redirect(url_for("index"))
                attempts.append(now)
                login_attempts[remote] = attempts
                message = "Nieprawidłowe hasło."
        return render_template("login.html", csrf_token=token, message=message)

    @app.post("/language")
    def set_language():
        if not csrf_valid():
            return translate_text("Nieprawidłowy token bezpieczeństwa. Odśwież stronę.", current_language()), 400
        language = request.form.get("language")
        if language not in {"en", "pl"}:
            return "Unsupported language", 400
        session["language"] = language
        if authenticated():
            with language_lock:
                _atomic_write(language_path, language)
        return redirect(url_for("index" if authenticated() else "login"))

    @app.post("/logout")
    def logout():
        admin_sessions.revoke(session['sid'])
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        return render_template("index.html", csrf_token=csrf_token())

    @app.get("/api/containers")
    def containers():
        with scan_cache_lock:
            cached = json.loads(json.dumps(scan_cache))
            cached.update(scan_settings)
        service = None
        try:
            service = get_service()
            inventory = getattr(service, "inventory", None)
            if callable(inventory):
                previous = {item.get("id"): item for item in cached["containers"]}
                current = []
                for item in inventory():
                    old = previous.get(item["id"])
                    if old and not old.get("missing"):
                        item = {**item, **old, "name": item["name"], "status": item["status"]}
                    current.append(item)
                cached["containers"] = current
        except Exception:
            logging.getLogger(__name__).warning("Could not refresh local container inventory; retaining cached results.")
        finally:
            if service is not None and service_factory is None:
                service.client.close()
        cached["containers"] = annotate_auto_update_state(cached["containers"])
        return jsonify(cached)

    @app.get('/api/compose/projects')
    def compose_projects():
        return jsonify({'projects': compose_manager.projects(), 'automation_default': 'off'})

    @app.post('/api/compose/discover')
    def compose_discover():
        started, state = manager.start('compose_discover', lambda progress: {
            'projects': compose_manager.discover(progress, check_updates=True)})
        return jsonify(state), (202 if started else 409)

    @app.get('/api/compose/projects/<project>/history')
    def compose_history(project):
        return jsonify({'operations': compose_manager.store.history(project)})

    @app.get('/api/compose/projects/<project>/windows-cinema')
    def windows_cinema_workflow(project):
        try:
            script = export_windows_cinema_script(get_service(), project)
            response = jsonify({'filename': 'dcc-cinema-windows.ps1', 'script': script})
            response.headers['Cache-Control'] = 'no-store'
            return response
        except ComposeBlocked as exc:
            return jsonify({'error': str(exc)}), 409
        except Exception:
            return jsonify({'error': 'windows_target_unavailable'}), 409

    @app.get('/api/compose/operations/<operation>')
    def compose_operation(operation):
        try:
            return jsonify(compose_manager.store.get(operation))
        except ComposeBlocked as exc:
            return jsonify({'error': str(exc)}), 404

    @app.post('/api/compose/projects/<project>/settings')
    def compose_settings(project):
        try:
            compose_manager.require_project(project)
            return jsonify(compose_manager.store.save_settings(project, request.get_json(silent=True)))
        except (ComposeBlocked, ValueError, TypeError):
            return jsonify({'error': 'compose_settings_invalid'}), 400

    @app.post('/api/compose/projects/<project>/<action>')
    def compose_action(project, action):
        try:
            compose_manager.require_project(project)
        except ComposeBlocked as exc:
            return jsonify({'error': str(exc)}), 404
        if action not in ('analyze', 'dry-run', 'backup'):
            return jsonify({'error': 'compose_action_invalid'}), 400
        def work(progress):
            return (compose_manager.check_backup(project) if action == 'backup' else
                    compose_manager.analyze(project, progress, dry_run=action == 'dry-run'))
        started, state = manager.start('compose_' + action, work)
        return jsonify(state), (202 if started else 409)

    @app.post('/api/compose/operations/<operation>/<action>')
    def compose_operation_action(operation, action):
        try:
            if action in ('approve', 'cancel'):
                if manager.snapshot()['status'] in {'queued', 'running'}:
                    return jsonify({'error': 'project_locked'}), 409
                return jsonify(compose_manager.approve(operation) if action == 'approve' else compose_manager.cancel(operation))
            if action != 'execute':
                return jsonify({'error': 'compose_action_invalid'}), 400
            current = compose_manager.store.get(operation)
            if current['state'] != 'READY' or not current.get('approved') or current.get('dry_run'):
                raise ComposeBlocked('consent_required')
            started, state = manager.start('compose_execute', lambda progress: compose_manager.execute(operation, progress))
            return jsonify(state), (202 if started else 409)
        except ComposeBlocked as exc:
            return jsonify({'error': str(exc)}), 409

    @app.get("/api/infrastructure")
    def infrastructure():
        # Query the Docker daemon, never the updater image's /etc/os-release.
        # This is independent of scans and never contacts an image registry.
        with infrastructure_lock:
            if time.monotonic() < infrastructure_cache["expires"]:
                return jsonify(infrastructure_cache["result"])
            client = None
            try:
                client = service_factory().client if service_factory else docker.from_env(timeout=5)
                info = client.info()
                def field(key):
                    return str(info.get(key) or "").replace("\n", " ").replace("\r", " ")[:200]
                result = {"available": True, "name": field("Name"), "operating_system": field("OperatingSystem"),
                          "os_type": field("OSType"), "architecture": field("Architecture"),
                          "kernel_version": field("KernelVersion"), "docker_version": field("ServerVersion"),
                          "cpus": info.get("NCPU") if type(info.get("NCPU")) is int else None,
                          "memory_bytes": info.get("MemTotal") if type(info.get("MemTotal")) is int else None}
            except Exception:
                result = {"available": False, "message": "Nie udało się odczytać infrastruktury hosta Docker."}
            finally:
                if client is not None and not service_factory:
                    client.close()
            infrastructure_cache.update(result=result, expires=time.monotonic() + (30 if result["available"] else 5))
            return jsonify(result)

    @app.get("/api/preferences")
    def get_preferences():
        with preferences_lock:
            return jsonify(dict(preferences))

    @app.get('/api/registry-access')
    def get_registry_access():
        return jsonify(registry_access.public())

    @app.post('/api/registry-access')
    def save_registry_access():
        payload = request.get_json(silent=True)
        if not isinstance(payload,dict):return jsonify({'error':'Nieprawidłowe dane rejestru.'}),400
        try:
            result = registry_access.change(payload.get('registry'),payload.get('action','save'),payload.get('username',''),payload.get('password',''))
        except (ValueError,OSError) as exc:
            return jsonify({'error':str(exc) if isinstance(exc,ValueError) else 'Nie udało się zapisać danych rejestru.'}),400
        return jsonify({**result,'message':'Dane rejestru zapisane. Ponów skan, aby sprawdzić dostęp.'})

    def conflict_error(exc: ConflictError):
        return jsonify({"error": conflict_message(exc.code, current_language(), exc.params), "code": exc.code, "params": exc.params}), 400

    @app.get("/api/conflicts/<view>")
    @app.get("/api/conflicts/<view>/<key>")
    def conflicts_read(view, key=""):
        try:
            return jsonify(conflict_api.read(view, key))
        except ConflictError as exc:
            return conflict_error(exc)

    @app.post("/api/conflicts/<action>")
    def conflicts_act(action):
        try:
            result = conflict_api.act(action, request.get_json(silent=True))
        except ConflictError as exc:
            return conflict_error(exc)
        if isinstance(result, dict):
            return jsonify(result)
        started, state = manager.start(*result)
        return jsonify(state), (202 if started else 409)

    @app.post('/api/advanced/mount-plan')
    def mount_plan():
        payload = request.get_json(silent=True)
        if not isinstance(payload,dict):return jsonify({'error':'Nieprawidłowe ustawienia dostępu.'}),400
        path = payload.get('path')
        read_capability = payload.get('read_capability',False)
        if (not isinstance(path,str) or not path.startswith('/') or len(path)>500 or any(char in path for char in '\r\n\0,')
                or '..' in path.split('/') or not isinstance(read_capability,bool)):
            return jsonify({'error':'Podaj bezwzględną ścieżkę katalogu Linux bez .. i przecinków.'}),400
        path = posixpath.normpath(path)
        try:
            service = get_service()
            roots = getattr(service,'compose_roots',('/home','/opt','/srv','/mnt','/media','/root'))
            if not any(path.startswith(root.rstrip('/')+'/') for root in roots):
                return jsonify({'error':'Wybierz konkretny podkatalog w dozwolonej lokalizacji Compose, np. /srv/apps/projekt.'}),400
            panel = service._find_self_container()
            if panel is None:raise ValueError('Panel container unavailable')
            name = str(panel.name).lstrip('/')
            labels = ((panel.attrs.get('Config') or {}).get('Labels') or {})
            stamp = time.strftime('%Y%m%d-%H%M%S',time.gmtime())
            backup = f'{name}-access-backup-{stamp}'
            quote = shlex.quote
            inspect = f'umask 077\ndocker inspect {quote(name)} > {quote(backup+".json")}\ndocker inspect --format '+quote('{{json .Mounts}}')+f' {quote(name)}'
            parameter = '--mount '+quote(f'type=bind,source={path},target={path},readonly')
            if read_capability:parameter += ' --cap-add=DAC_READ_SEARCH'
            result = {'name':name,'path':path,'inspect':inspect,'parameter':parameter,'compose':bool(labels.get('com.docker.compose.project')),
                      'read_capability':read_capability}
            if result['compose']:
                files = [item.strip() for item in str(labels.get('com.docker.compose.project.config_files') or '').split(',') if item.strip()]
                working = labels.get('com.docker.compose.project.working_dir')
                service_name = labels.get('com.docker.compose.service')
                if not files or not working or not service_name:raise ValueError('Incomplete Compose metadata')
                base = ['docker','compose','--project-name',labels['com.docker.compose.project'],'--project-directory',working]
                for file in files:base.extend(['--file',file])
                result['apply'] = shlex.join([*base,'up','-d','--no-deps',service_name])
                result['prepare'] = '\n'.join(f'cp -p -- {quote(file)} {quote(file+".dcc-access-before-"+stamp)}' for file in files)
                result['undo'] = '\n'.join(f'cp -p -- {quote(file+".dcc-access-before-"+stamp)} {quote(file)}' for file in files)+'\n'+result['apply']
                result['compose_snippet'] = 'services:\n  '+json.dumps(service_name)+':\n    volumes:\n      - type: bind\n        source: '+json.dumps(path)+'\n        target: '+json.dumps(path)+'\n        read_only: true\n'+('    cap_add:\n      - DAC_READ_SEARCH\n' if read_capability else '')
            else:
                result['prepare'] = f'docker stop --time 30 {quote(name)}\ndocker rename {quote(name)} {quote(backup)}'
                result['undo'] = f'docker stop --time 30 {quote(name)}\ndocker rm {quote(name)}\ndocker rename {quote(backup)} {quote(name)}\ndocker start {quote(name)}'
            return jsonify(result)
        except Exception:
            return jsonify({'error':'Nie udało się odczytać konfiguracji panelu. Sprawdź instrukcję jego instalacji przed zmianą montowań.'}),400

    @app.post("/api/preferences")
    def save_preferences():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Nieprawidłowe ustawienia wyglądu lub dźwięków."}), 400
        with preferences_lock:
            updated = {key: payload.get(key, value) for key, value in preferences.items()}
            if (updated["theme"] not in themes or not isinstance(updated["sounds_enabled"], bool) or not isinstance(updated["show_unavailable"], bool)
                    or updated["sound_style"] not in sound_styles):
                return jsonify({"error": "Nieprawidłowe ustawienia wyglądu lub dźwięków."}), 400
            try:
                _atomic_write(preferences_path, json.dumps(updated))
            except OSError:
                return jsonify({"error": "Nie udało się zapisać ustawień panelu."}), 500
            preferences.update(updated)
            return jsonify({**preferences, "message": "Ustawienia panelu zapisane."})

    @app.post("/api/scan-settings")
    def set_scan_settings():
        enabled = (request.get_json(silent=True) or {}).get("auto_scan_on_refresh")
        if not isinstance(enabled, bool):
            return jsonify({"error": "Pole auto_scan_on_refresh musi mieć wartość true albo false."}), 400
        with scan_cache_lock:
            try:
                _atomic_write(scan_settings_path, json.dumps({"auto_scan_on_refresh": enabled}))
            except OSError:
                return jsonify({"error": "Nie udało się zapisać ustawienia automatycznego skanowania."}), 500
            scan_settings["auto_scan_on_refresh"] = enabled
        return jsonify({"auto_scan_on_refresh": enabled, "message": "Automatyczne skanowanie po odświeżeniu włączone." if enabled else "Automatyczne skanowanie po odświeżeniu wyłączone."})

    @app.get("/api/schedule")
    def get_schedule():
        return jsonify(schedule_store.snapshot())

    @app.get("/api/reports")
    def get_reports():
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            page = 1
        return jsonify(report_store.snapshot(page, request.args.get("issues_only") == "1"))

    @app.get("/api/notifications")
    def get_notifications():
        return jsonify(notifier.public())

    @app.post("/api/notifications")
    def set_notifications():
        try:
            result = notifier.save(request.get_json(silent=True))
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc) if isinstance(exc, ValueError) else "Nie udało się zapisać ustawień powiadomień."}), 400
        return jsonify({**result, "message": "Ustawienia powiadomień zapisane."})

    @app.post("/api/notifications/test")
    def test_notifications():
        try:
            payload = request.get_json(silent=True)
            notifier.test(payload.get("channel") if isinstance(payload, dict) else None)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"message": "Powiadomienie testowe wysłane."})

    @app.post("/api/schedule")
    def save_schedule():
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Nieprawidłowe ustawienia harmonogramu."}), 400
        try:
            # Bind selected names to their current repositories, just like restart
            # opt-ins. A different image reusing a name never inherits permission.
            targets = payload.get("targets", [])
            if not isinstance(targets, list) or len(targets) > 100:
                raise ValueError("Harmonogram może zawierać najwyżej 100 wybranych kontenerów.")
            resolved = []
            service = None
            for target in targets:
                name = validate_container_name(target.get("name") if isinstance(target, dict) else None)
                if payload.get("enabled") is not True or payload.get("action") != "update":
                    resolved.append({"name": name, "repository": target.get("repository", "")})
                    continue
                service = service or get_service()
                container = service.client.containers.get(name)
                if service._is_self(container) or service._is_compose(container):
                    raise ValueError("Wybierz samodzielne kontenery. Compose wymaga ręcznej aktualizacji, a panel ma osobny przełącznik.")
                dependency_check = getattr(service, "automatic_dependency_blocker", None)
                inventory = service.client.containers.list(all=True, ignore_removed=True) if callable(dependency_check) else None
                blocker = getattr(service, "update_blocker", service._unsupported_reason)(container, inventory)
                if blocker:
                    raise ValueError(blocker)
                if callable(dependency_check):
                    blocker = dependency_check(container, inventory)
                    if blocker:
                        raise ValueError(blocker)
                image = str((container.attrs.get("Config") or {}).get("Image") or "")
                if not image:
                    raise ValueError("Kontener nie ma obrazu, dla którego można włączyć aktualizacje.")
                resolved.append({"name": str(container.name).lstrip("/"), "repository": normalized_repository(image)})
            payload = {**payload, "targets": resolved}
            config = validate_config(payload)
            result = schedule_store.save(config)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"error": f"Nie udało się zapisać harmonogramu ({type(exc).__name__})."}), 400
        return jsonify({**result, "message": "Harmonogram zapisany."})

    @app.get("/api/job")
    def job():
        try:
            return jsonify(manager.snapshot(request.args.get("id")))
        except KeyError:
            return jsonify({"error": "Wynik zadania wygasł. Odśwież stan kontenerów."}), 404

    @app.post("/api/scan")
    def scan():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Nieprawidłowe żądanie skanowania."}), 400
        selected = payload.get("container_ids") if "container_ids" in payload else None
        if "container_ids" in payload:
            if (not isinstance(selected, list) or not 1 <= len(selected) <= 100
                    or any(not isinstance(value, str) or not value.strip() or len(value) > 128 for value in selected)):
                return jsonify({"error": "Wybierz od 1 do 100 kontenerów."}), 400
            selected = list(dict.fromkeys(value.strip() for value in selected))
        defer_panel_update = payload.get("defer_panel_update") is True
        with startup_lock:
            if startup_state["awaiting_panel_decision"] and not defer_panel_update:
                return jsonify({"error": "Najpierw wybierz Aktualizuj panel albo Nie teraz."}), 409

        def work(progress):
            if panel_handoff_pending():
                raise RuntimeError("Trwa aktualizacja panelu. Poczekaj na jego ponowne uruchomienie.")
            with startup_lock:
                if startup_state["awaiting_panel_decision"] and not defer_panel_update:
                    raise RuntimeError("Najpierw wybierz Aktualizuj panel albo Nie teraz.")
                startup_state["awaiting_panel_decision"] = False
                resume_startup = startup_state["auto_updates_pending"] and selected is None
            if selected is not None:
                results = get_service().scan(progress, container_ids=selected)
                remember_scan(annotate_auto_update_state(results), partial=True)
                return {"containers": results, "partial": True, "scanned_count": len(results)}
            if resume_startup:
                return run_startup_auto_updates(progress, skip_panel_check=True, scan_all=True)
            return remember_scan(annotate_auto_update_state(get_service().scan(progress)))

        started, state = manager.start("scan", work)
        return jsonify(state), (202 if started else 409)

    @app.post("/api/self-update/check")
    def check_self_update():
        def work(progress):
            with startup_lock:
                startup_state["scheduled"] = False
                startup_state["awaiting_panel_decision"] = False
            result = report_store.panel_check(get_service().check_self_update(progress))
            with startup_lock:
                startup_state["awaiting_panel_decision"] = bool(result.get("update_available") and not (result.get("retry_required") or result.get("update_pending")))
            progress(result.get("message", "Sprawdzanie aktualizacji panelu zakończone."))
            return result

        started, state = manager.start("self_update_check", work)
        return jsonify(state), (202 if started else 409)

    @app.post("/api/self-update")
    def update_self():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return jsonify({"error": "Nieprawidłowe żądanie aktualizacji panelu."}), 400
        digest = payload.get("target_digest")
        retry = payload.get("retry", False)
        if (digest is not None and not sha256(digest)) or type(retry) is not bool or (retry and not digest):
            return jsonify({"error": "Nieprawidłowy digest aktualizacji panelu."}), 400

        def work(progress):
            result = get_service().start_self_update(
                progress, prepare_restart=report_store.panel_started, expected_digest=digest,
                authorize=report_store.panel_check, retry=retry, archive_helper=report_store.archive_panel_helper,
            )
            with startup_lock:
                startup_state["awaiting_panel_decision"] = False
            progress(result.get("message", "Aktualizacja panelu zakończona."))
            return result

        started, state = manager.start("self_update", work)
        return jsonify(state), (202 if started else 409)

    @app.post("/api/update")
    def update():
        payload = request.get_json(silent=True) or {}
        selected = payload.get("container_ids")
        if not isinstance(selected, list) or not selected or len(selected) > 100:
            return jsonify({"error": "Wybierz od 1 do 100 kontenerów."}), 400
        ids = list(dict.fromkeys(str(value)[:128] for value in selected if isinstance(value, str) and value.strip()))
        if not ids:
            return jsonify({"error": "Nie otrzymano prawidłowych identyfikatorów kontenerów."}), 400

        def work(progress):
            service = get_service()
            outcomes = update_containers(service, ids, progress)
            progress("Ponowne sprawdzanie stanu kontenerów…")
            containers_after = remember_scan(annotate_auto_update_state(service.scan(progress)))
            return {"updates": outcomes, "containers": containers_after}

        started, state = manager.start("update", work)
        return jsonify(state), (202 if started else 409)

    @app.post("/api/auto-update")
    def set_auto_update():
        payload = request.get_json(silent=True) or {}
        try:
            name = validate_container_name(payload.get("name"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            return jsonify({"error": "Pole enabled musi mieć wartość true albo false."}), 400

        image = ""
        if enabled:
            container_id = str(payload.get("container_id") or "").strip()
            if not container_id or len(container_id) > 128:
                return jsonify({"error": "Brak prawidłowego identyfikatora kontenera."}), 400
            try:
                service = get_service()
                container = service.client.containers.get(container_id)
            except Exception:
                return jsonify({"error": "Kontener nie jest już dostępny. Odśwież skan."}), 404
            name = str(getattr(container, "name", "") or "").lstrip("/")
            if service._is_self(container):
                return jsonify({"error": "Panel aktualizujący nie może aktualizować samego siebie."}), 400
            if service._is_compose(container):
                return jsonify({
                    "error": "Automatyczna aktualizacja Compose jest wyłączona. Usługi Compose aktualizuj ręcznie po sprawdzeniu zależności i konfiguracji."
                }), 400
            list_containers = getattr(service.client.containers, "list", None)
            inventory = list_containers(all=True) if callable(list_containers) else None
            reason = getattr(service, "update_blocker", service._unsupported_reason)(container, inventory)
            if reason:
                return jsonify({"error": reason}), 400
            if inventory is not None:
                reason = service.automatic_dependency_blocker(container, inventory)
                if reason:
                    return jsonify({"error": reason}), 400
            image = str((container.attrs.get("Config") or {}).get("Image") or "")
            if not image:
                return jsonify({"error": "Kontener nie ma obrazu, dla którego można włączyć aktualizacje."}), 400

        try:
            auto_update_store.set(name, image, enabled)
        except Exception as exc:
            return jsonify({"error": f"Nie udało się zapisać ustawienia ({type(exc).__name__})."}), 500
        message = "Automatyczna aktualizacja przy starcie została włączona." if enabled else "Automatyczna aktualizacja przy starcie została wyłączona."
        return jsonify({"name": name, "enabled": enabled, "message": message})

    @app.post("/api/password")
    def change_password():
        payload = request.get_json(silent=True) or {}
        old_password = str(payload.get("old_password", ""))
        new_password = str(payload.get("new_password", ""))
        with password_lock:
            stored_hash = password_path.read_text(encoding="utf-8").strip()
            if not check_password_hash(stored_hash, old_password):
                return jsonify({"error": "Obecne hasło jest nieprawidłowe."}), 400
            if len(new_password) < 14:
                return jsonify({"error": "Nowe hasło musi mieć co najmniej 14 znaków."}), 400
            new_hash = generate_password_hash(new_password, method="scrypt")
            _atomic_write(password_path, new_hash)
            session['sid'] = admin_sessions.issue(new_hash)
        return jsonify({"message": "Hasło zostało zmienione."})

    if start_scheduler and conflict_manager.needs_recovery():
        # Finish an interrupted repair before any update can start.
        due = conflict_manager.next_job(time.time())
        manager.start(*due)
    if startup_auto_updates or startup_self_update:
        app.extensions["dcc_updater_startup_thread"] = schedule_startup_auto_updates()
    if start_scheduler:
        thread = threading.Thread(target=schedule_loop, name="dcc-updater-scheduler", daemon=True)
        thread.start()
        app.extensions["dcc_updater_scheduler_thread"] = thread
        app.extensions["dcc_updater_notification_thread"] = notifier.start()
    return app


app = create_app(
    startup_auto_updates=os.environ.get("DCC_UPDATER_AUTO_UPDATE_ON_START", "0") == "1",
    startup_self_update=os.environ.get("DCC_UPDATER_SELF_UPDATE_ON_START", "0") == "1",
    start_scheduler=True,
)
