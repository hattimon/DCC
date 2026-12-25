"""Safe, opt-in image update support for Docker containers."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from docker.errors import NotFound
from requests.exceptions import ConnectionError as RegistryConnectionError
from requests.exceptions import Timeout as RegistryTimeout

from image_identity import INDEX_TYPES, MANIFEST_TYPES, ImageMetadataError, Platform, PlatformImage, RegistryDocuments, sha256


DCC_CATALOG_URL = "https://raw.githubusercontent.com/hattimon/DCC/main/dcc-catalog.json"
DCC_CATALOG_FALLBACK_URLS = (
    "https://api.github.com/repos/hattimon/DCC/contents/dcc-catalog.json?ref=main",
    "https://cdn.jsdelivr.net/gh/hattimon/DCC@main/dcc-catalog.json",
)
SELF_LABEL = "com.hattimon.dcc-updater"
SELF_UPDATE_HELPER_LABEL = "com.hattimon.dcc-updater-self-update-helper"
SELF_IMAGE = "ghcr.io/hattimon/dcc-container-updater:latest"
CONFLICT_PROBE_LABEL = "com.hattimon.dcc-updater.host-probe"
CONFLICT_PORT_LABEL = "io.dcc.conflict-repair.ports"
SELF_UPDATE_HELPER_NAME = "dcc-updater-self-update-helper"
SELF_UPDATE_HANDOFF_SECONDS = 600
DCC_WEB_IMAGE = "ghcr.io/hattimon/dcc-web"
DCC_WEB_BACKUP_LIMIT = 256 * 1024 * 1024
DCC_WEB_BACKUP_ERROR = "Bezpieczna aktualizacja DCC Web wymaga wyłącznego lokalnego wolumenu /data i zweryfikowanej kopii danych."
DCC_WEB_RESTORE_ERROR = "Nie udało się przywrócić zweryfikowanej kopii danych DCC Web. Zachowano kopię; wymagana interwencja."
DCC_WEB_BACKUP_SPACE = "Za mało wolnego miejsca na bezpieczną kopię DCC Web."
DCC_WEB_STOP_UNVERIFIED = "Nie można potwierdzić stanu DCC Web po poleceniu zatrzymania. Zachowano kopię; sprawdź stan kontenera."
# Run only in a temporary, network-isolated container using the original Web image.
# No Docker socket, host mounts or application credentials are passed to this helper.
DCC_WEB_RESTORE_SCRIPT = r"""
import hashlib, os, shutil, sqlite3, sys, tarfile, tempfile
from pathlib import Path, PurePosixPath

root = Path(sys.argv[1])
archive = Path(sys.argv[2])
expected = sys.argv[3]
with archive.open('rb') as stream:
    if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
        raise RuntimeError('backup checksum mismatch')
if root.is_symlink() or not root.is_dir():
    raise RuntimeError('invalid data root')
stage = Path(tempfile.mkdtemp(prefix='.dcc-restore-', dir=root))
try:
    with tarfile.open(archive, 'r:') as tar:
        seen = set()
        total = 0
        members = tar.getmembers()
        if len(members) > 20000:
            raise RuntimeError('too many backup members')
        for member in members:
            path = PurePosixPath(member.name)
            if (not path.parts or path.parts[0] != 'data' or '..' in path.parts
                or path.is_absolute() or chr(92) in member.name or ':' in member.name
                or path.as_posix().casefold() in seen or not (member.isfile() or member.isdir())
                or member.issparse() or member.mode & 0o7000 or member.size < 0):
                raise RuntimeError('invalid backup member')
            seen.add(path.as_posix().casefold())
            total += member.size
        if total > 256 * 1024 * 1024 or 'data/dcc-web.sqlite3' not in seen:
            raise RuntimeError('invalid backup size or missing database')
        if shutil.disk_usage(root).free < total + 16 * 1024 * 1024:
            raise RuntimeError('insufficient restore space')
        # All paths and types have been checked. Preserve numeric ownership and modes.
        tar.extractall(stage, members=members, numeric_owner=True, filter='fully_trusted')
        metadata = tar.getmember('data')
        if not metadata.isdir():
            raise RuntimeError('missing backup data directory')
    restored = stage / 'data'
    db = sqlite3.connect((restored / 'dcc-web.sqlite3').as_uri() + '?mode=ro&immutable=1', uri=True)
    try:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('restored database invalid')
    finally:
        db.close()
    # Do not touch the live volume until the complete replacement tree is staged.
    failed = stage / 'previous'
    failed.mkdir(mode=0o700)
    original = [item for item in root.iterdir() if item != stage]
    moved_old, moved_new = [], []
    root_stat = root.stat()
    try:
        for item in original:
            item.rename(failed / item.name)
            moved_old.append(item.name)
        for item in restored.iterdir():
            item.rename(root / item.name)
            moved_new.append(item.name)
        os.chown(root, metadata.uid, metadata.gid)
        os.chmod(root, metadata.mode & 0o777)
    except BaseException:
        for name in reversed(moved_new):
            (root / name).rename(restored / name)
        for name in reversed(moved_old):
            (failed / name).rename(root / name)
        os.chown(root, root_stat.st_uid, root_stat.st_gid)
        os.chmod(root, root_stat.st_mode & 0o777)
        raise
    # The verified backup remains in the Updater's private persistent storage.
    shutil.rmtree(stage)
except BaseException:
    # Preserve staging/previous data for manual recovery if any step failed.
    raise
"""
DCC_WEB_PROXY_LABEL = "io.dcc.web.proxy"
DCC_WEB_PROXY_ALIAS = "dcc-web-upstream"
DCC_REMOTE_LABEL = "io.dcc.remote-access"
DCC_REMOTE_ALIAS = "dcc-remote-panel"
DCC_REMOTE_REPOSITORY = "docker.io/openziti/zrok2"
DCC_REMOTE_UPDATE_LABEL = "io.dcc.web.remote-maintenance"
DCC_REMOTE_RESUMING = " DCC Web wznawia tunel zrok. Sprawdź jego stan w lokalnym panelu."
DCC_REMOTE_RESUME_FAILED = " Włącz tunel zrok w lokalnym panelu DCC Web."
DCC_REMOTE_STOP_REQUIRED = (
    "Wyłącz dostęp zdalny na czas aktualizacji. Otwórz DCC Web przez lokalny adres HTTPS. "
    "Wybierz Ustawienia → Administracja i bezpieczeństwo → Dostęp do panelu i HTTPS (TLS) "
    "→ Zdalny dostęp przez Internet → Wyłącz dostęp i potwierdź. "
    "W Updaterze kliknij Sprawdź przy DCC Web, zaznacz kontener i kliknij Aktualizuj zaznaczone. "
    "Po aktualizacji wróć do tej sekcji w lokalnym panelu i kliknij Włącz dostęp."
)
DCC_REMOTE_NETWORK_UNVERIFIED = "Nie można potwierdzić zarządzanej sieci DCC Remote Access."
SUPPORTED_NETWORK_MODES = {"default", "bridge", "host", "none"}
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
WINDOWS_CINEMA_REPOSITORY = "ghcr.io/hattimon/cinema-hub"


def windows_cinema_project(attrs: dict[str, Any]) -> str | None:
    config = attrs.get("Config") or {}
    labels = config.get("Labels") or {}
    project = str(labels.get(COMPOSE_PROJECT_LABEL) or "")
    if (normalized_repository(str(config.get("Image") or "")) == WINDOWS_CINEMA_REPOSITORY
            and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", project)
            and re.match(r"^[A-Za-z]:[\\/]", str(labels.get(COMPOSE_WORKING_DIR_LABEL) or ""))):
        return project
    return None
COMPOSE_CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
COMPOSE_CONFIG_ROOTS = ("/home", "/opt", "/srv", "/mnt", "/media", "/root")
REGISTRY_RETRY_DELAYS = (2, 5)
COMPOSE_TIMEOUT = 45
COMPOSE_PULL_TIMEOUT = 900
CREATED_CONTAINER_INSPECT_RETRY_DELAYS = (0.1, 0.25, 0.5, 1, 2)
CONFIG_UPDATE_FIELDS = {
    "command", "hostname", "user", "stdin_open", "tty", "ports", "environment",
    "volumes", "network_disabled", "entrypoint", "working_dir", "domainname",
    "mac_address", "labels", "stop_signal", "healthcheck", "stop_timeout", "runtime",
}
HOST_CONFIG_UPDATE_FIELDS = {
    "Binds", "Mounts", "PortBindings", "RestartPolicy", "Tmpfs", "VolumesFrom",
    "Memory", "MemoryReservation", "MemorySwap", "NanoCpus", "CpuShares", "CpuQuota",
    "CpuPeriod", "CpusetCpus", "CpusetMems", "PidsLimit", "ShmSize", "ReadonlyRootfs",
    "SecurityOpt", "CapAdd", "CapDrop", "Init", "Ulimits", "LogConfig", "Dns",
    "DnsSearch", "ExtraHosts", "GroupAdd", "Sysctls", "UsernsMode", "OomKillDisable",
    "OomScoreAdj",
}


def image_reference(reference: str) -> tuple[str, str]:
    """Return repository and tag for a Docker reference (digest refs have no tag)."""
    value = str(reference or "").strip()
    name = value.split("@", 1)[0]
    last_component = name.rsplit("/", 1)[-1]
    if ":" in last_component:
        repository, tag = name.rsplit(":", 1)
    else:
        repository, tag = name, "latest"
    return repository, tag


def normalized_repository(reference: str) -> str:
    repository, _tag = image_reference(reference)
    parts = repository.lower().split("/")
    if parts[0] in {"index.docker.io", "registry-1.docker.io"}:
        parts[0] = "docker.io"
    if len(parts) == 1:
        parts.insert(0, "docker.io")
    elif "." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost":
        parts.insert(0, "docker.io")
    if parts[0] == "docker.io" and len(parts) == 2:
        parts.insert(1, "library")
    return "/".join(parts)


def same_image_reference(left: str, right: str) -> bool:
    left_value, right_value = str(left or "").strip(), str(right or "").strip()
    if "@" in left_value or "@" in right_value:
        left_repo, _, left_digest = left_value.partition("@")
        right_repo, _, right_digest = right_value.partition("@")
        return (
            bool(left_digest and right_digest)
            and normalized_repository(left_repo) == normalized_repository(right_repo)
            and left_digest.lower() == right_digest.lower()
        )
    left_repo, left_tag = image_reference(left_value)
    right_repo, right_tag = image_reference(right_value)
    return normalized_repository(left_repo) == normalized_repository(right_repo) and left_tag == right_tag


def version_tuple(value: str | None) -> tuple[int, ...] | None:
    if not value:
        return None
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:[-+][0-9A-Za-z.-]+)?", str(value).strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def compare_versions(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    width = max(len(left), len(right))
    a = left + (0,) * (width - len(left))
    b = right + (0,) * (width - len(right))
    return (a > b) - (a < b)


def load_catalog(url: str = DCC_CATALOG_URL) -> list[dict[str, Any]]:
    sources = tuple(dict.fromkeys((url, *DCC_CATALOG_FALLBACK_URLS)))
    failures = []
    for source in sources:
        request = urllib.request.Request(source, headers={
            "Accept": "application/vnd.github+json, application/json",
            "User-Agent": "DCC-Container-Updater/1.0",
        })
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                raw_payload = response.read()
            if source.startswith("https://api.github.com/"):
                metadata = json.loads(raw_payload.decode("utf-8"))
                if metadata.get("encoding") != "base64" or not isinstance(metadata.get("content"), str):
                    raise ValueError("GitHub API nie zwróciło katalogu w formacie base64.")
                raw_payload = base64.b64decode(metadata["content"], validate=False)
            payload = json.loads(raw_payload.decode("utf-8"))
            apps = payload.get("apps") if isinstance(payload, dict) else None
            if not isinstance(apps, list):
                raise ValueError("Odpowiedź nie zawiera listy aplikacji.")
            valid_apps = [item for item in apps if isinstance(item, dict) and item.get("image")]
            if not valid_apps:
                raise ValueError("Pobrany katalog nie zawiera aplikacji.")
            return valid_apps
        except Exception as exc:
            host = source.split("/", 3)[2] if "://" in source else source
            detail = str(exc).strip().replace("\n", " ")[:160]
            failures.append(f"{host}: {type(exc).__name__}{(': ' + detail) if detail else ''}")
    raise RuntimeError("Nie udało się pobrać katalogu DCC z żadnego źródła. Sprawdź połączenie z Internetem, DNS i TLS. " + " | ".join(failures))


@dataclass
class UpdateCandidate:
    available: bool
    target_image: str
    source: str
    message: str
    update_instructions: dict[str, Any] | None = None


@dataclass(frozen=True)
class RegistryComparison:
    available: bool | None
    detail: str
    target: PlatformImage | None = None
    target_digest: str | None = None
    reference_digest: str | None = None


@dataclass
class ComposeProject:
    project: str
    service: str
    working_dir: Path
    config_files: tuple[Path, ...]
    config: dict[str, Any]


class ContainerVisibilityError(RuntimeError):
    """Docker created a replacement but did not expose it to inspect yet."""


def _error_text(error: Any) -> str:
    """Extract a short searchable error body without assuming Docker SDK types."""
    values = [str(error)]
    explanation = getattr(error, "explanation", None)
    if explanation:
        values.append(json.dumps(explanation, ensure_ascii=False) if isinstance(explanation, dict) else str(explanation))
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status:
        values.append(str(status))
    return " ".join(values).lower()


def _error_excerpt(error: Any) -> str:
    explanation = getattr(error, "explanation", None)
    if isinstance(explanation, dict):
        value = json.dumps(explanation, ensure_ascii=False)
    elif explanation:
        value = str(explanation)
    else:
        value = str(error)
    value = re.sub(r"https?://\S+|http\+docker://\S+", "adres rejestru", value)
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())[:180]


def _safe_text_excerpt(value: str, limit: int) -> str:
    """Keep diagnostics useful while preventing common secrets from reaching the UI."""
    value = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [redacted]", value)
    value = re.sub(
        r'''(?i)(["']?\b(?:[A-Za-z0-9]+[_-])*(?:password|passwd|token|access[_-]?token|refresh[_-]?token|secret|api[_-]?key|authorization|credential)\b["']?\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
        r"\1[redacted]",
        value,
    )
    value = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", value)
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    value = " ".join(value.split())[:limit]
    return value


def _safe_exception_summary(error: Exception, limit: int = 220) -> str:
    """Keep the cause useful while preventing common secrets from reaching the UI."""
    explanation = getattr(error, "explanation", None)
    if isinstance(explanation, dict):
        value = json.dumps(explanation, ensure_ascii=False)
    elif explanation:
        value = str(explanation)
    else:
        value = str(error)
    value = _safe_text_excerpt(value, limit)
    kind = type(error).__name__
    return f"{kind}: {value}" if value and value.lower() != kind.lower() else kind


def friendly_registry_error(error: Any, operation: str = "Sprawdzanie") -> str:
    """Translate Docker/Compose registry failures into a concise Polish message."""
    detail = _error_text(error)
    suffix = "Działający kontener nie został zatrzymany; ponów próbę za chwilę."
    if any(term in detail for term in ("tls handshake timeout", "i/o timeout", "context deadline exceeded", "timed out", "timeout")):
        return f"{operation}: rejestr nie odpowiedział na czas (timeout TLS/sieci). {suffix}"
    if "no matching manifest" in detail or "does not match the specified platform" in detail:
        return f"{operation}: obraz nie udostępnia wariantu dla architektury hosta (Raspberry Pi wymaga zwykle linux/arm64)."
    if "429" in detail or "too many requests" in detail or "rate limit" in detail:
        return f"{operation}: rejestr ograniczył liczbę zapytań. Odczekaj i spróbuj ponownie."
    if "401" in detail or "unauthorized" in detail or "authentication required" in detail:
        return f"{operation}: rejestr wymaga logowania. Sprawdź dane dostępowe Dockera."
    if "403" in detail or "forbidden" in detail or "denied: requested access" in detail:
        return f"{operation}: rejestr odmówił dostępu do obrazu. Sprawdź uprawnienia obrazu."
    if "manifest unknown" in detail or "404" in detail or "not found" in detail:
        return f"{operation}: rejestr nie znalazł wskazanego obrazu lub tagu. Sprawdź jego nazwę."
    if any(term in detail for term in ("no such host", "temporary failure in name resolution", "dns")):
        return f"{operation}: host nie może rozwiązać adresu rejestru (DNS). Sprawdź sieć hosta."
    if any(term in detail for term in ("connection reset", "connection refused", "network is unreachable", "unexpected eof")):
        return f"{operation}: połączenie z rejestrem zostało przerwane. Sprawdź sieć hosta i ponów próbę."
    if any(term in detail for term in ("500", "502", "503", "504", "internal server error", "service unavailable", "bad gateway")):
        return f"{operation}: rejestr lub Docker chwilowo zwraca błąd serwera. {suffix}"
    if isinstance(error, str):
        excerpt = " ".join(error.split())[:180]
        return f"{operation}: {excerpt or 'nieznany błąd rejestru'}. {suffix}"
    excerpt = _error_excerpt(error)
    return f"{operation}: błąd komunikacji z rejestrem ({type(error).__name__}){': ' + excerpt if excerpt else ''}. {suffix}"


def _is_transient_registry_error(error: Any) -> bool:
    detail = _error_text(error)
    return any(term in detail for term in (
        "tls handshake timeout", "i/o timeout", "context deadline exceeded", "timed out", "timeout",
        "temporary failure in name resolution", "no such host", "connection reset", "connection refused",
        "network is unreachable", "unexpected eof", "too many requests", "rate limit",
        "500", "502", "503", "504", "internal server error", "service unavailable",
    ))


class UpdateService:
    def __init__(
        self,
        client: Any,
        catalog_loader: Callable[[], list[dict[str, Any]]] = load_catalog,
        wait_seconds: int = 60,
        compose_roots: tuple[str, ...] | list[str] | None = None,
        registry_auth_loader: Callable[[str], dict[str, str] | None] | None = None,
        *,
        external_orchestrator: bool = False,
        backup_directory: Path | str | None = None,
    ) -> None:
        self.client = client
        self.registry_auth_loader = registry_auth_loader
        self.catalog_loader = catalog_loader
        self.wait_seconds = max(1, min(int(wait_seconds), 180))
        self.external_orchestrator = bool(external_orchestrator)
        self.backup_directory = Path(backup_directory) if backup_directory else None
        self._catalog_cache: tuple[float, list[dict[str, Any]]] | None = None
        configured_roots = os.environ.get("DCC_UPDATER_COMPOSE_ROOTS", "")
        roots = compose_roots or tuple(value.strip() for value in configured_roots.split(",") if value.strip()) or COMPOSE_CONFIG_ROOTS
        self.compose_roots = tuple(roots)
        self.compose_bin = os.environ.get("DCC_UPDATER_COMPOSE_BIN", "docker-compose")
        self._compose_cache: dict[tuple[str, ...], tuple[dict[str, Any] | None, str | None]] = {}

    def _catalog(self) -> tuple[list[dict[str, Any]], str | None]:
        now = time.monotonic()
        if self._catalog_cache and now - self._catalog_cache[0] < 600:
            return self._catalog_cache[1], None
        try:
            apps = self.catalog_loader()
            self._catalog_cache = (now, apps)
            return apps, None
        except Exception as exc:  # registry checks can still run if GitHub is unavailable
            detail = str(exc).strip().replace("\n", " ")[:500]
            return [], f"Nie udało się pobrać katalogu DCC: {detail or type(exc).__name__}"

    @staticmethod
    def _catalog_update_instructions(image: str, apps: list[dict[str, Any]]) -> dict[str, Any] | None:
        image_repo = normalized_repository(image)
        for app in apps:
            if normalized_repository(str(app.get("image", ""))) != image_repo:
                continue
            instructions = app.get("update_instructions")
            return copy.deepcopy(instructions) if isinstance(instructions, dict) else None
        return None

    @staticmethod
    def _keep_repaired_ports(container: Any, instructions: dict[str, Any] | None) -> dict[str, Any] | None:
        """A repaired port conflict must survive the catalog's default mapping."""
        labels = (container.attrs.get("Config") or {}).get("Labels") or {}
        if labels.get(CONFLICT_PORT_LABEL) != "1" or not isinstance(instructions, dict):
            return instructions
        kept = copy.deepcopy(instructions)
        for section, field in (("host_config", "PortBindings"), ("config", "ports")):
            if isinstance(kept.get(section), dict):
                kept[section].pop(field, None)
        return kept

    @staticmethod
    def _is_self(container: Any) -> bool:
        labels = (container.attrs.get("Config") or {}).get("Labels") or {}
        name = str(getattr(container, "name", "")).lstrip("/").lower()
        return labels.get(SELF_LABEL) == "true" or name in {"dcc-container-updater", "container-updater"}

    @staticmethod
    def _is_self_update_helper(container: Any) -> bool:
        labels = (container.attrs.get("Config") or {}).get("Labels") or {}
        return labels.get(SELF_UPDATE_HELPER_LABEL) == "true"

    @classmethod
    def _is_internal_helper(cls, container: Any) -> bool:
        """Short-lived containers of the panel itself, hidden from the list."""
        labels = (container.attrs.get("Config") or {}).get("Labels") or {}
        return CONFLICT_PROBE_LABEL in labels or cls._is_self_update_helper(container)

    @staticmethod
    def _self_update_docker_socket_mount(container: Any) -> dict[str, Any] | None:
        mounts = container.attrs.get("Mounts") or []
        host_mounts = (container.attrs.get("HostConfig") or {}).get("Mounts") or []
        for mount in (*mounts, *host_mounts):
            destination = str(mount.get("Destination") or mount.get("Target") or "")
            if destination == "/var/run/docker.sock" and mount.get("Source"):
                return {"Source": mount["Source"], "Destination": destination, "Type": "bind"}
        binds = (container.attrs.get("HostConfig") or {}).get("Binds") or []
        for bind in binds:
            parts = str(bind).split(":", 2)
            if len(parts) >= 2 and parts[1] == "/var/run/docker.sock" and parts[0]:
                return {"Source": parts[0], "Destination": parts[1], "Type": "bind"}
        return None

    @staticmethod
    def _self_update_data_persisted(container: Any) -> bool:
        config = container.attrs.get("Config") or {}
        env = dict(item.split("=", 1) for item in config.get("Env") or [] if isinstance(item, str) and "=" in item)
        data = PurePosixPath(env.get("DCC_UPDATER_DATA", "/data"))
        if not data.is_absolute() or ".." in data.parts:
            return False
        mount = max(
            (entry for entry in container.attrs.get("Mounts") or []
             if entry.get("Destination") and data.is_relative_to(PurePosixPath(entry["Destination"]))),
            key=lambda entry: len(PurePosixPath(entry["Destination"]).parts),
            default={},
        )
        return mount.get("Type") in {"bind", "volume"} and bool(mount.get("RW"))

    def _find_self_container(self, containers: list[Any] | None = None) -> Any | None:
        if containers is None:
            containers = self.client.containers.list(all=True, ignore_removed=True)
        matches = [container for container in containers if self._is_self(container)]
        if not matches:
            return None
        hostname = os.environ.get("HOSTNAME", "").strip().lower()
        if hostname:
            current = [
                container for container in matches
                if str(getattr(container, "id", "")).lower().startswith(hostname)
                or hostname.startswith(str(getattr(container, "id", "")).lower())
            ]
            if len(current) == 1:
                return current[0]
        running = [
            container for container in matches
            if str((container.attrs.get("State") or {}).get("Status") or "").lower() == "running"
        ]
        if len(running) == 1:
            return running[0]
        if len(matches) == 1:
            return matches[0]
        preferred = [
            container for container in running
            if str(getattr(container, "name", "")).lstrip("/").lower() == "dcc-container-updater"
        ]
        if len(preferred) == 1:
            return preferred[0]
        raise RuntimeError("Znaleziono kilka kontenerów DCC Container Updater; nie można bezpiecznie wybrać panelu do aktualizacji.")

    @staticmethod
    def _active_update_helper(helper: Any) -> bool:
        state = (helper.attrs.get("State") or {}).get("Status")
        if state != "created":
            return state in {"running", "restarting", "paused"}
        # A process interrupted between Docker create and start leaves a named
        # helper behind. The handoff deadline also bounds that reservation.
        try:
            created = datetime.fromisoformat(helper.attrs["Created"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return True
        return time.time() - created < SELF_UPDATE_HANDOFF_SECONDS

    @staticmethod
    def _finished_update_helper(helper: Any) -> bool:
        state = helper.attrs.get("State") or {}
        return (
            state.get("Status") in {"exited", "dead"}
            and type(state.get("ExitCode")) is int
            and all(state.get(flag) is False for flag in ("Running", "Paused", "Restarting"))
        )

    @staticmethod
    def _helper_diagnostic(helper: Any) -> dict[str, Any]:
        attrs = helper.attrs
        state = attrs.get("State") or {}
        labels = (attrs.get("Config") or {}).get("Labels") or {}
        exit_code = state.get("ExitCode")
        reason = "Kontener pomocniczy zakończył aktualizację."
        if exit_code != 0:
            reason = "Kontener pomocniczy zakończył aktualizację błędem; sprawdź jego logi w DCC."
            try:
                output = helper.logs(tail=12).decode("utf-8", errors="replace")
                if "executable file not found" in output and "gunicorn" in output:
                    reason = "Nie uruchomiono gunicorn: brak pliku wykonywalnego. Sprawdź montowania katalogów."
                elif "przywrócono poprzedni kontener" in output:
                    reason = "Nowy panel nie przeszedł aktualizacji; przywrócono poprzedni kontener. Sprawdź logi pomocnika."
            except Exception:
                pass
        return {
            "helper_id": str(helper.id),
            "finished_at": state.get("FinishedAt"),
            "exit_code": exit_code,
            "image": sha256(attrs.get("Image")),
            "digest": sha256(labels.get(SELF_UPDATE_HELPER_LABEL + ".digest")),
            "message": reason,
        }

    def panel_update_status(
        self, all_containers: list[Any] | None = None, container: Any = None,
    ) -> dict[str, Any]:
        if all_containers is None:
            all_containers = self.client.containers.list(all=True, ignore_removed=True)
        if container is None:
            container = self._find_self_container(all_containers)
        panel = getattr(container, "attrs", {}) or {}
        state = panel.get("State") or {}
        status = {
            "current_image_id": panel.get("Image"),
            "helper_failure": None,
            "helper_active": False,
            "panel_ready": state.get("Status") == "running" and (state.get("Health") or {}).get("Status", "healthy") == "healthy",
        }
        for helper in all_containers:
            if not self._is_self_update_helper(helper):
                continue
            if str(getattr(helper, "name", "")).lstrip("/") != SELF_UPDATE_HELPER_NAME:
                continue
            state = helper.attrs.get("State") or {}
            status["helper_active"] = self._active_update_helper(helper)
            if state.get("Status") in {"exited", "dead"} and state.get("ExitCode") not in {0, None}:
                status["helper_failure"] = self._helper_diagnostic(helper)
            break
        return status

    def check_self_update(self, progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        # Short-lived jobs can disappear between Docker listing and inspect.
        all_containers = self.client.containers.list(all=True, ignore_removed=True)
        container = self._find_self_container(all_containers)
        outcome = self.panel_update_status(all_containers, container)
        if container is None:
            return {
                **outcome, "checked": False, "update_available": False,
                "message": "Nie rozpoznano kontenera DCC Container Updater na tym hoście.",
            }
        local_image = self._local_image(container)
        if local_image is None:
            return {
                **outcome, "checked": False, "update_available": False,
                "message": "Nie można odczytać lokalnego obrazu panelu; nie zmieniono działającego kontenera.",
            }
        current, image_error = self._named_local_image(container, local_image)
        if not current or normalized_repository(current) != normalized_repository(SELF_IMAGE):
            return {
                **outcome, "checked": False, "update_available": False,
                "message": image_error or "Obraz panelu nie pochodzi z oficjalnego repozytorium DCC Container Updater.",
            }
        if progress:
            progress("Sprawdzanie najnowszego obrazu DCC Container Updater…")
        comparison = self._compare_registry_image(SELF_IMAGE, local_image, container)
        available, detail = comparison.available, comparison.detail
        target = comparison.target
        outcome.update(
            target_digest=comparison.target_digest,
            target_reference_digest=comparison.reference_digest,
            target_platform=str(target.platform) if target else None,
        )
        if available is True:
            blocker = None
            if self._is_compose(container):
                blocker = "Panel jest zarządzany przez Docker Compose; jego własną aktualizację należy wykonać przez plik Compose."
            else:
                blocker = self._unsupported_reason(container) or self._port_conflict_reason(
                    container,
                    None,
                    all_containers,
                )
            if not blocker and self._self_update_docker_socket_mount(container) is None:
                blocker = "W kontenerze panelu brakuje montowania /var/run/docker.sock wymaganego do bezpiecznej podmiany."
            if not blocker and not self._self_update_data_persisted(container):
                blocker = "Katalog danych panelu musi mieć trwałe montowanie z prawem zapisu."
            return {
                **outcome,
                "checked": True,
                "update_available": True,
                "supported": not bool(blocker),
                "container_id": str(container.id),
                "current_image": current,
                "target_image": SELF_IMAGE,
                "message": blocker or "W rejestrze znaleziono nowszy obraz panelu. Możesz uruchomić aktualizację.",
            }
        if available is False:
            return {
                **outcome,
                "checked": True,
                "update_available": False,
                "current_image": current,
                "target_image": SELF_IMAGE,
                "message": "Panel DCC Container Updater jest aktualny. Nie ma nowszego obrazu.",
            }
        return {
            **outcome,
            "checked": False,
            "update_available": False,
            "current_image": current,
            "target_image": SELF_IMAGE,
            "message": f"Nie udało się sprawdzić wersji panelu. Obecny kontener działa bez zmian. {detail}",
        }

    def start_self_update(
        self, progress: Callable[[str], None] | None = None,
        prepare_restart: Callable[[str, str], None] | None = None,
        expected_digest: str | None = None,
        authorize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        *, retry: bool = False,
        archive_helper: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        checked = self.check_self_update(progress)
        active = checked.pop("helper_active", False)
        failure = checked.get("helper_failure") or {}
        if authorize:
            # Reconcile the previous attempt again just before starting.
            checked = authorize({**checked, "helper_active": active})
        checked.pop("helper_failure", None)
        target_digest = sha256(checked.get("target_digest"))
        if expected_digest is not None and target_digest != expected_digest:
            return {**checked, "started": False, "message": "Obraz w rejestrze zmienił się. Sprawdź aktualizację ponownie."}
        if active or checked.get("update_pending"):
            return {**checked, "started": False, "message": "Aktualizacja panelu już trwa."}
        reference_digest = sha256(checked.get("target_reference_digest"))
        if not checked.get("update_available") or not checked.get("supported", True) or not (target_digest and reference_digest):
            return {**checked, "started": False}
        if checked.get("retry_required") or failure.get("digest") == target_digest:
            if not retry or expected_digest != target_digest:
                return {**checked, "started": False, "retry_required": True,
                        "message": checked.get("message") if checked.get("retry_required") else failure["message"]}

        container = self.client.containers.get(str(checked["container_id"]))
        socket_mount = self._self_update_docker_socket_mount(container)
        if socket_mount is None:
            return {
                **checked, "started": False,
                "message": "Nie można uruchomić bezpiecznej podmiany: w kontenerze panelu nie znaleziono montowania /var/run/docker.sock.",
            }

        pinned_reference = f"{normalized_repository(SELF_IMAGE)}@{reference_digest}"
        helper = None
        start_requested = False
        try:
            if progress:
                progress("Pobieranie nowego obrazu panelu; obecny kontener pozostaje uruchomiony…")
            self._pull_image_with_retry(pinned_reference, platform=checked.get("target_platform"))
            image = self.client.images.get(pinned_reference)
            target_image_id = sha256(getattr(image, "id", None))
            if not target_image_id:
                raise RuntimeError("Docker nie zwrócił prawidłowego, przypiętego identyfikatora nowego obrazu.")
            if container.attrs.get("Image") == target_image_id:
                return {**checked, "started": False, "update_available": False,
                        "message": "Obraz panelu zdążył się zaktualizować; nowy kontener nie jest potrzebny."}

            for candidate in self.client.containers.list(all=True, ignore_removed=True):
                if str(getattr(candidate, "name", "")).lstrip("/") != SELF_UPDATE_HELPER_NAME:
                    continue
                try:
                    candidate.reload()
                    if str(candidate.name).lstrip("/") != SELF_UPDATE_HELPER_NAME or not self._is_self_update_helper(candidate):
                        raise RuntimeError("Nazwa kontenera pomocniczego jest zajęta przez inny kontener.")
                    if self._active_update_helper(candidate):
                        return {**checked, "started": False, "update_pending": True, "message": "Aktualizacja panelu już trwa."}
                    if not self._finished_update_helper(candidate):
                        raise RuntimeError("Nie potwierdzono zakończenia kontenera pomocniczego. Sprawdź jego stan w DCC.")
                    if archive_helper is None:
                        raise RuntimeError("Nie można zachować diagnostyki kontenera pomocniczego.")
                    previous_state = dict(candidate.attrs["State"])
                    archive_helper(self._helper_diagnostic(candidate))
                    candidate.reload()
                    if (
                        str(candidate.name).lstrip("/") != SELF_UPDATE_HELPER_NAME
                        or not self._is_self_update_helper(candidate)
                        or not self._finished_update_helper(candidate)
                        or candidate.attrs["State"] != previous_state
                    ):
                        raise RuntimeError("Stan kontenera pomocniczego zmienił się. Sprawdź aktualizację ponownie.")
                    # Remove by immutable container ID without force or volumes.
                    # Docker rejects the removal if the helper started in the meantime.
                    candidate.remove(v=False)
                except Exception as exc:
                    if not self._is_docker_not_found(exc):
                        raise
                break

            # Docker reserves the name atomically, including across processes.
            # Persist the handoff before the helper can stop the old panel.
            helper = self.client.containers.create(
                pinned_reference,
                command=["python", "/app/self_update.py", str(container.id), target_image_id, pinned_reference],
                name=SELF_UPDATE_HELPER_NAME,
                volumes={str(socket_mount["Source"]): {"bind": "/var/run/docker.sock", "mode": "rw"}},
                network_mode="none",
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                labels={SELF_UPDATE_HELPER_LABEL: "true", SELF_UPDATE_HELPER_LABEL + ".digest": target_digest},
                restart_policy={"Name": "no"},
            )
            if prepare_restart:
                prepare_restart(target_image_id, target_digest)
            if progress:
                progress("Uruchamianie pomocniczego kontenera. Panel zostanie odtworzony z zachowaniem konfiguracji i danych…")
            start_requested = True
            helper.start()
        except Exception as exc:
            if helper:
                try:
                    helper.reload()
                    state = helper.attrs.get("State") or {}
                    if state.get("Status") == "created":
                        helper.remove(v=False)
                    elif start_requested and (self._active_update_helper(helper) or state.get("ExitCode") == 0):
                        # Docker can accept start even if the client loses its response.
                        return {**checked, "started": True, "target_image_id": target_image_id,
                                "message": "Aktualizacja panelu została uruchomiona."}
                except Exception:
                    # An uncertain Docker response leaves the named helper in
                    # place. Reconciliation will establish the final outcome.
                    if start_requested:
                        return {**checked, "started": True, "target_image_id": target_image_id,
                                "message": "Oczekiwanie na potwierdzenie uruchomienia aktualizacji panelu."}
            return {
                **checked, "started": False, "handoff_failed": helper is not None,
                "message": f"Nie udało się uruchomić aktualizacji panelu. {_safe_exception_summary(exc)}",
            }
        return {
            **checked, "started": True, "target_image_id": target_image_id,
            "message": "Aktualizacja panelu została uruchomiona. Kontener zostanie bezpiecznie odtworzony z zachowaniem konfiguracji i wolumenów.",
        }

    def replace_self_from_helper(
        self, container_id: str, target_image_id: str, target_reference: str | None = None,
        *, start_stopped: bool = False,
    ) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{12,64}", str(container_id)):
            raise ValueError("Nieprawidłowy identyfikator kontenera panelu.")
        if not sha256(target_image_id):
            raise ValueError("Nieprawidłowy identyfikator obrazu aktualizacji.")
        container = self.client.containers.get(container_id)
        if not self._is_self(container):
            raise RuntimeError("Wskazany kontener nie jest oznaczonym panelem DCC Container Updater.")
        if not self._self_update_data_persisted(container):
            raise RuntimeError("Katalog danych panelu musi mieć trwałe montowanie z prawem zapisu.")
        repository = normalized_repository(SELF_IMAGE)
        if target_reference is None:
            # 1.1.9 and 1.1.10 call the new helper with only the local ID.
            image = self.client.images.get(target_image_id)
            attrs = image.attrs
            candidates = sorted(set(attrs.get("RepoDigests") or []))
            descriptor = attrs.get("Descriptor") or {}
            if descriptor.get("mediaType") in INDEX_TYPES | MANIFEST_TYPES and sha256(descriptor.get("digest")):
                candidates.insert(0, f"{repository}@{descriptor['digest']}")
        else:
            candidates = [target_reference]

        for reference in candidates:
            if normalized_repository(reference) != repository or not sha256(reference.partition("@")[2]):
                continue
            try:
                resolved = self.client.images.get(reference)
            except Exception as exc:
                if self._is_docker_not_found(exc):
                    continue
                raise
            if str(getattr(resolved, "id", "")) == target_image_id:
                return self.update_one(
                    container, reference, _allow_self=True, _image_already_pulled=True,
                    _expected_image_id=target_image_id,
                    **({"_start_replacement": True} if start_stopped else {}),
                )
        raise RuntimeError("Brak przypiętej nazwy repozytorium dla obrazu panelu; działający kontener pozostawiono bez zmian.")

    @staticmethod
    def _is_compose(container: Any) -> bool:
        labels = ((container.attrs.get("Config") or {}).get("Labels") or {})
        return bool(labels.get(COMPOSE_PROJECT_LABEL))

    @staticmethod
    def _dcc_web_proxy_attachment(
        container: Any, all_containers: list[Any] | None,
    ) -> tuple[str, str, tuple[str, ...]] | None:
        """Recognize only DCC Web's managed Caddy network and its required alias."""
        if not all_containers:
            return None
        attrs = getattr(container, "attrs", {}) or {}
        config = attrs.get("Config") or {}
        container_name = str(getattr(container, "name", "")).lstrip("/")
        if normalized_repository(str(config.get("Image") or "")) != normalized_repository(DCC_WEB_IMAGE):
            return None
        host = attrs.get("HostConfig") or {}
        if str(host.get("NetworkMode") or "default") not in {"default", "bridge"}:
            return None
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        proxy_networks = [name for name in networks if re.fullmatch(r"dcc-web-https-[a-f0-9]{10}-network", name)]
        if len(proxy_networks) != 1:
            return None
        network_name = proxy_networks[0]
        proxy_name = network_name.removesuffix("-network")
        endpoint = networks.get(network_name) or {}
        endpoint_aliases = endpoint.get("Aliases") or []
        if endpoint.get("IPAMConfig") or DCC_WEB_PROXY_ALIAS not in endpoint_aliases:
            return None
        aliases = tuple(dict.fromkeys(
            alias for alias in (container_name, DCC_WEB_PROXY_ALIAS)
            if alias in endpoint_aliases
        ))
        if DCC_WEB_PROXY_ALIAS not in aliases:
            return None

        peers = []
        for item in all_containers:
            item_attrs = getattr(item, "attrs", {}) or {}
            item_networks = (item_attrs.get("NetworkSettings") or {}).get("Networks") or {}
            if network_name in item_networks:
                peers.append(item)
        if len(peers) != 2 or not any(str(getattr(item, "id", "")) == str(getattr(container, "id", "")) for item in peers):
            return None
        proxies = [item for item in peers if str(getattr(item, "id", "")) != str(getattr(container, "id", ""))]
        if len(proxies) != 1:
            return None
        proxy = proxies[0]
        proxy_attrs = getattr(proxy, "attrs", {}) or {}
        proxy_config = proxy_attrs.get("Config") or {}
        proxy_labels = proxy_config.get("Labels") or {}
        proxy_networks = (proxy_attrs.get("NetworkSettings") or {}).get("Networks") or {}
        if (
            str(getattr(proxy, "name", "")).lstrip("/") != proxy_name
            or normalized_repository(str(proxy_config.get("Image") or "")) != normalized_repository("caddy:2")
            or proxy_labels.get(DCC_WEB_PROXY_LABEL) != container_name
            or set(proxy_networks) != {network_name}
        ):
            return None
        return network_name, proxy_name, aliases

    @staticmethod
    def _dcc_web_remote_attachment(
        container: Any, all_containers: list[Any],
    ) -> tuple[str, Any, tuple[str, ...]] | None:
        networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        matches = [name for name in networks if re.fullmatch(r"dcc-remote-access-[a-f0-9]{16}-panel", name)]
        if len(matches) != 1:
            return None
        ingress = matches[0]
        sidecar_name = ingress.removesuffix("-panel")
        egress = sidecar_name + "-egress"
        owner = sidecar_name.removeprefix("dcc-remote-access-")
        endpoint = networks[ingress] or {}
        aliases = tuple(endpoint.get("Aliases") or ())
        container_name = str(container.name).lstrip("/")
        if (DCC_REMOTE_ALIAS not in aliases or set(aliases) - {container_name, DCC_REMOTE_ALIAS}
                or any(endpoint.get(key) for key in ("IPAMConfig", "Links", "DriverOpts", "GwPriority"))):
            return None

        others = [peer for peer in all_containers if peer.id != container.id]
        sidecars = [peer for peer in others if str(peer.name).lstrip("/") == sidecar_name]
        if len(sidecars) != 1:
            return None
        sidecar = sidecars[0]
        config = sidecar.attrs.get("Config") or {}
        image = str(config.get("Image") or "")
        sidecar_networks = (sidecar.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        if ((config.get("Labels") or {}).get(DCC_REMOTE_LABEL) != owner
                or normalized_repository(image) != normalized_repository(DCC_REMOTE_REPOSITORY)
                or not re.search(r"@sha256:[a-f0-9]{64}$", image)
                or (sidecar.attrs.get("HostConfig") or {}).get("NetworkMode") != egress
                or set(sidecar_networks) != {ingress, egress}):
            return None
        for peer in others:
            if peer.id == sidecar.id:
                continue
            peer_networks = (peer.attrs.get("NetworkSettings") or {}).get("Networks") or {}
            if ingress in peer_networks or egress in peer_networks:
                return None
        return ingress, sidecar, aliases

    @staticmethod
    def _dcc_web_attachments(container: Any, all_containers: list[Any] | None):
        attrs = container.attrs
        config = attrs.get("Config") or {}
        host = attrs.get("HostConfig") or {}
        if (not all_containers
                or normalized_repository(str(config.get("Image") or "")) != normalized_repository(DCC_WEB_IMAGE)
                or str(host.get("NetworkMode") or "default") not in {"default", "bridge"}):
            return {}, None
        attachments = {}
        proxy = UpdateService._dcc_web_proxy_attachment(container, all_containers)
        if proxy:
            attachments[proxy[0]] = proxy[2]
        remote = UpdateService._dcc_web_remote_attachment(container, all_containers)
        if remote:
            attachments[remote[0]] = remote[2]
        return attachments, remote

    def _verify_remote_networks(self, container: Any, sidecar: Any, ingress_network: Any, *, require_stopped: bool = True) -> None:
        sidecar.reload()
        if require_stopped and (sidecar.attrs.get("State") or {}).get("Status") not in {"created", "exited"}:
            raise RuntimeError(DCC_REMOTE_STOP_REQUIRED)
        owner = sidecar.name.removeprefix("dcc-remote-access-")
        ingress, egress = sidecar.name + "-panel", sidecar.name + "-egress"
        sidecar_networks = (sidecar.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        web_networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        if (set(sidecar_networks) != {ingress, egress}
                or (web_networks.get(ingress) or {}).get("NetworkID") != ingress_network.id):
            raise RuntimeError(DCC_REMOTE_NETWORK_UNVERIFIED)
        for name, network, internal, allowed_peers in (
            (ingress, ingress_network, True, {container.id, sidecar.id}),
            (egress, self.client.networks.get(egress), False, {sidecar.id}),
        ):
            attrs = network.attrs
            # Docker can defer assigning a network ID on a never-started sidecar.
            endpoint_id = (sidecar_networks[name] or {}).get("NetworkID")
            if ((attrs.get("Labels") or {}).get(DCC_REMOTE_LABEL) != owner
                    or attrs.get("Driver") != "bridge" or attrs.get("Internal") is not internal
                    or (endpoint_id and endpoint_id != network.id)
                    or set(attrs.get("Containers") or {}) - allowed_peers):
                raise RuntimeError(DCC_REMOTE_NETWORK_UNVERIFIED)

    @staticmethod
    def _unsupported_reason(container: Any, all_containers: list[Any] | None = None) -> str | None:
        attrs = container.attrs
        config = attrs.get("Config") or {}
        labels = config.get("Labels") or {}
        if labels.get(DCC_REMOTE_LABEL):
            return "DCC Remote Access: aktualizuj wyłącznie przez zweryfikowane wydanie modułu i ustawienia DCC Web."
        if any(key.startswith("com.docker.swarm.") for key in labels):
            return "Kontener jest zarządzany przez Docker Swarm."
        host = attrs.get("HostConfig") or {}
        if host.get("AutoRemove"):
            return "Kontener ma włączone automatyczne usuwanie; nie można bezpiecznie zachować kopii."
        mode = str(host.get("NetworkMode") or "default")
        if mode.startswith("container:"):
            return "Kontener współdzieli przestrzeń sieciową innego kontenera."
        is_compose = bool(labels.get(COMPOSE_PROJECT_LABEL))
        if not is_compose and mode not in SUPPORTED_NETWORK_MODES:
            return "Niestandardowa sieć Docker wymaga odtworzenia endpointów; pominięto ją dla bezpieczeństwa."
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        names = set(networks)
        custom = names - {"bridge", "host", "none"}
        if not is_compose and (len(names) > 1 or custom):
            attachments, remote = UpdateService._dcc_web_attachments(container, all_containers)
            if custom and set(attachments) == custom and names <= custom | {"bridge"}:
                if remote and (remote[1].attrs.get("State") or {}).get("Status") not in {"created", "exited"}:
                    return DCC_REMOTE_STOP_REQUIRED
                return None
            if normalized_repository(str(config.get("Image") or "")) == normalized_repository(DCC_WEB_IMAGE):
                return (
                    "Nie można potwierdzić zarządzanej sieci HTTPS DCC Web. "
                    "Sprawdź kontener Caddy i dodatkowe połączenia sieciowe. "
                    "Ewentualnie usuń rozszerzenie HTTPS w ustawieniach DCC Web, zaktualizuj panel i ponownie włącz HTTPS. "
                    "Samo zatrzymanie Caddy nie usuwa połączenia sieciowego."
                )
            return "Kontener używa niestandardowej lub wielokrotnej sieci Docker."
        return None

    @staticmethod
    def _remote_update_control(container: Any, *args: str) -> bool:
        labels = (container.attrs.get("Config") or {}).get("Labels") or {}
        if labels.get(DCC_REMOTE_UPDATE_LABEL) != "1":
            return False
        scripts = (
            "/usr/local/share/dcc-web/apps/dcc-web/remote_maintenance.py",
            "/opt/dcc/apps/dcc-web/remote_maintenance.py",
        )
        for script in scripts:
            try:
                result = container.exec_run(["python", script, *args], user="10001:10001")
                if result.exit_code == 0:
                    return True
            except Exception:
                continue
        return False

    def update_blocker(self, container: Any, all_containers: list[Any] | None = None) -> str | None:
        reason = self._unsupported_reason(container, all_containers)
        if reason == DCC_REMOTE_STOP_REQUIRED and self._remote_update_control(container, "status"):
            return None
        return reason

    @staticmethod
    def _path_is_under(path: Path, roots: tuple[str, ...]) -> bool:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        for root_value in roots:
            try:
                root = Path(root_value).resolve(strict=True)
                resolved.relative_to(root)
                return True
            except (OSError, RuntimeError, ValueError):
                continue
        return False

    @staticmethod
    def automatic_dependency_blocker(container: Any, all_containers: list[Any]) -> str | None:
        """Explicit Docker dependencies need a human-controlled coordinated update."""
        host = container.attrs.get("HostConfig") or {}
        if (host.get("VolumesFrom") or host.get("Links")
                or any(str(host.get(key) or "").startswith("container:") for key in ("NetworkMode", "PidMode", "IpcMode"))):
            return "Automatyczna aktualizacja zablokowana: kontener deklaruje zależności Links, VolumesFrom lub współdzielone przestrzenie."
        identifiers = {str(container.id), str(getattr(container, "name", "")).lstrip("/")}
        own_mounts = container.attrs.get("Mounts") or []
        for other in all_containers:
            if str(other.id) == str(container.id):
                continue
            other_host = other.attrs.get("HostConfig") or {}
            for key in ("NetworkMode", "PidMode", "IpcMode"):
                value = str(other_host.get(key) or "")
                if value.startswith("container:"):
                    target = value.split(":", 1)[1]
                    if target and any(name == target or (len(target) >= 12 and name.startswith(target)) for name in identifiers):
                        return f"Automatyczna aktualizacja zablokowana: przestrzeń kontenera współdzieli usługa {other.name}."
            for value in other_host.get("VolumesFrom") or []:
                target = str(value).split(":", 1)[0].lstrip("/")
                if target in identifiers:
                    return f"Automatyczna aktualizacja zablokowana: VolumesFrom używa usługa {other.name}."
            for value in other_host.get("Links") or []:
                if str(value).split(":", 1)[0].lstrip("/") in identifiers:
                    return f"Automatyczna aktualizacja zablokowana: Links używa usługa {other.name}."
            for mount in own_mounts:
                if mount.get("Type") not in {"bind", "volume"} or mount.get("Destination") == "/var/run/docker.sock":
                    continue
                source = str((mount.get("Name") or mount.get("Source") or "") if mount.get("Type") == "volume" else mount.get("Source") or "").replace("\\", "/")
                for peer in other.attrs.get("Mounts") or []:
                    if peer.get("Type") != mount.get("Type") or not (mount.get("RW", True) or peer.get("RW", True)):
                        continue
                    peer_source = str((peer.get("Name") or peer.get("Source") or "") if peer.get("Type") == "volume" else peer.get("Source") or "").replace("\\", "/")
                    overlap = source and peer_source and (source == peer_source or (
                        mount.get("Type") == "bind" and (
                            peer_source.startswith(source.rstrip("/") + "/")
                            or source.startswith(peer_source.rstrip("/") + "/"))
                    ))
                    if overlap:
                        # Management tools observe directories rather than share
                        # application data. The updater's read-only binds and a
                        # host-PID monitor's read-only ancestor views are safe;
                        # explicit data mounts and other consumers stay blocked.
                        if peer.get("Type") == "bind" and peer.get("RW") is False:
                            host_observer = other_host.get("PidMode") == "host" and any(
                                view.get("Type") == "bind" and view.get("Source") == "/"
                                and view.get("RW") is False
                                for view in other.attrs.get("Mounts") or []
                            )
                            ancestor_view = source != peer_source and source.startswith(peer_source.rstrip("/") + "/")
                            if UpdateService._is_self(other) or (host_observer and ancestor_view):
                                continue
                        return f"Automatyczna aktualizacja zablokowana: trwałe dane współdzieli usługa {other.name}."
        return None

    def _load_compose_project(self, container: Any) -> tuple[ComposeProject | None, str | None]:
        """Read Compose's resolved model without modifying any project files."""
        labels = ((container.attrs.get("Config") or {}).get("Labels") or {})
        project = str(labels.get(COMPOSE_PROJECT_LABEL) or "")
        if not project:
            return None, None
        service = str(labels.get(COMPOSE_SERVICE_LABEL) or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", project) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", service
        ):
            return None, "Etykiety Compose nie zawierają prawidłowej nazwy projektu lub usługi."

        raw_files = str(labels.get(COMPOSE_CONFIG_FILES_LABEL) or "")
        if not raw_files:
            return None, "Brak ścieżki pliku Compose w etykietach kontenera; updater nie może bezpiecznie odtworzyć usługi."
        raw_file_values = [value.strip() for value in raw_files.split(",") if value.strip()]
        if not raw_file_values:
            return None, "Etykiety Compose nie zawierają prawidłowej ścieżki pliku."
        raw_working_dir = str(labels.get(COMPOSE_WORKING_DIR_LABEL) or "").strip()
        try:
            if raw_working_dir:
                working_dir = Path(raw_working_dir).resolve(strict=True)
            elif Path(raw_file_values[0]).is_absolute():
                working_dir = Path(raw_file_values[0]).resolve(strict=True).parent
            else:
                return None, "Compose nie podał katalogu projektu, a ścieżka pliku jest względna."
            files = tuple(
                (Path(value) if Path(value).is_absolute() else working_dir / value).resolve(strict=True)
                for value in raw_file_values
            )
        except (OSError, RuntimeError) as exc:
            return None, f"Plik Compose nie jest dostępny wewnątrz updatera ({type(exc).__name__}). Dodaj jego katalog jako montowanie tylko do odczytu."
        if not files or any(not path.is_file() for path in files):
            return None, "Nie znaleziono pliku Compose; dodaj jego katalog jako montowanie tylko do odczytu."
        if any(not self._path_is_under(path, self.compose_roots) for path in files):
            return None, "Plik Compose leży poza katalogami udostępnionymi updaterowi tylko do odczytu."

        if not working_dir.is_dir() or not self._path_is_under(working_dir, self.compose_roots):
            return None, "Katalog projektu Compose nie jest dostępny w bezpiecznych montowaniach tylko do odczytu."

        cache_key = (project, str(working_dir), *(str(path) for path in files))
        if cache_key in self._compose_cache:
            payload, error = self._compose_cache[cache_key]
            if payload is None:
                return None, error
            parsed = payload
        else:
            args = [self.compose_bin, "--project-name", project, "--project-directory", str(working_dir)]
            for path in files:
                args.extend(("--file", str(path)))
            args.extend(("config", "--format", "json"))
            try:
                completed = subprocess.run(
                    args,
                    cwd=str(working_dir),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=COMPOSE_TIMEOUT,
                )
            except FileNotFoundError:
                error = "W obrazie updatera brakuje Docker Compose CLI. Zainstaluj nowszy obraz updatera."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            except subprocess.TimeoutExpired:
                error = "Odczyt konfiguracji Compose przekroczył limit czasu; plików nie zmieniono."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            except OSError as exc:
                error = f"Nie można uruchomić Docker Compose ({type(exc).__name__})."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            if completed.returncode != 0:
                detail = (completed.stderr or "").strip().replace("\r", " ").replace("\n", " ")
                if re.search(r"is not set|defaulting to a blank string", detail, re.IGNORECASE):
                    error = "Compose nie ma wszystkich zmiennych środowiskowych projektu. Zamontuj plik .env lub uzupełnij konfigurację środowiska."
                else:
                    excerpt = detail[:260] or f"kod wyjścia {completed.returncode}"
                    error = f"Nie udało się odczytać konfiguracji Compose: {excerpt}"
                self._compose_cache[cache_key] = (None, error)
                return None, error
            if re.search(r"is not set|defaulting to a blank string", completed.stderr or "", re.IGNORECASE):
                error = "Compose nie ma wszystkich zmiennych środowiskowych projektu. Zamontuj plik .env lub uzupełnij konfigurację środowiska."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            try:
                parsed = json.loads(completed.stdout)
            except (TypeError, json.JSONDecodeError):
                error = "Docker Compose zwrócił nieczytelny model konfiguracji."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            if not isinstance(parsed, dict) or not isinstance(parsed.get("services"), dict):
                error = "Model Compose nie zawiera listy usług."
                self._compose_cache[cache_key] = (None, error)
                return None, error
            self._compose_cache[cache_key] = (parsed, None)

        if service not in (parsed.get("services") or {}):
            return None, f"Usługa {service} nie występuje w aktualnym pliku Compose."
        return ComposeProject(project, service, working_dir, files, parsed), None

    @staticmethod
    def _host_port_bindings(host_config: dict[str, Any]) -> list[tuple[str, str, str]]:
        output: list[tuple[str, str, str]] = []
        bindings = host_config.get("PortBindings") or {}
        if not isinstance(bindings, dict):
            return output
        for container_port, raw_entries in bindings.items():
            protocol = str(container_port).rsplit("/", 1)[-1].lower() if "/" in str(container_port) else "tcp"
            entries = raw_entries if isinstance(raw_entries, list) else [raw_entries]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                host_port = str(entry.get("HostPort") or "").strip()
                if not host_port or host_port == "0":
                    continue
                host_ip = str(entry.get("HostIp") or "").strip().lower()
                output.append((host_ip, host_port, protocol))
        return output

    @classmethod
    def _container_host_port_bindings(cls, container: Any) -> list[tuple[str, str, str]]:
        """Return configured and currently published bindings, without duplicates."""
        attrs = getattr(container, "attrs", {}) or {}
        bindings = cls._host_port_bindings(attrs.get("HostConfig") or {})
        seen = set(bindings)
        runtime_ports = (attrs.get("NetworkSettings") or {}).get("Ports") or {}
        if isinstance(runtime_ports, dict):
            for container_port, entries in runtime_ports.items():
                protocol = str(container_port).rsplit("/", 1)[-1].lower() if "/" in str(container_port) else "tcp"
                for entry in entries or []:
                    if not isinstance(entry, dict):
                        continue
                    host_port = str(entry.get("HostPort") or "").strip()
                    if not host_port or host_port == "0":
                        continue
                    binding = (str(entry.get("HostIp") or "").strip().lower(), host_port, protocol)
                    if binding not in seen:
                        bindings.append(binding)
                        seen.add(binding)
        return bindings

    @staticmethod
    def _ports_overlap(left: str, right: str) -> bool:
        def span(value: str) -> tuple[int, int] | None:
            match = re.fullmatch(r"(\d+)(?:-(\d+))?", value)
            if not match:
                return None
            start = int(match.group(1))
            end = int(match.group(2) or start)
            return min(start, end), max(start, end)

        left_span, right_span = span(left), span(right)
        if left_span and right_span:
            return left_span[0] <= right_span[1] and right_span[0] <= left_span[1]
        return left.lower() == right.lower()

    @staticmethod
    def _host_ips_overlap(left: str, right: str) -> bool:
        wildcards = {"", "0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0"}
        return left in wildcards or right in wildcards or left == right

    def _port_conflict_reason(
        self,
        container: Any,
        instructions: dict[str, Any] | None,
        all_containers: list[Any] | None,
    ) -> str | None:
        host = copy.deepcopy(container.attrs.get("HostConfig") or {})
        overrides = (instructions or {}).get("host_config") or {}
        if isinstance(overrides, dict):
            host.update(overrides)
        proposed = self._host_port_bindings(host)
        if not proposed and not (isinstance(overrides, dict) and "PortBindings" in overrides):
            proposed = self._container_host_port_bindings(container)
        if not proposed:
            return None

        own_id = str(getattr(container, "id", ""))
        for other in all_containers or []:
            if str(getattr(other, "id", "")) == own_id:
                continue
            for address, port, protocol in self._container_host_port_bindings(other):
                for proposed_address, proposed_port, proposed_protocol in proposed:
                    if (
                        protocol == proposed_protocol
                        and self._ports_overlap(port, proposed_port)
                        and self._host_ips_overlap(address, proposed_address)
                    ):
                        other_name = str(getattr(other, "name", "nieznany")).lstrip("/")
                        ip_label = proposed_address or "*"
                        return (
                            f"Konflikt portu hosta {ip_label}:{proposed_port}/{proposed_protocol} "
                            f"z kontenerem {other_name}. Portów nie zmieniono; popraw mapowanie przed aktualizacją."
                        )
        return None

    @staticmethod
    def _compose_depends_on(service_config: dict[str, Any]) -> set[str]:
        raw = service_config.get("depends_on") or []
        if isinstance(raw, dict):
            return {str(name) for name in raw}
        if isinstance(raw, list):
            return {str(name) for name in raw}
        return set()

    @classmethod
    def _compose_references_service(cls, service_config: dict[str, Any], target: str) -> bool:
        if target in cls._compose_depends_on(service_config):
            return True
        links = service_config.get("links") or []
        if any(str(value).split(":", 1)[0] == target for value in links):
            return True
        volumes_from = service_config.get("volumes_from") or []
        if any(str(value).split(":", 1)[0] == target for value in volumes_from):
            return True
        network_mode = str(service_config.get("network_mode") or "")
        return network_mode == f"service:{target}"

    def _compose_port_conflict(
        self,
        container: Any,
        service_config: dict[str, Any],
        all_containers: list[Any] | None,
    ) -> str | None:
        proposed: list[tuple[str, str, str]] = []
        for port in service_config.get("ports") or []:
            if not isinstance(port, dict):
                continue
            host_port = str(port.get("published") or "").strip()
            if not host_port or host_port == "0":
                continue
            proposed.append((
                str(port.get("host_ip") or "").strip().lower(),
                host_port,
                str(port.get("protocol") or "tcp").lower(),
            ))
        own_id = str(getattr(container, "id", ""))
        for other in all_containers or []:
            if str(getattr(other, "id", "")) == own_id:
                continue
            for address, port, protocol in self._container_host_port_bindings(other):
                for proposed_address, proposed_port, proposed_protocol in proposed:
                    if (
                        protocol == proposed_protocol
                        and self._ports_overlap(port, proposed_port)
                        and self._host_ips_overlap(address, proposed_address)
                    ):
                        name = str(getattr(other, "name", "nieznany")).lstrip("/")
                        return (
                            f"Konfiguracja Compose zajmuje port {proposed_address or '*'}:{proposed_port}/{proposed_protocol}, "
                            f"który jest już przypisany do kontenera {name}. Zwolnij port przed aktualizacją."
                        )
        return None

    def _compose_update_blocker(
        self,
        container: Any,
        target_image: str,
        all_containers: list[Any] | None,
    ) -> tuple[ComposeProject | None, str | None]:
        project, error = self._load_compose_project(container)
        if error or project is None:
            return None, error or "Nie udało się odczytać konfiguracji Compose."

        services = project.config.get("services") or {}
        service_config = services.get(project.service) or {}
        env_files = service_config.get("env_file") or []
        if isinstance(env_files, (str, dict)):
            env_files = [env_files]
        for env_file in env_files:
            path_value = env_file.get("path") if isinstance(env_file, dict) else env_file
            if path_value and not self._path_is_under(Path(str(path_value)), self.compose_roots):
                return project, (
                    f"Plik env_file {path_value} nie znajduje się w katalogach zamontowanych tylko do odczytu. "
                    "Dodaj jego katalog do montowań updatera."
                )
        for section in ("configs", "secrets"):
            resources = project.config.get(section) or {}
            if not isinstance(resources, dict):
                continue
            for resource in resources.values():
                if isinstance(resource, dict) and resource.get("file"):
                    path_value = str(resource["file"])
                    if not self._path_is_under(Path(path_value), self.compose_roots):
                        return project, (
                            f"Plik {section} {path_value} nie znajduje się w katalogach zamontowanych tylko do odczytu. "
                            "Dodaj jego katalog do montowań updatera."
                        )
        compose_image = str(service_config.get("image") or "").strip()
        if not compose_image:
            return project, "Usługa Compose nie deklaruje pola image; updater nie buduje obrazów ze źródeł."
        if not same_image_reference(compose_image, target_image):
            return project, (
                f"Plik Compose wskazuje obraz {compose_image}, a wykryta aktualizacja to {target_image}. "
                f"Zmień pole image usługi w pliku Compose na {target_image}; updater nie edytuje plików projektu."
            )
        for volume in service_config.get("volumes") or []:
            if not isinstance(volume, dict) or volume.get("type") != "bind":
                continue
            source = Path(str(volume.get("source") or ""))
            if not source.is_absolute() or not self._path_is_under(source, self.compose_roots):
                return project, (
                    f"Bind mount {source or '(brak ścieżki)'} leży poza katalogami udostępnionymi updaterowi tylko do odczytu. "
                    "Dodaj jego katalog do montowań DCC lub aktualizuj projekt ręcznie."
                )

        replicas = []
        for item in all_containers or []:
            item_labels = ((getattr(item, "attrs", {}).get("Config") or {}).get("Labels") or {})
            if (
                item_labels.get(COMPOSE_PROJECT_LABEL) == project.project
                and item_labels.get(COMPOSE_SERVICE_LABEL) == project.service
            ):
                replicas.append(item)
        if len(replicas) != 1:
            return project, (
                f"Usługa Compose ma {len(replicas)} kontenerów/replik. Aktualizator obsługuje tylko pojedynczą replikę, "
                "aby nie zatrzymać kilku instancji naraz."
            )
        state = (container.attrs.get("State") or {}).get("Status")
        if state != "running":
            return project, "Kontener Compose nie działa. Aktualizator nie uruchamia usług, które były wcześniej zatrzymane."

        dependents = sorted(
            str(name)
            for name, other_config in services.items()
            if name != project.service
            and self._compose_references_service(
                other_config if isinstance(other_config, dict) else {},
                project.service,
            )
        )
        if dependents:
            return project, (
                "Usługi Compose zależne od tego kontenera: " + ", ".join(dependents)
                + ". Aktualizacja mogłaby przerwać ich pracę; najpierw zaktualizuj je razem w pliku Compose."
            )

        service_volumes = {
            (str(volume.get("type")), str(volume.get("source")))
            for volume in service_config.get("volumes") or []
            if isinstance(volume, dict)
            and volume.get("type") in {"volume", "bind"}
            and volume.get("source")
        }
        shared_volumes = []
        for name, other_config in services.items():
            if name == project.service or not isinstance(other_config, dict):
                continue
            other_volumes = {
                (str(volume.get("type")), str(volume.get("source")))
                for volume in other_config.get("volumes") or []
                if isinstance(volume, dict)
                and volume.get("type") in {"volume", "bind"}
                and volume.get("source")
            }
            shared_volumes.extend(sorted(source for _kind, source in service_volumes & other_volumes))
        if shared_volumes:
            return project, (
                "Usługa współdzieli wolumen lub bind mount Compose z inną usługą ("
                + ", ".join(sorted(set(shared_volumes)))
                + "); aktualizację należy wykonać wspólnie dla całego projektu."
            )

        own_networks = set(
            str(name)
            for name in ((container.attrs.get("NetworkSettings") or {}).get("Networks") or {})
            if name
        )
        own_network_mode = str((container.attrs.get("HostConfig") or {}).get("NetworkMode") or "")
        if own_network_mode == "host":
            own_networks.add("host")
        for other in all_containers or []:
            if str(getattr(other, "id", "")) == str(getattr(container, "id", "")):
                continue
            other_attrs = getattr(other, "attrs", {}) or {}
            other_networks = set(
                str(name)
                for name in ((other_attrs.get("NetworkSettings") or {}).get("Networks") or {})
                if name
            )
            other_network_mode = str((other_attrs.get("HostConfig") or {}).get("NetworkMode") or "")
            if other_network_mode == "host":
                other_networks.add("host")
            shared_networks = sorted(own_networks & other_networks)
            if shared_networks:
                name = str(getattr(other, "name", "nieznany")).lstrip("/")
                return project, (
                    f"Kontener {name} współdzieli sieć Docker {', '.join(shared_networks)}. "
                    "Nie można bezpiecznie wykluczyć zależności; aktualizacja pojedynczej usługi została zablokowana. "
                    "Zaktualizuj cały projekt Compose ręcznie."
                )

        conflict = self._compose_port_conflict(container, service_config, all_containers)
        if conflict:
            return project, conflict
        return project, None

    def _catalog_candidate(self, image: str, apps: list[dict[str, Any]]) -> UpdateCandidate | None:
        if "@" in image:
            return None
        matches = [
            app for app in apps
            if normalized_repository(str(app.get("image", ""))) == normalized_repository(image)
        ]
        if not matches:
            return None
        current_repo, current_tag = image_reference(image)
        current_version = version_tuple(current_tag)
        app = matches[0]
        instructions = self._catalog_update_instructions(image, apps)
        target = str(app["image"])
        _target_repo, target_tag = image_reference(target)
        target_version = version_tuple(target_tag)
        release_version = version_tuple(str(app.get("latest_release", "")))

        if normalized_repository(target) != normalized_repository(image):
            return None
        if not same_image_reference(target, image):
            if current_version and target_version and compare_versions(target_version, current_version) <= 0:
                return UpdateCandidate(False, target, "katalog DCC", "Zainstalowana wersja nie jest starsza od katalogowej.")
            if current_version and not target_version and release_version:
                if compare_versions(release_version, current_version) <= 0:
                    return UpdateCandidate(False, target, "katalog DCC", "Zainstalowana wersja nie jest starsza od katalogowej.")
            return UpdateCandidate(
                True,
                target,
                "katalog DCC",
                f"Katalog DCC wskazuje obraz {target}.",
                instructions,
            )
        return None

    def _compare_registry_image(
        self, image: str, local_image: Any, container: Any = None,
        distributions: dict[str, dict] | None = None,
    ) -> RegistryComparison:
        unknown = "Rejestr nie udostępnił porównywalnego digestu obrazu."
        local_missing = "Lokalny obraz nie zawiera porównywalnych metadanych digestu (brak RepoDigests lub identyfikatora konfiguracji dla tego sterownika Docker)."
        platform_missing = "Nie można ustalić architektury lokalnego obrazu kontenera."
        matched = "Porównano digest obrazu z rejestrem."
        local = getattr(local_image, "attrs", {}) or {}
        if not local:
            return RegistryComparison(None, local_missing)
        container_attrs = getattr(container, "attrs", {}) or {}
        running = container_attrs.get("ImageManifestDescriptor") or {}
        descriptor = local.get("Descriptor") or {}
        platform = (Platform.from_metadata(running.get("platform"))
                    or Platform.from_metadata(descriptor.get("platform")) or Platform.from_metadata(local))
        manifest = sha256(running.get("digest"))
        if not manifest and descriptor.get("mediaType") in MANIFEST_TYPES:
            manifest = sha256(descriptor.get("digest"))
        repository = normalized_repository(image)
        known_digests = {
            sha256(value.partition("@")[2]) for value in (local.get("RepoDigests") or [])
            if isinstance(value, str) and normalized_repository(value) == repository
        } - {None}
        if manifest:
            known_digests.add(manifest)
        descriptor_digest = sha256(descriptor.get("digest"))
        if descriptor_digest and (descriptor.get("mediaType") in INDEX_TYPES
                                  or (not manifest and descriptor.get("mediaType") in MANIFEST_TYPES)):
            known_digests.add(descriptor_digest)

        pin = image.partition("@")[2]
        for attempt in range(len(REGISTRY_RETRY_DELAYS) + 1):
            try:
                auth = self.registry_auth_loader(image) if self.registry_auth_loader else None
                distribution = distributions.get(image) if distributions is not None else None
                if distribution is None:
                    distribution = self.client.api.inspect_distribution(image, **({"auth_config": auth} if auth else {}))
                root = distribution.get("Descriptor") or {}
                remote_digest = sha256(root.get("digest"))
                if not remote_digest or (pin and pin != remote_digest):
                    return RegistryComparison(None, unknown)
                if distributions is not None:
                    distributions[image] = distribution
                platforms = [
                    value for item in (distribution.get("Platforms") or [])
                    if (value := Platform.from_metadata(item))
                ]
                if platform and platforms and not any(platform.matches(item, exact=False) for item in platforms):
                    names = ", ".join(sorted({str(item) for item in platforms}))
                    return RegistryComparison(
                        None, f"Obraz w rejestrze nie zawiera wariantu {platform}. Dostępne platformy: {names}.",
                    )
                if remote_digest in known_digests:
                    return RegistryComparison(False, matched)
                if not platform:
                    return RegistryComparison(None, platform_missing)

                compatible = [item for item in platforms if platform.matches(item)]
                config_id = None
                if manifest and root.get("mediaType") in MANIFEST_TYPES and len(compatible) == 1:
                    # For a single manifest the Engine already read the platform
                    # from its config, including for Engine-configured mirrors.
                    target = PlatformImage(remote_digest, None, compatible[0])
                else:
                    try:
                        target = RegistryDocuments(repository, auth).platform_image(root, platform)
                    except (RegistryConnectionError, RegistryTimeout):
                        if pin or len(compatible) != 1 or root.get("mediaType") not in INDEX_TYPES | MANIFEST_TYPES:
                            raise
                        config_id = self._classic_config_id(getattr(local_image, "id", None), descriptor)
                        if not (manifest or config_id):
                            return RegistryComparison(None, local_missing)
                        target = self._registry_platform_through_daemon(repository, root, compatible[0])

                # Equality with an opaque RepoDigest can confirm a match. Its
                # absence, or inequality with an index, is never an update signal.
                if target.manifest and target.manifest in known_digests:
                    return RegistryComparison(False, matched, target)
                if manifest and target.manifest:
                    running_digest, target_digest = manifest, target.manifest
                elif target.config:
                    config_id = config_id or self._classic_config_id(getattr(local_image, "id", None), descriptor)
                    if not config_id:
                        return RegistryComparison(None, local_missing)
                    running_digest, target_digest = config_id, target.config
                else:
                    return RegistryComparison(None, unknown)
                available = running_digest != target_digest
                if pin and available:
                    return RegistryComparison(None, "Uruchomiony obraz nie odpowiada przypiętemu digestowi.", target)
                return RegistryComparison(available, matched, target, target_digest, target.manifest or remote_digest)
            except ImageMetadataError as exc:
                if distributions is not None:
                    distributions.pop(image, None)
                return RegistryComparison(None, str(exc))
            except Exception as exc:
                if distributions is not None:
                    distributions.pop(image, None)
                if attempt < len(REGISTRY_RETRY_DELAYS) and _is_transient_registry_error(exc):
                    time.sleep(REGISTRY_RETRY_DELAYS[attempt])
                    continue
                return RegistryComparison(None, friendly_registry_error(exc, "Sprawdzanie rejestru"))
        return RegistryComparison(None, unknown)

    def _registry_platform_through_daemon(self, repository: str, root: dict, platform: Platform) -> PlatformImage:
        # Docker already resolved the immutable registry descriptor. Reuse its
        # cached platform when possible, and delegate any pull to its own trust
        # and transport settings without moving a tag.
        reference = f"{repository}@{root['digest']}"
        try:
            attrs = self._cached_platform_metadata(reference, platform)
        except NotFound:
            self._pull_image_with_retry(reference, platform=str(platform))
            attrs = self._cached_platform_metadata(reference, platform)

        descriptor = attrs.get("Descriptor") or {}
        actual = Platform.from_metadata(descriptor.get("platform")) or Platform.from_metadata(attrs)
        if actual and platform.matches(actual):
            manifest = sha256(descriptor.get("digest")) if descriptor.get("mediaType") in MANIFEST_TYPES else None
            if manifest:
                return PlatformImage(manifest, None, actual)
            config = self._classic_config_id(attrs.get("Id"), descriptor)
            if config:
                # The classic store exposes the config ID for the requested image.
                # Only a single-manifest root is also a platform manifest.
                manifest = root["digest"] if root.get("mediaType") in MANIFEST_TYPES else None
                return PlatformImage(manifest, config, actual)
        raise ImageMetadataError("Docker nie udostępnił porównywalnego digestu dla wymaganej platformy.")

    def _cached_platform_metadata(self, reference: str, platform: Platform) -> dict:
        attrs = self.client.images.get(reference).attrs
        if (attrs.get("Descriptor") or {}).get("mediaType") in INDEX_TYPES:
            spec = {"os": platform.os, "architecture": platform.architecture}
            if platform.variant:
                spec["variant"] = platform.variant
            if platform.os_version:
                spec["os.version"] = platform.os_version
            return self._inspect_image_for_platform(reference, spec)
        return attrs

    def _classic_config_id(self, image_id: Any, descriptor: dict) -> str | None:
        # Docker's classic store identifies images by config ID. The containerd
        # store returns a manifest or index ID even when RepoDigests is empty.
        if descriptor:
            return None
        info = getattr(self.client, "info", lambda: None)()
        if not isinstance(info, dict) or info.get("Driver") not in {
            "overlay", "overlay2", "vfs", "btrfs", "zfs", "fuse-overlayfs", "aufs", "devicemapper", "windowsfilter",
        }:
            return None
        if ["driver-type", "io.containerd.snapshotter.v1"] in (info.get("DriverStatus") or []):
            return None
        return sha256(image_id)

    def _registry_digest(
        self, image: str, local_image: Any, container: Any = None,
        distributions: dict[str, dict] | None = None,
    ) -> tuple[bool | None, str]:
        result = self._compare_registry_image(image, local_image, container, distributions)
        return result.available, result.detail

    def _local_image(self, container: Any) -> Any:
        image_id = container.attrs.get("Image")
        try:
            return self.client.images.get(image_id) if image_id else container.image
        except Exception:
            # Docker SDK's image property performs another daemon lookup. A
            # running container can outlive deleted image metadata, so this
            # fallback may raise ImageNotFound too. Keep inventory readable;
            # never substitute the current tag for the missing original image.
            try:
                return getattr(container, "image", None)
            except Exception:
                return None

    @staticmethod
    def _named_local_image(container: Any, local_image: Any) -> tuple[str, str | None]:
        current = str(((container.attrs.get("Config") or {}).get("Image")) or "").strip()
        if current and not current.startswith("sha256:"):
            return current, None
        tags = sorted({
            str(tag).strip()
            for tag in ((getattr(local_image, "attrs", {}) or {}).get("RepoTags") or [])
            if tag and tag != "<none>:<none>"
        })
        if len(tags) == 1:
            return tags[0], None
        if not tags:
            return "", "Obraz kontenera ma tylko digest; lokalny obraz nie zawiera tagu, który można sprawdzić ani pobrać."
        return "", "Obraz kontenera ma kilka tagów i updater nie może bezpiecznie ustalić, którego użyć."

    def _compose_candidate(
        self,
        current_image: str,
        compose_image: str,
    ) -> UpdateCandidate | None:
        desired = str(compose_image or "").strip()
        if not desired or desired == current_image:
            return None
        if normalized_repository(desired) != normalized_repository(current_image):
            return None
        _repo, current_tag = image_reference(current_image)
        _repo, desired_tag = image_reference(desired)
        current_version = version_tuple(current_tag)
        desired_version = version_tuple(desired_tag)
        if current_version and desired_version and compare_versions(desired_version, current_version) > 0:
            return UpdateCandidate(True, desired, "plik Compose", f"Plik Compose wskazuje nowszy obraz {desired}.")
        return None

    def inspect_container(
        self,
        container: Any,
        apps: list[dict[str, Any]],
        catalog_error: str | None = None,
        all_containers: list[Any] | None = None,
        *,
        distributions: dict[str, dict] | None = None,
    ) -> dict[str, Any]:
        attrs = container.attrs
        config = attrs.get("Config") or {}
        local_image = self._local_image(container)
        current, image_error = self._named_local_image(container, local_image)
        compose = self._is_compose(container)
        compose_project: ComposeProject | None = None
        compose_error: str | None = None
        windows_project = windows_cinema_project(attrs)
        if compose and not windows_project:
            compose_project, compose_error = self._load_compose_project(container)
            if compose_project:
                service_config = compose_project.config["services"][compose_project.service]
                compose_image = str(service_config.get("image") or "").strip()
                if image_error and compose_image:
                    current, image_error = compose_image, None
        result: dict[str, Any] = {
            "id": str(container.id),
            "name": str(getattr(container, "name", container.id)).lstrip("/"),
            "current_image": current,
            "target_image": current,
            "update_available": False,
            "supported": True,
            "auto_update_supported": not compose,
            "source": "",
            "status": str((attrs.get("State") or {}).get("Status") or getattr(container, "status", "unknown")),
            "message": "",
            "check_error": False,
            "is_panel": self._is_self(container),
            "is_compose": compose,
            "persistent_mounts": sorted({
                str(mount.get("Destination") or "")
                for mount in attrs.get("Mounts") or []
                if mount.get("Type") in {"volume", "bind"}
                and mount.get("Destination") and mount.get("Destination") != "/var/run/docker.sock"
            }),
            "has_update_instructions": bool(self._catalog_update_instructions(current, apps)) if current else False,
        }
        if self._is_self(container):
            if not self.external_orchestrator:
                result.update(supported=False, auto_update_supported=False, message="To jest panel aktualizujący; pominięto aktualizację samego panelu.")
                return result
            return self._inspect_external_updater(container, local_image, current, result, all_containers, distributions)
        runtime_blocker = self.update_blocker(container, all_containers)
        if not current:
            result.update(
                supported=False,
                auto_update_supported=False,
                message=runtime_blocker or image_error or "Kontener nie przechowuje nazwy obrazu, której można użyć do pobrania aktualizacji.",
            )
            return result

        registry_image = current
        if windows_project:
            name = current.split("@", 1)[0]
            if version_tuple(image_reference(name)[1]):
                registry_image = name
        candidate = self._catalog_candidate(registry_image, apps)
        if compose and compose_project:
            service_config = compose_project.config["services"][compose_project.service]
            compose_image = str(service_config.get("image") or "").strip()
            file_candidate = self._compose_candidate(current, compose_image)
            if file_candidate and file_candidate.available:
                catalog_version = version_tuple(image_reference(candidate.target_image)[1]) if candidate and candidate.available else None
                file_version = version_tuple(image_reference(file_candidate.target_image)[1])
                if (
                    not (candidate and candidate.available)
                    or file_candidate.target_image == candidate.target_image
                    or (catalog_version and file_version and compare_versions(file_version, catalog_version) > 0)
                ):
                    candidate = file_candidate

        if candidate and candidate.available:
            blocker = runtime_blocker
            if windows_project and not blocker:
                result["windows_cinema_project"] = windows_project
                blocker = "Compose z Windows wymaga lokalnej procedury aktualizacji."
            elif compose:
                _project, compose_blocker = self._compose_update_blocker(container, candidate.target_image, all_containers)
                blocker = blocker or compose_blocker
            else:
                port_blocker = self._port_conflict_reason(container, candidate.update_instructions, all_containers)
                if port_blocker and not runtime_blocker:
                    result.update(
                        supported=False,
                        auto_update_supported=False,
                        source=candidate.source,
                        message=port_blocker,
                    )
                    return result
                blocker = blocker or port_blocker
            result.update(
                update_available=True,
                target_image=candidate.target_image,
                source=candidate.source,
                message=f"{candidate.message} {blocker}" if blocker else candidate.message,
                has_update_instructions=bool(candidate.update_instructions) and not compose,
                supported=not bool(blocker),
                auto_update_supported=not compose and not bool(blocker),
            )
            return result
        if candidate:
            result.update(source=candidate.source, message=candidate.message)
        available, digest_message = self._registry_digest(registry_image, local_image, container, distributions)
        if available is True:
            target = registry_image
            source = "digest rejestru"
            message = "Ten sam tag wskazuje w rejestrze nowszy obraz."
            if compose and compose_project:
                service_config = compose_project.config["services"][compose_project.service]
                file_image = str(service_config.get("image") or "").strip()
                file_candidate = self._compose_candidate(current, file_image)
                if file_candidate and file_candidate.available:
                    target, source, message = file_candidate.target_image, file_candidate.source, file_candidate.message
            if windows_project and not runtime_blocker and not catalog_error:
                result["windows_cinema_project"] = windows_project
                blocker = "Compose z Windows wymaga lokalnej procedury aktualizacji."
            elif compose:
                _project, blocker = self._compose_update_blocker(container, target, all_containers)
            else:
                instructions = self._keep_repaired_ports(container, self._catalog_update_instructions(current, apps))
                blocker = self._port_conflict_reason(container, instructions, all_containers)
            blocker = runtime_blocker or blocker
            result.update(
                update_available=True,
                target_image=target,
                source=source,
                message=f"{message} {blocker}" if blocker else message,
                supported=not bool(blocker),
                auto_update_supported=not compose and not bool(blocker),
                check_error=bool(catalog_error),
            )
            if catalog_error:
                result["message"] = f"{result['message']} Nie udało się zweryfikować nowszego taga w katalogu DCC: {catalog_error}"
        elif available is False:
            blocker = runtime_blocker or compose_error
            if catalog_error:
                detail = "Nie można potwierdzić, czy aplikacja ma nowszy tag, ponieważ katalog DCC jest niedostępny."
                if blocker:
                    detail = f"{blocker} {detail}"
                result.update(
                    source=result["source"] or "digest rejestru",
                    message=f"{detail} Digest bieżącego taga nie wykazuje nowego obrazu. {catalog_error}",
                    supported=False,
                    auto_update_supported=False,
                    check_error=True,
                )
                return result
            result.update(
                source=result["source"] or "digest rejestru",
                message=blocker or "Obraz jest aktualny.",
                supported=not bool(blocker),
                auto_update_supported=not compose and not bool(blocker),
            )
        else:
            blocker = runtime_blocker or compose_error
            result.update(
                source=result["source"] or "rejestr",
                message=" ".join(value for value in (blocker, catalog_error or digest_message) if value),
                supported=not bool(blocker or catalog_error),
                auto_update_supported=not compose and not bool(blocker or catalog_error),
                check_error=True,
            )
        return result

    def inventory(self) -> list[dict[str, Any]]:
        """List local containers without loading the catalog or contacting registries."""
        results = []
        for container in self.client.containers.list(all=True, ignore_removed=True):
            if self._is_internal_helper(container):
                continue
            attrs = container.attrs
            image = str((attrs.get("Config") or {}).get("Image") or "")
            panel = self._is_self(container)
            results.append({
                "id": str(container.id),
                "name": str(getattr(container, "name", container.id)).lstrip("/"),
                "current_image": image,
                "target_image": "",
                "status": str((attrs.get("State") or {}).get("Status") or getattr(container, "status", "unknown")),
                "is_panel": panel,
                "is_compose": self._is_compose(container),
                "supported": False,
                "auto_update_supported": False,
                "update_available": False,
                "check_error": False,
                "scan_pending": not panel,
                "checked_at": None,
                "message": "To jest panel aktualizujący; pominięto aktualizację samego panelu." if panel
                           else "Nie sprawdzono jeszcze aktualizacji tego kontenera.",
            })
        return results

    def scan(
        self, progress: Callable[[str], None] | None = None, *, container_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self._compose_cache.clear()
        distributions: dict[str, dict] = {}
        containers = [
            container for container in self.client.containers.list(all=True, ignore_removed=True)
            if not self._is_internal_helper(container)
        ]
        # Keep all local metadata for dependency/port checks, but inspect remote
        # images only for the explicitly requested, exact container IDs.
        by_id = {str(container.id): container for container in containers}
        selected_ids = list(dict.fromkeys(container_ids)) if container_ids is not None else list(by_id)
        if not selected_ids:
            return []
        apps, catalog_error = self._catalog() if any(value in by_id for value in selected_ids) else ([], None)
        results = []
        for index, container_id in enumerate(selected_ids, start=1):
            container = by_id.get(container_id)
            if container is None:
                results.append({
                    "id": container_id, "name": container_id, "status": "error",
                    "supported": False, "auto_update_supported": False, "update_available": False,
                    "check_error": True, "missing": True, "scan_pending": False, "checked_at": time.time(),
                    "message": "Kontener nie jest już dostępny. Odśwież skan.",
                })
                continue
            if progress:
                progress(f"Sprawdzanie kontenera {index}/{len(selected_ids)}: {getattr(container, 'name', container.id)}")
            try:
                item = self.inspect_container(container, apps, catalog_error, containers, distributions=distributions)
                reason = self.automatic_dependency_blocker(container, containers)
                if reason:
                    item.update(auto_update_supported=False, auto_update_reason=reason)
                results.append(item)
            except Exception as exc:
                results.append({
                    "id": str(container.id),
                    "name": str(getattr(container, "name", container.id)).lstrip("/"),
                    "current_image": "",
                    "target_image": "",
                    "update_available": False,
                    "supported": False,
                    "source": "",
                    "status": "error",
                    "message": f"Nie udało się odczytać kontenera: {type(exc).__name__}",
                    "check_error": True,
                    "auto_update_supported": False,
                })
            results[-1].update(checked_at=time.time(), scan_pending=False)
        return results

    @staticmethod
    def _container_image_platform(container: Any) -> dict[str, str] | None:
        descriptor = container.attrs.get("ImageManifestDescriptor") or {}
        platform = descriptor.get("platform") if isinstance(descriptor, dict) else None
        if not isinstance(platform, dict):
            return None
        result = {key: platform.get(key) for key in ("os", "architecture", "variant") if platform.get(key)}
        if not all(key in result for key in ("os", "architecture")) or not all(
            isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", value)
            for value in result.values()
        ):
            return None
        return result

    def _image_config_for_platform(self, image: Any, platform: dict[str, str] | None,
                                   expected_manifest: str | None = None) -> dict[str, Any]:
        attrs = image.attrs
        def matches(value: dict[str, Any]) -> bool:
            variant = value.get("Variant")
            # Docker image inspect can omit the default arm64/v8 variant.
            if not variant and value.get("Architecture") == "arm64":
                variant = "v8"
            return (value.get("Os") == platform["os"] and value.get("Architecture") == platform["architecture"]
                    and (not platform.get("variant") or variant == platform["variant"]))
        if platform and (not matches(attrs) or (expected_manifest and attrs.get("Id") != expected_manifest)):
            attrs = self._inspect_image_for_platform(image.id, platform)
            if not isinstance(attrs, dict) or not matches(attrs) or (expected_manifest and attrs.get("Id") != expected_manifest):
                raise RuntimeError("Docker did not return the selected image platform metadata.")
        config = attrs.get("Config")
        if not isinstance(config, dict):
            raise RuntimeError("Docker did not return image configuration.")
        return config

    def _inspect_image_for_platform(self, reference: str, platform: dict[str, str]) -> dict:
        # Docker SDK 7.x does not expose the Engine's platform-specific inspect
        # option. Generic index inspection can return the host defaults.
        api = self.client.api
        response = api._get(api._url("/images/{0}/json", reference), params={"platform": json.dumps(platform)})
        return api._result(response, True)

    def _create_config(
        self,
        container: Any,
        target_image: str,
        update_instructions: dict[str, Any] | None = None,
        *,
        target_image_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        attrs = container.attrs
        config = attrs.get("Config") or {}
        old_image_config = {}
        if target_image_config is not None:
            try:
                platform = self._container_image_platform(container)
                descriptor = attrs.get("ImageManifestDescriptor") or {}
                manifest = descriptor.get("digest") if platform and isinstance(descriptor, dict) else None
                old_image_config = self._image_config_for_platform(container.image, platform, manifest)
            except Exception:
                pass

        def process_setting(field: str) -> Any:
            current = config.get(field)
            missing = object()
            old_default = old_image_config.get(field, missing)
            if target_image_config is None or old_default is missing:
                return current
            normalize = lambda value: None if value is None or value == [] else value
            if normalize(current) == normalize(old_default):
                return target_image_config.get(field)
            return current

        def environment_setting() -> Any:
            current = config.get("Env")
            if target_image_config is None:
                return current

            def parse(values: Any) -> dict[str, str] | None:
                if values is None:
                    return {}
                if not isinstance(values, list):
                    return None
                result = {}
                for item in values:
                    if not isinstance(item, str):
                        return None
                    key, separator, value = item.partition("=")
                    if not separator or not key or key in result:
                        return None
                    result[key] = value
                return result

            runtime = parse(current)
            old = parse(old_image_config.get("Env"))
            new = parse(target_image_config.get("Env"))
            logger = logging.getLogger(__name__)
            if "Env" not in old_image_config or "Env" not in target_image_config or any(value is None for value in (runtime, old, new)):
                logger.warning("Image environment origin uncertain; preserving existing environment overrides (values omitted).")
                return current
            # Docker records merged Env, not the original CLI arguments. Equal
            # values are inferred image defaults; a deliberately identical
            # override cannot be identified. Compose services use Compose itself.
            # Preserve credential-like entries conservatively when equality is ambiguous.
            sensitive = re.compile(r"(?:^|_)(?:PASSWORD|PASSWD|PASS|TOKEN|SECRET|CREDENTIALS?|APIKEY|API_KEY|PRIVATE_KEY)(?:_|$)", re.I)
            inherited = {key for key, value in runtime.items()
                         if key in old and old[key] == value and new.get(key) != value
                         and not sensitive.search(key)}
            ambiguous = sum(key in old and old[key] == value and new.get(key) != value
                            and bool(sensitive.search(key)) for key, value in runtime.items())
            if inherited or ambiguous:
                logger.warning("Image environment migration: %d changed/removed defaults inferred, %d credential-like defaults preserved; identical explicit overrides cannot be distinguished (values omitted).",
                               len(inherited), ambiguous)
            # Docker merges omitted keys with target-image defaults. Explicit
            # differences, empty values and user-only keys remain untouched.
            return [item for item in (current or []) if item.partition("=")[0] not in inherited]

        host = copy.deepcopy(attrs.get("HostConfig") or {})
        for generated in ("ContainerIDFile", "Cgroup", "MaskedPaths", "ReadonlyPaths"):
            host.pop(generated, None)

        # Docker inspect reports actual mounts separately; re-add anonymous volumes too,
        # so the replacement attaches to the same persistent volume instead of a new one.
        mounts = list(host.get("Mounts") or [])
        covered_targets = {str(mount.get("Target") or mount.get("Destination") or "") for mount in mounts}
        for bind in host.get("Binds") or []:
            parts = str(bind).split(":")
            if len(parts) >= 2:
                covered_targets.add(parts[-2] if parts[-1] in {"ro", "rw"} else parts[-1])
        runtime_mounts = attrs.get("Mounts") or []
        for mount in runtime_mounts:
            target = str(mount.get("Destination") or "")
            if not target or target in covered_targets:
                continue
            mount_type = str(mount.get("Type") or "")
            if mount_type == "bind":
                spec = {
                    "Type": "bind",
                    "Source": mount.get("Source"),
                    "Target": target,
                    "ReadOnly": not bool(mount.get("RW", True)),
                }
                propagation = mount.get("Propagation")
                if propagation:
                    spec["BindOptions"] = {"Propagation": propagation}
                mounts.append(spec)
                covered_targets.add(target)
            elif mount_type == "volume" and mount.get("Name"):
                mounts.append({
                    "Type": "volume",
                    "Source": mount["Name"],
                    "Target": target,
                    "ReadOnly": not bool(mount.get("RW", True)),
                })
                covered_targets.add(target)
        if mounts:
            host["Mounts"] = mounts

        instructions = update_instructions or {}
        if not isinstance(instructions, dict) or set(instructions) - {"config", "host_config"}:
            raise ValueError("Instrukcje aktualizacji muszą zawierać wyłącznie config i host_config.")
        config_overrides = instructions.get("config") or {}
        host_overrides = instructions.get("host_config") or {}
        if not isinstance(config_overrides, dict) or set(config_overrides) - CONFIG_UPDATE_FIELDS:
            raise ValueError("Instrukcje aktualizacji zawierają nieobsługiwane pola config.")
        if not isinstance(host_overrides, dict) or set(host_overrides) - HOST_CONFIG_UPDATE_FIELDS:
            raise ValueError("Instrukcje aktualizacji zawierają nieobsługiwane lub niebezpieczne pola host_config.")
        host.update(copy.deepcopy(host_overrides))

        create_options = {
            "image": target_image,
            "command": process_setting("Cmd"),
            "hostname": config.get("Hostname"),
            "user": process_setting("User"),
            "detach": True,
            "stdin_open": bool(config.get("OpenStdin")),
            "tty": bool(config.get("Tty")),
            "ports": config.get("ExposedPorts"),
            "environment": environment_setting(),
            "volumes": config.get("Volumes"),
            "network_disabled": bool(config.get("NetworkDisabled")),
            "entrypoint": process_setting("Entrypoint"),
            "working_dir": process_setting("WorkingDir"),
            "domainname": config.get("Domainname"),
            "host_config": host,
            "mac_address": config.get("MacAddress"),
            "labels": config.get("Labels"),
            "stop_signal": process_setting("StopSignal"),
            "healthcheck": process_setting("Healthcheck"),
            "stop_timeout": config.get("StopTimeout"),
            "runtime": config.get("Runtime"),
        }
        create_options.update(copy.deepcopy(config_overrides))
        return self.client.api.create_container_config(
            **create_options,
        )

    def _wait_until_healthy(self, container: Any) -> None:
        deadline = time.monotonic() + self.wait_seconds
        healthcheck = (container.attrs.get("Config") or {}).get("Healthcheck") or {}
        has_healthcheck = bool(healthcheck and healthcheck.get("Test") != ["NONE"])
        last_status = "nieznany"
        while time.monotonic() <= deadline:
            container.reload()
            state = container.attrs.get("State") or {}
            status = state.get("Status")
            last_status = str(status or "nieznany")
            health = (state.get("Health") or {}).get("Status")
            if status == "restarting":
                time.sleep(1)
                continue
            if status != "running":
                raise RuntimeError(f"Nowy kontener zakończył pracę (status: {status or 'nieznany'}).")
            if health == "unhealthy":
                raise RuntimeError("Nowy kontener zgłosił stan unhealthy.")
            if health == "healthy":
                return
            if not has_healthcheck and time.monotonic() >= deadline - self.wait_seconds + min(5, self.wait_seconds):
                return
            time.sleep(1)
        if last_status == "restarting":
            raise RuntimeError(
                f"Nowy kontener nadal restartuje się po {self.wait_seconds} s (status: restarting)."
            )
        if has_healthcheck:
            raise RuntimeError("Przekroczono czas oczekiwania na stan healthy.")

    @staticmethod
    def _replacement_failure_details(container: Any) -> str:
        """Capture bounded startup diagnostics before rollback removes the replacement."""
        try:
            container.reload()
        except Exception:
            pass
        state = (getattr(container, "attrs", {}).get("State") or {})
        details = []
        status = state.get("Status")
        exit_code = state.get("ExitCode")
        if status:
            details.append(f"stan={status}")
        if exit_code is not None:
            details.append(f"exit_code={exit_code}")
        if state.get("OOMKilled"):
            details.append("OOMKilled=true")
        if state.get("Error"):
            details.append(f"docker_error={_safe_text_excerpt(str(state['Error']), 220)}")
        try:
            raw_logs = container.logs(tail=25)
            if isinstance(raw_logs, bytes):
                raw_logs = raw_logs.decode("utf-8", errors="replace")
            excerpt = _safe_text_excerpt(str(raw_logs or ""), 900)
            if excerpt:
                details.append(f"logi startowe={excerpt}")
        except Exception:
            details.append("logi startowe niedostępne")
        return "; ".join(details)

    @staticmethod
    def _is_docker_not_found(error: Exception) -> bool:
        if type(error).__name__ == "NotFound":
            return True
        status = getattr(error, "status_code", None)
        response = getattr(error, "response", None)
        if status is None and response is not None:
            status = getattr(response, "status_code", None)
        try:
            return int(status) == 404
        except (TypeError, ValueError):
            return False

    def _get_created_container(self, container_id: str) -> Any:
        """Retry Docker Desktop's short create/inspect visibility race."""
        for attempt, delay in enumerate(CREATED_CONTAINER_INSPECT_RETRY_DELAYS):
            try:
                return self.client.containers.get(container_id)
            except Exception as exc:
                if not self._is_docker_not_found(exc):
                    raise
                if attempt + 1 == len(CREATED_CONTAINER_INSPECT_RETRY_DELAYS):
                    raise ContainerVisibilityError(
                        "Docker utworzył kontener aktualizacji, ale nie udostępnił go do odczytu po kilku próbach."
                    ) from exc
                time.sleep(delay)
        raise ContainerVisibilityError("Docker nie udostępnił utworzonego kontenera.")

    @staticmethod
    def _is_docker_port_conflict(error: Exception) -> bool:
        message = str(error).lower()
        return any(marker in message for marker in (
            "port is already allocated",
            "address already in use",
            "port is already in use",
            "bind: cannot assign requested address",
        ))

    def _pull_image_with_retry(self, image: str, *, platform: str | None = None) -> None:
        for attempt in range(len(REGISTRY_RETRY_DELAYS) + 1):
            try:
                auth = self.registry_auth_loader(image) if self.registry_auth_loader else None
                options = {'auth_config':auth} if auth else {}
                if platform:
                    options['platform'] = platform
                self.client.images.pull(image, **options)
                return
            except Exception as exc:
                if attempt < len(REGISTRY_RETRY_DELAYS) and _is_transient_registry_error(exc):
                    time.sleep(REGISTRY_RETRY_DELAYS[attempt])
                    continue
                raise RuntimeError(friendly_registry_error(exc, f"Pobieranie obrazu {image}")) from exc

    @staticmethod
    def _compose_base_args(project: ComposeProject, extra_files: tuple[Path, ...] = ()) -> list[str]:
        args = [
            os.environ.get("DCC_UPDATER_COMPOSE_BIN", "docker-compose"),
            "--project-name", project.project,
            "--project-directory", str(project.working_dir),
        ]
        for path in (*project.config_files, *extra_files):
            args.extend(("--file", str(path)))
        return args

    def _compose_command(
        self,
        project: ComposeProject,
        arguments: list[str],
        timeout: int,
    ) -> tuple[int, str]:
        try:
            completed = subprocess.run(
                self._compose_base_args(project) + arguments,
                cwd=str(project.working_dir),
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("W obrazie updatera brakuje Docker Compose CLI. Zainstaluj nowszy obraz updatera.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Docker Compose przekroczył limit czasu. Pliku Compose ani wolumenów nie usunięto.") from exc
        except OSError as exc:
            raise RuntimeError(f"Nie można uruchomić Docker Compose ({type(exc).__name__}).") from exc
        output = "\n".join(part for part in (completed.stderr, completed.stdout) if part).strip()
        return completed.returncode, output

    def _compose_pull(self, project: ComposeProject) -> None:
        model = (project.config.get('services') or {}).get(project.service) or {}
        image = str(model.get('image') or '')
        if image and self.registry_auth_loader and self.registry_auth_loader(image):
            self._pull_image_with_retry(image, platform=str(model.get('platform') or '') or None)
            return
        for attempt in range(len(REGISTRY_RETRY_DELAYS) + 1):
            try:
                code, output = self._compose_command(project, ["pull", project.service], COMPOSE_PULL_TIMEOUT)
            except Exception as exc:
                output = str(exc)
                if attempt < len(REGISTRY_RETRY_DELAYS) and _is_transient_registry_error(output):
                    time.sleep(REGISTRY_RETRY_DELAYS[attempt])
                    continue
                raise RuntimeError(output) from exc
            if code == 0:
                return
            if attempt < len(REGISTRY_RETRY_DELAYS) and _is_transient_registry_error(output):
                time.sleep(REGISTRY_RETRY_DELAYS[attempt])
                continue
            raise RuntimeError(friendly_registry_error(output or f"kod wyjścia {code}", "Pobieranie obrazu przez Compose"))

    def _update_compose(
        self,
        container: Any,
        target_image: str,
        all_containers: list[Any] | None,
    ) -> str:
        project, blocker = self._compose_update_blocker(container, target_image, all_containers)
        if blocker or project is None:
            raise RuntimeError(blocker or "Nie udało się odczytać projektu Compose.")

        local_image = self._local_image(container)
        if local_image is None:
            raise RuntimeError("Nie znaleziono lokalnego obrazu; nie można przygotować kopii do wycofania zmiany.")
        rollback_suffix = f"{str(container.id)[:12]}-{int(time.time())}"
        rollback_tag = f"dcc-updater-rollback:{rollback_suffix}"
        if not local_image.tag("dcc-updater-rollback", tag=rollback_suffix):
            raise RuntimeError("Nie udało się zachować lokalnego obrazu do bezpiecznego wycofania aktualizacji.")

        try:
            self._compose_pull(project)
        except Exception:
            try:
                self.client.images.remove(rollback_tag)
            except Exception:
                pass
            raise

        arguments = [
            "up", "--detach", "--no-deps", "--no-build", "--pull", "never",
            "--wait", "--wait-timeout", str(self.wait_seconds), project.service,
        ]
        try:
            code, output = self._compose_command(project, arguments, self.wait_seconds + 60)
        except Exception as exc:
            code, output = 1, str(exc)
        if code == 0:
            try:
                self.client.images.remove(rollback_tag)
            except Exception:
                pass
            return (
                f"Zaktualizowano usługę Compose do {target_image}; użyto wyłącznie tej usługi "
                "(--no-deps), zależności i wolumeny projektu pozostawiono bez zmian."
            )

        with tempfile.TemporaryDirectory(prefix="dcc-updater-rollback-") as temp_dir:
            override_path = Path(temp_dir) / "rollback.json"
            override_path.write_text(
                json.dumps({"services": {project.service: {"image": rollback_tag}}}),
                encoding="utf-8",
            )
            rollback_args = self._compose_base_args(project, (override_path,)) + [
                "up", "--detach", "--no-deps", "--no-build", "--pull", "never",
                "--wait", "--wait-timeout", str(self.wait_seconds), project.service,
            ]
            try:
                restored = subprocess.run(
                    rollback_args,
                    cwd=str(project.working_dir),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=self.wait_seconds + 60,
                )
                restored_ok = restored.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                restored_ok = False

        if not restored_ok:
            raise RuntimeError(
                "Nowy kontener Compose nie przeszedł kontroli, a automatyczne przywrócenie nie powiodło się. "
                f"Poprzedni obraz zachowano lokalnie jako {rollback_tag}; sprawdź projekt Compose."
            )
        try:
            self.client.images.remove(rollback_tag)
        except Exception:
            pass
        detail = output.replace("\r", " ").replace("\n", " ")[:220]
        raise RuntimeError(
            "Compose zgłosił problem po podmianie usługi; przywrócono poprzedni obraz. "
            + (f"Szczegóły: {detail}" if detail else "Sprawdź logi usługi.")
        )

    def _inspect_external_updater(
        self,
        container: Any,
        local_image: Any,
        current: str,
        result: dict[str, Any],
        all_containers: list[Any] | None,
        distributions: dict[str, dict] | None,
    ) -> dict[str, Any]:
        """Inspect DCC Container Updater from an external orchestrator (e.g. DCC Web)."""
        result["auto_update_supported"] = False
        if local_image is None:
            result.update(
                supported=False,
                check_error=True,
                message="Nie można odczytać lokalnego obrazu panelu; nie zmieniono działającego kontenera.",
            )
            return result
        if current and normalized_repository(current) != normalized_repository(SELF_IMAGE):
            result.update(
                supported=False,
                check_error=True,
                message="Obraz panelu nie pochodzi z oficjalnego repozytorium DCC Container Updater.",
            )
            return result
        if not current:
            labels = (container.attrs.get("Config") or {}).get("Labels") or {}
            if labels.get(SELF_LABEL) != "true":
                result.update(
                    supported=False,
                    check_error=True,
                    message="Kontener nie zawiera zweryfikowanej etykiety ani nazwy repozytorium DCC Container Updater.",
                )
                return result
            result["current_image"] = SELF_IMAGE
        comparison = self._compare_registry_image(SELF_IMAGE, local_image, container, distributions)
        if comparison.available is True and comparison.reference_digest:
            pinned_target = f"{normalized_repository(SELF_IMAGE)}@{comparison.reference_digest}"
            if self._is_compose(container):
                blocker = "Panel jest zarządzany przez Docker Compose; jego aktualizację należy wykonać przez plik Compose."
            else:
                blocker = self._unsupported_reason(container, all_containers) or self._port_conflict_reason(
                    container,
                    None,
                    all_containers,
                )
            result.update(
                update_available=True,
                target_image=pinned_target,
                source="digest rejestru",
                supported=not bool(blocker),
                message=blocker or "W rejestrze znaleziono zweryfikowany nowszy obraz DCC Container Updater. Dane panelu zostaną zarchiwizowane przed podmianą.",
            )
            return result
        if comparison.available is False:
            result.update(
                update_available=False,
                supported=True,
                source="digest rejestru",
                message="Panel DCC Container Updater jest aktualny.",
            )
            return result
        result.update(
            update_available=False,
            supported=False,
            check_error=True,
            message=comparison.detail or "Nie udało się zweryfikować wersji panelu DCC Container Updater.",
        )
        return result

    @staticmethod
    def _is_sqlite_file(path: Path) -> bool:
        if not path.is_file():
            return False
        try:
            with path.open("rb") as handle:
                header = handle.read(16)
        except OSError:
            return False
        if header == b"SQLite format 3\x00":
            return True
        return path.suffix.lower() in {".db", ".sqlite", ".sqlite3"} and path.stat().st_size > 0

    @staticmethod
    def _verify_sqlite_copy(db_path: Path, verified_dir: Path) -> Path:
        """Verify SQLite integrity (including active WAL replay) on an isolated copy."""
        clean_copy = verified_dir / f"verified-{secrets.token_hex(6)}.sqlite"
        src = None
        dst = None
        check = None
        try:
            src = sqlite3.connect(str(db_path), timeout=5.0)
            dst = sqlite3.connect(str(clean_copy), timeout=5.0)
            src.backup(dst)
            dst.commit()
            dst.close()
            dst = None
            src.close()
            src = None
            check = sqlite3.connect(f"file:{clean_copy}?mode=ro", uri=True, timeout=5.0)
            rows = check.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                summary = "; ".join(str(row[0]) for row in rows[:3])
                raise RuntimeError(f"SQLite integrity_check failed for {db_path.name}: {summary}")
            return clean_copy
        except sqlite3.DatabaseError as exc:
            raise RuntimeError(f"SQLite backup verification failed for {db_path.name}: {exc}") from exc
        finally:
            for conn in (check, dst, src):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    @staticmethod
    def _online_sqlite_snapshot(container: Any, container_path: str, destination: Path, *, user: str | None = None) -> bool:
        """Use Python's SQLite online backup API inside a running container when available."""
        exec_run = getattr(container, "exec_run", None)
        if not callable(exec_run):
            return False
        script = """
import base64
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

source = Path(sys.argv[1]).as_uri() + '?mode=ro'
limit = int(sys.argv[2])
deadline = time.monotonic() + 120

def check_deadline(status, remaining, total):
    if time.monotonic() > deadline:
        raise TimeoutError('SQLite backup took too long')

with tempfile.TemporaryDirectory(prefix='dcc-sqlite-') as directory:
    snapshot = Path(directory) / 'snapshot.sqlite'
    with closing(sqlite3.connect(source, uri=True, timeout=10.0)) as src:
        with closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst, pages=256, progress=check_deadline)
    if snapshot.stat().st_size > limit:
        raise ValueError('SQLite snapshot exceeds the backup limit')
    sys.stdout.buffer.write(base64.b64encode(snapshot.read_bytes()))
"""
        try:
            command = ["python", "-c", script, container_path, str(DCC_WEB_BACKUP_LIMIT)]
            res = exec_run(command, **({"user": user} if user else {}))
        except Exception:
            return False
        exit_code = getattr(res, "exit_code", None)
        output = getattr(res, "output", b"")
        if exit_code != 0 or not output:
            return False
        try:
            raw = base64.b64decode(output, validate=True)
        except Exception:
            return False
        if not raw.startswith(b"SQLite format 3\x00"):
            return False
        destination.write_bytes(raw)
        return True

    def _verify_and_finalize_backup_tar(self, container: Any, tar_path: Path, *, web_snapshot: str | None = None) -> None:
        """Validate tar structure and prove SQLite integrity (including active WAL)."""
        with tempfile.TemporaryDirectory(prefix="dcc-backup-verify-", dir=tar_path.parent if web_snapshot else None) as tmp:
            root = Path(tmp) / "extracted"
            verified_dir = Path(tmp) / "verified"
            root.mkdir()
            verified_dir.mkdir()
            extracted_files: list[tuple[str, Path]] = []
            try:
                with tarfile.open(tar_path, "r:*") as archive:
                    members = archive.getmembers()
                    if not members:
                        raise RuntimeError("Archiwum kopii katalogu /data jest puste.")
                    if web_snapshot:
                        self._validate_web_archive(members, container)
                    for member in members:
                        if not member.isfile():
                            continue
                        rel = PurePosixPath(member.name.lstrip("/"))
                        if not rel.parts or ".." in rel.parts:
                            raise RuntimeError(f"Nieprawidłowa ścieżka w archiwum kopii: {member.name}")
                        dest = root.joinpath(*rel.parts)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        src_stream = archive.extractfile(member)
                        if src_stream is None:
                            continue
                        with src_stream, dest.open("wb") as out:
                            while True:
                                block = src_stream.read(65536)
                                if not block:
                                    break
                                out.write(block)
                        extracted_files.append((rel.as_posix(), dest))
            except tarfile.TarError as exc:
                raise RuntimeError(f"Archiwum kopii /data jest uszkodzone: {exc}") from exc

            if not extracted_files:
                raise RuntimeError("Archiwum kopii katalogu /data nie zawiera żadnych plików.")

            replacements: dict[str, Path] = {}
            drop_members: set[str] = set()
            for rel_name, file_path in extracted_files:
                if file_path.name.endswith(("-wal", "-shm", "-journal")):
                    continue
                if not self._is_sqlite_file(file_path):
                    continue
                if web_snapshot:
                    # For a live Web panel always use the online backup API.
                    # After stopping it, normalize the quiesced DB and its WAL.
                    if web_snapshot == "online":
                        snap_path = verified_dir / f"online-{secrets.token_hex(6)}.sqlite"
                        if not self._online_sqlite_snapshot(container, "/" + rel_name, snap_path, user=self._web_backup_user(container)):
                            raise RuntimeError(DCC_WEB_BACKUP_ERROR)
                        file_path = snap_path
                    replacements[rel_name] = self._verify_sqlite_copy(file_path, verified_dir)
                    drop_members.update(f"{rel_name}{suffix}" for suffix in ("-wal", "-shm", "-journal"))
                    continue
                try:
                    self._verify_sqlite_copy(file_path, verified_dir)
                except RuntimeError:
                    # Live hot-copy may have captured a torn active WAL. Attempt an online
                    # SQLite Backup API snapshot and verify it strictly before accepting.
                    container_db = "/" + rel_name.lstrip("/")
                    snap_path = verified_dir / f"online-{secrets.token_hex(6)}.sqlite"
                    if not self._online_sqlite_snapshot(container, container_db, snap_path):
                        raise
                    self._verify_sqlite_copy(snap_path, verified_dir)
                    replacements[rel_name] = snap_path
                    drop_members.add(f"{rel_name}-wal")
                    drop_members.add(f"{rel_name}-shm")

            if replacements:
                rebuilt = tar_path.with_suffix(".rebuilt.tar")
                try:
                    with tarfile.open(tar_path, "r:*") as old_arc, tarfile.open(rebuilt, "w") as new_arc:
                        for member in old_arc.getmembers():
                            rel_key = PurePosixPath(member.name.lstrip("/")).as_posix()
                            if rel_key in drop_members:
                                continue
                            if rel_key in replacements:
                                snap = replacements[rel_key]
                                info = copy.copy(member)
                                info.size = snap.stat().st_size
                                info.pax_headers = {k: v for k, v in member.pax_headers.items() if k != "size"}
                                with snap.open("rb") as fh:
                                    new_arc.addfile(info, fh)
                            elif member.isfile():
                                src_f = old_arc.extractfile(member)
                                if src_f is not None:
                                    with src_f:
                                        new_arc.addfile(member, src_f)
                            else:
                                new_arc.addfile(member)
                    if web_snapshot:
                        with tarfile.open(rebuilt, "r:") as final:
                            self._validate_web_archive(final.getmembers(), container)
                            for rel_name, snapshot in replacements.items():
                                entry = final.extractfile(rel_name)
                                if entry is None:
                                    raise RuntimeError(DCC_WEB_BACKUP_ERROR)
                                with entry, snapshot.open("rb") as source:
                                    if hashlib.file_digest(entry, "sha256").digest() != hashlib.file_digest(source, "sha256").digest():
                                        raise RuntimeError(DCC_WEB_BACKUP_ERROR)
                    rebuilt.replace(tar_path)
                finally:
                    rebuilt.unlink(missing_ok=True)

    @staticmethod
    def _web_backup_user(container: Any) -> str:
        # Official Web images drop root privileges in their entrypoint.
        configured = str((container.attrs.get("Config") or {}).get("User") or "")
        return configured if configured not in {"", "root", "root:root", "0", "0:0"} else "10001:10001"

    @staticmethod
    def _validate_web_archive(members: list[tarfile.TarInfo], container: Any) -> None:
        seen: dict[str, tarfile.TarInfo] = {}
        for member in members:
            path = PurePosixPath(member.name)
            key = path.as_posix().casefold()
            if (not path.parts or path.parts[0] != "data" or ".." in path.parts
                    or path.is_absolute() or chr(92) in member.name or ":" in member.name
                    or key in seen or not (member.isfile() or member.isdir())
                    or member.issparse() or member.mode & 0o7000 or member.size < 0
                    or any(part.rstrip(" .") != part for part in path.parts)):
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            seen[key] = member
        env = (container.attrs.get("Config") or {}).get("Env") or []
        external_key = any(isinstance(v, str) and v.startswith("DCC_WEB_MASTER_KEY=") and v.partition("=")[2] for v in env)
        if (len(members) > 20000 or sum(m.size for m in members) > DCC_WEB_BACKUP_LIMIT
                or "data" not in seen or not seen["data"].isdir()
                or "data/dcc-web.sqlite3" not in seen or not seen["data/dcc-web.sqlite3"].isfile()
                or seen["data/dcc-web.sqlite3"].size < 100
                or (not external_key and ("data/master-key" not in seen or not seen["data/master-key"].isfile()
                    or seen["data/master-key"].size == 0))):
            raise RuntimeError(DCC_WEB_BACKUP_ERROR)

    def _web_data_volume(self, container: Any, all_containers: list[Any]) -> str:
        """Scope restore to one exclusive, ordinary local Docker volume."""
        mounts = container.attrs.get("Mounts") or []
        data = [m for m in mounts if m.get("Destination") == "/data"]
        env = (container.attrs.get("Config") or {}).get("Env") or []
        cmd = (container.attrs.get("Config") or {}).get("Cmd") or []
        if (len(data) != 1 or data[0].get("Type") != "volume" or not data[0].get("Name")
                or not data[0].get("RW") or any(str(m.get("Destination", "")).startswith("/data/") for m in mounts)
                or any(str(v).startswith("DCC_WEB_DATA=") and v != "DCC_WEB_DATA=/data" for v in env)
                or any(str(v).startswith("--data=") and v != "--data=/data" for v in cmd)
                or ("--data" in cmd and (cmd.index("--data") + 1 >= len(cmd) or cmd[cmd.index("--data") + 1] != "/data"))):
            raise RuntimeError(DCC_WEB_BACKUP_ERROR)
        name = data[0]["Name"]
        volume = self.client.volumes.get(name)
        if volume.attrs.get("Driver") != "local" or volume.attrs.get("Scope") != "local" or volume.attrs.get("Options"):
            raise RuntimeError(DCC_WEB_BACKUP_ERROR)
        source = str(data[0].get("Source") or "").rstrip("/")
        for other in all_containers:
            if other.id == container.id:
                continue
            for mount in other.attrs.get("Mounts") or []:
                peer = str(mount.get("Source") or "").rstrip("/")
                if (mount.get("Type") == "volume" and mount.get("Name") == name
                        or peer and source and (peer == source or peer.startswith(source + "/")
                            or source.startswith(peer + "/")) and mount.get("RW", True)):
                    raise RuntimeError(DCC_WEB_BACKUP_ERROR)
        return name

    def _restore_web_data(self, container: Any, volume_name: str, archive: Path, checksum: str) -> None:
        """Restore only the validated Web data volume while all application writers are stopped."""
        container.reload()
        if (container.attrs.get("State") or {}).get("Status") != "exited":
            raise RuntimeError(DCC_WEB_RESTORE_ERROR)
        peers = self.client.containers.list(all=True, ignore_removed=True)
        if self._web_data_volume(container, peers) != volume_name:
            raise RuntimeError(DCC_WEB_RESTORE_ERROR)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise RuntimeError(DCC_WEB_RESTORE_ERROR)
        old_image_id = str(container.attrs.get("Image") or "")
        if not old_image_id:
            raise RuntimeError(DCC_WEB_RESTORE_ERROR)
        helper = None
        try:
            helper = self.client.containers.create(
                old_image_id, entrypoint=["python"], command=["-c", DCC_WEB_RESTORE_SCRIPT, "/data", "/tmp/dcc-web-backup.tar", checksum],
                user="0:0", network_mode="none", network_disabled=True,
                volumes={volume_name: {"bind": "/data", "mode": "rw"}},
                cap_drop=["ALL"], cap_add=["CHOWN", "DAC_OVERRIDE", "FOWNER"],
                security_opt=["no-new-privileges:true"], healthcheck={"test": ["NONE"]},
                labels={"com.hattimon.dcc-web-data-restore": "1"}, detach=True,
            )
            with tempfile.TemporaryFile(dir=archive.parent) as payload:
                with tarfile.open(fileobj=payload, mode="w") as tar:
                    info = tarfile.TarInfo("dcc-web-backup.tar")
                    info.size = archive.stat().st_size
                    info.mode = 0o600
                    with archive.open("rb") as source:
                        tar.addfile(info, source)
                payload.seek(0)
                if not helper.put_archive("/tmp", payload):
                    raise RuntimeError(DCC_WEB_RESTORE_ERROR)
            helper.start()
            result = helper.wait(timeout=max(120, self.wait_seconds))
            if result.get("StatusCode") != 0:
                raise RuntimeError(DCC_WEB_RESTORE_ERROR)
        finally:
            if helper is not None:
                helper.remove(force=True, v=False)

    def _backup_panel_data(self, container: Any, *, web_snapshot: str | None = None) -> Path | None:
        """Archive /data and verify consistency before replacement."""
        if not self.backup_directory:
            if web_snapshot:
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            return None
        mounts = container.attrs.get("Mounts") or []
        if not any(str(mount.get("Destination") or "") == "/data" for mount in mounts):
            if web_snapshot:
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            return None
        self.backup_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if web_snapshot:
            if self.backup_directory.is_symlink():
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            os.chmod(self.backup_directory, 0o700)
        if web_snapshot and shutil.disk_usage(self.backup_directory).free < 4 * DCC_WEB_BACKUP_LIMIT + 64 * 1024 * 1024:
            raise RuntimeError(DCC_WEB_BACKUP_SPACE)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        short_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(getattr(container, "id", ""))[:12]) or "panel"
        prefix = "dcc-web-data" if web_snapshot else "dcc-updater-data"
        suffix = f"-{web_snapshot}-{secrets.token_hex(4)}" if web_snapshot else ""
        final_path = self.backup_directory / f"{prefix}-{short_id}-{stamp}{suffix}.tar"
        temp_path = self.backup_directory / f".tmp-{short_id}-{stamp}-{secrets.token_hex(4)}.tar"
        max_bytes = 256 * 1024 * 1024
        written = 0
        try:
            stream, _stat = container.get_archive("/data")
            with open(temp_path, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
                for chunk in stream:
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise RuntimeError("Kopia katalogu /data przekracza bezpieczny limit 256 MiB.")
                    handle.write(chunk)
            if written == 0:
                raise RuntimeError("Archiwum kopii katalogu /data jest puste.")
            self._verify_and_finalize_backup_tar(container, temp_path, web_snapshot=web_snapshot)
            if web_snapshot and temp_path.stat().st_size > DCC_WEB_BACKUP_LIMIT:
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            temp_path.replace(final_path)
            return final_path
        except Exception as exc:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if web_snapshot:
                raise RuntimeError(f"{DCC_WEB_BACKUP_ERROR} ({type(exc).__name__})") from exc
            raise RuntimeError(
                f"Nie udało się wykonać automatycznej kopii zapasowej /data przed podmianą panelu ({_safe_exception_summary(exc)})."
            ) from exc

    def update_one(
        self,
        container: Any,
        target_image: str,
        update_instructions: dict[str, Any] | None = None,
        *,
        _allow_self: bool = False,
        _image_already_pulled: bool = False,
        _expected_image_id: str | None = None,
        _start_replacement: bool = False,
    ) -> str:
        is_panel = self._is_self(container)
        external_panel = is_panel and self.external_orchestrator and not _allow_self
        if is_panel and not (_allow_self or external_panel):
            raise RuntimeError("Aktualizacja samego panelu nie jest obsługiwana.")
        if external_panel and normalized_repository(target_image) != normalized_repository(SELF_IMAGE):
            raise RuntimeError("Obraz docelowy nie pochodzi z oficjalnego repozytorium DCC Container Updater.")
        if self._is_compose(container):
            raise RuntimeError("Usługi Compose należy aktualizować przez kontrolowany tryb Compose.")
        image = str(((container.attrs.get("Config") or {}).get("Image")) or "")
        all_containers = None
        attachments, remote = {}, None
        is_web = normalized_repository(image) == normalized_repository(DCC_WEB_IMAGE)
        current_image_id = sha256(container.attrs.get("Image"))
        # Configuration recreation and the SSH-folder helper pin the existing image
        # and already have it locally. Image updates still require the verified backup.
        reconfigure_web = (
            is_web and _image_already_pulled and current_image_id is not None
            and _expected_image_id == current_image_id and target_image in (image, current_image_id)
        )
        protected_web = is_web and not reconfigure_web
        if protected_web:
            if normalized_repository(target_image) != normalized_repository(DCC_WEB_IMAGE):
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            if (update_instructions or {}).get("config") or (update_instructions or {}).get("host_config"):
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
        if is_web:
            all_containers = self.client.containers.list(all=True, ignore_removed=True)
            attachments, remote = self._dcc_web_attachments(container, all_containers)
        web_volume = None
        if protected_web:
            web_volume = self._web_data_volume(container, all_containers)
            if (container.attrs.get("State") or {}).get("Status") != "running":
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
        reason = self._unsupported_reason(container, all_containers)
        pause_tunnel = bool(
            remote and reason in {None, DCC_REMOTE_STOP_REQUIRED}
            and normalized_repository(target_image) == normalized_repository(DCC_WEB_IMAGE)
            and self._remote_update_control(container, "status")
        )
        if reason and not pause_tunnel:
            raise RuntimeError(reason)

        # Validate and build the replacement config while the original is still running.
        raw_config = self._create_config(container, target_image, update_instructions)
        # Pull first: a registry or network failure leaves the running service untouched.
        image_platform = self._container_image_platform(container)
        platform_args = {"platform": "/".join(image_platform[key] for key in ("os", "architecture", "variant") if key in image_platform)} if image_platform else {}
        if not _image_already_pulled:
            self._pull_image_with_retry(target_image, **platform_args)
        try:
            target_image_object = self.client.images.get(target_image)
            target_image_config = self._image_config_for_platform(target_image_object, image_platform)
        except Exception as exc:
            raise RuntimeError(
                "Nie udało się odczytać domyślnych ustawień startowych nowego obrazu; stary kontener działa. "
                f"({_safe_exception_summary(exc)})"
            ) from exc
        if reconfigure_web and target_image_object.id != current_image_id:
            raise RuntimeError("Tag obrazu wskazuje inny obraz niż obraz kontenera. Przerwano zmianę konfiguracji.")
        raw_config = self._create_config(
            container,
            target_image,
            update_instructions,
            target_image_config=target_image_config,
        )
        if external_panel:
            _expected_image_id = _expected_image_id or str(getattr(target_image_object, "id", "") or "") or None
        backup_archive = self._backup_panel_data(container) if external_panel else None
        web_checksum = None
        if protected_web:
            target_id = str(getattr(target_image_object, "id", "") or "")
            health = target_image_config.get("Healthcheck") or {}
            if not target_id or (_expected_image_id and _expected_image_id != target_id) or not health.get("Test") or health["Test"] == ["NONE"]:
                raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            _expected_image_id = target_id
            self.client.images.get(container.attrs["Image"])
            # Preflight a live, online SQLite backup before stopping anything.
            backup_archive = self._backup_panel_data(container, web_snapshot="online")
            try:
                disk = container.exec_run(["python", "-c", "import shutil; print(shutil.disk_usage('/data').free)"], user=self._web_backup_user(container))
                sufficient = disk.exit_code == 0 and int(disk.output.strip()) >= 4 * backup_archive.stat().st_size + 64 * 1024 * 1024
            except Exception:
                sufficient = False
            if not sufficient:
                raise RuntimeError(DCC_WEB_BACKUP_SPACE)
        nonce = None
        if pause_tunnel:
            labels = target_image_config.get("Labels") or {}
            if labels.get(DCC_REMOTE_UPDATE_LABEL) != "1" or target_image_object.id == container.attrs.get("Image"):
                raise RuntimeError(DCC_REMOTE_STOP_REQUIRED)
            _expected_image_id = target_image_object.id
            nonce = secrets.token_hex(32)
        managed_networks = {
            name: (self.client.networks.get(name), list(aliases)) for name, aliases in attachments.items()
        }
        if remote:
            ingress, sidecar, _aliases = remote
            self._verify_remote_networks(container, sidecar, managed_networks[ingress][0], require_stopped=not nonce)
        original_name = str(getattr(container, "name", "")).lstrip("/")
        old_state = (container.attrs.get("State") or {}).get("Status")
        was_running = old_state == "running" or (_allow_self and old_state == "restarting")
        if all_containers is None:
            all_containers = self.client.containers.list(all=True, ignore_removed=True)
        existing_names = {str(getattr(item, "name", "")).lstrip("/") for item in all_containers}
        base_backup_name = f"dcc-backup-{str(container.id)[:10]}"
        backup_name = base_backup_name
        suffix = 1
        while backup_name in existing_names:
            suffix += 1
            backup_name = f"{base_backup_name}-{suffix}"
        disconnected = []
        replacement = None
        created_id = None
        stopped = renamed = replacement_start_attempted = data_restored = False
        try:
            if nonce:
                if not self._remote_update_control(container, "pause", nonce, _expected_image_id):
                    raise RuntimeError(DCC_REMOTE_STOP_REQUIRED)
                self._verify_remote_networks(container, sidecar, managed_networks[ingress][0])
            if was_running:
                try:
                    container.stop(timeout=15)
                except Exception:
                    if protected_web:
                        # The engine may have completed the stop before losing its reply.
                        try:
                            container.reload()
                        except Exception as inspect_exc:
                            raise RuntimeError(DCC_WEB_STOP_UNVERIFIED) from inspect_exc
                        stopped = (container.attrs.get("State") or {}).get("Status") == "exited"
                    raise
                stopped = True
            if protected_web:
                container.reload()
                if (container.attrs.get("State") or {}).get("Status") != "exited":
                    raise RuntimeError(DCC_WEB_BACKUP_ERROR)
                if self._web_data_volume(container, self.client.containers.list(all=True, ignore_removed=True)) != web_volume:
                    raise RuntimeError(DCC_WEB_BACKUP_ERROR)
                backup_archive = self._backup_panel_data(container, web_snapshot="offline")
                with backup_archive.open("rb") as stream:
                    web_checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            container.rename(backup_name)
            renamed = True
            for network, aliases in managed_networks.values():
                network.disconnect(container)
                disconnected.append((network, aliases))

            created = self.client.api.create_container_from_config(raw_config, name=original_name, **platform_args)
            created_id = str(created.get("Id") or "")
            if not created_id or len(created_id) > 128:
                raise RuntimeError("Docker nie zwrócił prawidłowego identyfikatora nowego kontenera.")
            replacement = self._get_created_container(created_id)
            for network, aliases in disconnected:
                network.connect(replacement, aliases=aliases)
            if _expected_image_id and str(replacement.attrs.get("Image") or "") != _expected_image_id:
                raise RuntimeError("Nowy kontener nie używa przypiętego obrazu aktualizacji; wycofano podmianę.")
            if protected_web:
                actual = [m for m in replacement.attrs.get("Mounts") or [] if m.get("Destination") == "/data"]
                check = (replacement.attrs.get("Config") or {}).get("Healthcheck") or {}
                if (len(actual) != 1 or actual[0].get("Type") != "volume" or actual[0].get("Name") != web_volume
                        or not actual[0].get("RW") or not check.get("Test") or check["Test"] == ["NONE"]):
                    raise RuntimeError(DCC_WEB_BACKUP_ERROR)
            if was_running or (_allow_self and _start_replacement):
                replacement_start_attempted = True
                replacement.start()
                self._wait_until_healthy(replacement)
            tunnel_result = ""
            if nonce:
                tunnel_result = (DCC_REMOTE_RESUMING if self._remote_update_control(replacement, "resume", nonce)
                                 else DCC_REMOTE_RESUME_FAILED)
            elif remote and was_running and self._remote_update_control(replacement, "adopt-recovery", container.id):
                tunnel_result = DCC_REMOTE_RESUMING
            backup_note = f" Kopia danych: {backup_archive.name}." if backup_archive else ""
            if web_checksum:
                backup_note += f" SHA-256: {web_checksum}."
            try:
                container.remove(v=False)
                return f"Zaktualizowano do {target_image}; wolumeny i konfiguracja zostały zachowane.{backup_note}{tunnel_result}"
            except Exception as exc:
                return f"Zaktualizowano do {target_image}; stary kontener pozostał jako kopia {backup_name} ({type(exc).__name__}).{backup_note}{tunnel_result}"
        except Exception as exc:
            if not stopped and not renamed:
                if nonce:
                    self._remote_update_control(container, "resume", nonce)
                raise
            port_conflict = self._is_docker_port_conflict(exc)
            rollback_errors = []
            replacement_failure_details = ""
            if replacement is not None:
                replacement_failure_details = self._replacement_failure_details(replacement)
                try:
                    replacement.stop(timeout=5)
                except Exception:
                    pass
                try:
                    replacement.remove(v=False, force=True)
                except Exception as cleanup_exc:
                    if not self._is_docker_not_found(cleanup_exc):
                        rollback_errors.append(cleanup_exc)
            elif created_id:
                # `create_container` may have succeeded even when the following
                # inspect briefly returns 404. Remove only the ID returned by
                # this operation before restoring the old container name.
                try:
                    self.client.api.remove_container(created_id, v=False, force=True)
                except Exception as cleanup_exc:
                    if not self._is_docker_not_found(cleanup_exc):
                        rollback_errors.append(cleanup_exc)
            if protected_web and replacement_start_attempted and not rollback_errors:
                try:
                    if not backup_archive or not web_checksum or not web_volume:
                        raise RuntimeError(DCC_WEB_RESTORE_ERROR)
                    self._restore_web_data(container, web_volume, backup_archive, web_checksum)
                    data_restored = True
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            for network, aliases in disconnected:
                try:
                    network.connect(container, aliases=aliases)
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            if renamed:
                try:
                    container.rename(original_name)
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            if stopped and (not protected_web or not rollback_errors):
                try:
                    container.start()
                    if nonce or protected_web:
                        self._wait_until_healthy(container)
                except Exception as rollback_exc:
                    rollback_errors.append(rollback_exc)
            if rollback_errors:
                rollback_exc = rollback_errors[0]
                reason = "Docker wykrył konflikt portu" if port_conflict else "Aktualizacja nie powiodła się"
                diagnostics = (
                    f"; diagnostyka nowego kontenera: {replacement_failure_details}"
                    if replacement_failure_details else ""
                )
                recovery = f" Kopia danych: {backup_archive.name}." if protected_web and backup_archive else ""
                raise RuntimeError(
                    f"{reason} ({_safe_exception_summary(exc)}); przywrócenie starego kontenera wymaga interwencji "
                    f"({_safe_exception_summary(rollback_exc)}){diagnostics}.{recovery}"
                ) from exc
            tunnel_result = ""
            if nonce:
                tunnel_result = (DCC_REMOTE_RESUMING if self._remote_update_control(container, "resume", nonce)
                                 else DCC_REMOTE_RESUME_FAILED)
            if port_conflict:
                raise RuntimeError(
                    "Docker wykrył zajęty port podczas uruchamiania nowego kontenera; przywrócono poprzedni kontener."
                    + tunnel_result
                ) from exc
            failure = _safe_exception_summary(exc)
            if data_restored and backup_archive:
                failure += f"; przywrócono kopię danych {backup_archive.name}"
            if replacement_failure_details:
                failure += f"; diagnostyka nowego kontenera: {replacement_failure_details}"
            raise RuntimeError(f"Aktualizacja nie powiodła się; przywrócono poprzedni kontener ({failure}).{tunnel_result}") from exc

    def update_selected(
        self,
        container_ids: list[str],
        progress: Callable[[str], None] | None = None,
        *, automatic: bool = False,
    ) -> list[dict[str, Any]]:
        self._compose_cache.clear()
        apps, catalog_error = self._catalog()
        output = []
        for index, container_id in enumerate(container_ids, start=1):
            display_name = str(container_id)[:12]
            try:
                container = self.client.containers.get(container_id)
                display_name = str(getattr(container, "name", display_name)).lstrip("/")
                all_containers = self.client.containers.list(all=True, ignore_removed=True)
                current = self.inspect_container(container, apps, catalog_error, all_containers)
                display_name = current["name"]
                if automatic:
                    blocker = ("Automatyczna aktualizacja Compose jest wyłączona. Usługi Compose aktualizuj ręcznie po sprawdzeniu zależności i konfiguracji."
                               if self._is_compose(container) else self.automatic_dependency_blocker(container, all_containers))
                    if blocker:
                        output.append({"name": display_name, "ok": False, "result": blocker})
                        continue
                if not current["supported"] or not current["update_available"]:
                    output.append({
                        "name": current["name"],
                        "result": current["message"] or "Brak dostępnej aktualizacji.",
                        "ok": False,
                    })
                    continue
                if progress:
                    progress(f"Aktualizowanie {index}/{len(container_ids)}: {current['name']}")
                if self._is_compose(container):
                    message = self._update_compose(container, current["target_image"], all_containers)
                else:
                    instructions = self._keep_repaired_ports(container, self._catalog_update_instructions(current["current_image"], apps))
                    message = self.update_one(container, current["target_image"], instructions)
                output.append({"name": current["name"], "result": message, "ok": True})
            except Exception as exc:
                output.append({"name": display_name, "result": str(exc), "ok": False})
        return output
