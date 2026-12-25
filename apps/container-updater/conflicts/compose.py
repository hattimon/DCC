"""Compose CLI access and the DCC-managed override file.

Project files are never edited. Repairs live in a separate override that Compose
merges on top, so pulling a new version of a project cannot discard them and
removing one file undoes them. Compose itself resolves every model; this module
never parses YAML. The override it writes is generated from a small structured
state that is embedded in the file, which also reveals manual edits.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from compose_config import ComposeBlocked, safe_path

from .store import ConflictError, digest

STANDARD = "compose.override.yaml"
EXTRA = "compose.dcc-conflicts.yaml"
DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
DEFAULT_OVERRIDES = ("compose.override.yml", STANDARD, "docker-compose.override.yml", "docker-compose.override.yaml")
MARK = "# dcc-conflict-repair: "
HEADER = """# Managed by DCC Container Updater (Docker Health > Conflicts).
# Plik zarzadzany przez DCC Container Updater (Stan Dockera > Konflikty).
# Requires Docker Compose 2.24.4 or newer (!override). Do not edit by hand;
# use the panel to change or roll back these values.
"""
ENV_KEYS = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "DOCKER_HOST", "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
MAX_FILE = 4 * 1024 * 1024
SECRET = re.compile(r"(?i)pass|token|secret|credential|api_?key|private|auth|salt|cookie|dsn|_url$|_uri$")


def mask(key: str, value: Any) -> str:
    text = str(value)
    return "••••••" if SECRET.search(key) or re.search(r"://[^/@\s]+:[^/@\s]+@", text) else text


class ComposeProject:
    def __init__(self, name: str, directory: Path, files: list[Path], binary: list[str], runner: Callable = subprocess.run) -> None:
        self.name, self.directory, self.files = name, directory, files
        self.binary, self.runner = binary, runner

    def run(self, arguments: list[str], *, files: list[Path] | None = None, profiles: bool = False, timeout: int = 60) -> tuple[str, str]:
        command = [*self.binary, "--project-name", self.name, "--project-directory", str(self.directory)]
        if profiles:
            command += ["--profile", "*"]
        for path in self.files if files is None else files:
            command += ["--file", str(path)]
        env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
        env.update(COMPOSE_MENU="0", COMPOSE_ANSI="never")
        try:
            result = self.runner(command + arguments, cwd=str(self.directory), env=env, check=False, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ConflictError("compose_timeout", name=self.name) from None
        except OSError:
            raise ConflictError("compose_missing", name=self.name) from None
        if result.returncode:
            raise ConflictError("compose_failed", name=self.name, detail=excerpt(result.stderr))
        return result.stdout, result.stderr or ""

    def model(self, files: list[Path] | None = None) -> dict[str, Any]:
        """Resolve every service, including inactive profiles, exactly as Compose sees it."""
        try:
            output, warnings = self.run(["config", "--format", "json"], files=files, profiles=True)
        except ConflictError as exc:
            if exc.code == "compose_failed":
                variables = missing_variables(exc.params.get("detail", ""))
                raise ConflictError("missing_env" if variables else "compose_invalid", name=self.name,
                                    detail=", ".join(variables) or exc.params.get("detail", "")) from None
            raise
        variables = missing_variables(warnings)
        if variables:
            raise ConflictError("missing_env", name=self.name, detail=", ".join(variables))
        try:
            model = json.loads(output)
            if not isinstance(model["services"], dict):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ConflictError("compose_invalid", name=self.name, detail="") from None
        return model


def excerpt(text: str) -> str:
    text = re.sub(r"(?i)((?:password|token|secret|api[_-]?key)\S*\s*[=:]\s*)\S+", r"\1[redacted]", " ".join((text or "").split()))
    return re.sub(r"(://)[^/@\s]+:[^/@\s]+@", r"\1[redacted]@", text)[:260]


def missing_variables(text: str) -> list[str]:
    names = re.findall(r"[\"\\]*([A-Za-z_][A-Za-z0-9_]*)[\"\\]* variable is not set", text)
    names += re.findall(r"required variable ([A-Za-z_][A-Za-z0-9_]*) is missing", text)
    return list(dict.fromkeys(names))[:20]


def locate_override(directory: Path, files: list[Path]) -> tuple[Path, list[Path], bool]:
    """Return the managed file, the complete file list and whether plain
    ``docker compose up`` in the project directory also applies the repair."""
    for path in (*files, directory / STANDARD, directory / EXTRA):
        if path.name in (STANDARD, EXTRA) and path.is_file() and read_managed_text(path) is not None:
            return path, files if path in files else [*files, path], path.name == STANDARD
    env = directory / ".env"
    explicit = False
    if env.is_file():
        explicit = bool(re.search(r"(?m)^\s*(?:export\s+)?COMPOSE_FILE\s*=", env.read_text(encoding="utf-8", errors="replace")[:MAX_FILE]))
    plain = (len(files) == 1 and files[0].parent == directory and files[0].name in DEFAULT_FILES and not explicit
             and not any((directory / name).exists() for name in DEFAULT_OVERRIDES))
    path = directory / (STANDARD if plain else EXTRA)
    return path, [*files, path], plain


def read_managed_text(path: Path) -> str | None:
    if path.stat().st_size > MAX_FILE:
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if any(line.startswith(MARK) for line in text.splitlines()) else None


def parse_override(path: Path) -> dict[str, Any]:
    """Read back our own state; refuse a file that was edited outside DCC."""
    if not path.exists():
        return {"networks": {}, "services": {}, "volumes": []}
    text = read_managed_text(path)
    if text is None:
        raise ConflictError("override_foreign", name=path.name)
    try:
        state = json.loads(next(line for line in text.splitlines() if line.startswith(MARK))[len(MARK):])
        if render_override(state) != text:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ConflictError("override_edited", name=path.name) from None
    return state


def _escape(value: Any) -> Any:
    # Resolved values must not be interpolated a second time.
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [_escape(item) for item in value]
    if isinstance(value, dict):
        return {key: _escape(item) for key, item in value.items()}
    return value


def render_override(state: dict[str, Any]) -> str:
    """Emit deterministic YAML. JSON scalars and flow maps are valid YAML."""
    flow = lambda value: json.dumps(_escape(value), ensure_ascii=False, sort_keys=True)
    key = lambda value: json.dumps(value, ensure_ascii=False)
    lines: list[str] = []

    def replace_list(indent: str, name: str, items: list[Any]) -> None:
        # Compose appends lists by default; !override replaces them.
        lines.append(f"{indent}{name}: !override" + ("" if items else " []"))
        lines.extend(f"{indent}  - {flow(item)}" for item in items)

    services = {name: item for name, item in sorted(state["services"].items()) if item}
    if services:
        lines.append("services:")
    for name, item in services.items():
        lines.append(f"  {key(name)}:")
        if "ports" in item:
            replace_list("    ", "ports", item["ports"])
        if "volumes" in item:
            replace_list("    ", "volumes", item["volumes"])
        if item.get("environment"):
            lines.append("    environment:")
            lines.extend(f"      {key(k)}: {flow(v)}" for k, v in sorted(item["environment"].items()))
        if item.get("addresses"):
            lines.append("    networks:")
            for network, addresses in sorted(item["addresses"].items()):
                lines.append(f"      {key(network)}: {flow(addresses)}")
    networks = {name: item for name, item in sorted(state["networks"].items()) if item}
    if networks:
        lines.append("networks:")
    for name, config in networks.items():
        lines += [f"  {key(name)}:", "    ipam:"]
        replace_list("      ", "config", config)
    if state["volumes"]:
        lines.append("volumes:")
        lines.extend(f"  {key(name)}: {{}}" for name in sorted(state["volumes"]))
    embedded = json.dumps(state, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return HEADER + MARK + embedded + "\n" + ("\n".join(lines) + "\n" if lines else "services: {}\n")


def file_hash(path: Path) -> str | None:
    return digest(path.read_bytes()) if path.exists() else None


def write_file(directory: Path, path: Path, content: bytes | None, expected: str | None, reference: Path) -> None:
    """Atomic compare-and-swap in the project directory; ``None`` removes the file.

    New files take owner and mode from the project's main Compose file.
    """
    try:
        safe_path(directory, directory, directory=True)
        if path.parent != directory or path.name not in (STANDARD, EXTRA):
            raise ConflictError("path_unsafe", name=path.name)
        if path.exists() or path.is_symlink():
            safe_path(directory, path)
    except ComposeBlocked:
        raise ConflictError("path_unsafe", name=path.name) from None
    if file_hash(path) != expected:
        raise ConflictError("files_changed", name=path.name)
    try:
        if content is None:
            path.unlink(missing_ok=True)
            _sync(directory)
            return
        source = (path if path.exists() else reference).stat()
        handle, temporary = tempfile.mkstemp(prefix=".dcc-", dir=directory)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(content)
                if hasattr(os, "fchown"):
                    try:
                        os.fchown(stream.fileno(), source.st_uid, source.st_gid)
                    except PermissionError:
                        pass  # Not root: the project user already owns new files.
                    os.fchmod(stream.fileno(), stat.S_IMODE(source.st_mode) & 0o666)
                stream.flush()
                os.fsync(stream.fileno())
            if file_hash(path) != expected:
                raise ConflictError("files_changed", name=path.name)
            os.replace(temporary, path)
            _sync(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError:
        raise ConflictError("write_denied", name=str(directory)) from None


def _sync(directory: Path) -> None:
    if os.name != "posix":
        return
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def model_changes(before: Any, after: Any, path: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """List every resolved difference with secret values masked."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        return [change for key in sorted(set(before) | set(after))
                for change in model_changes(before.get(key), after.get(key), (*path, str(key)))]
    key = path[-1] if path else ""
    show = lambda value: "" if value is None else mask(key, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True))
    return [{"path": ".".join(path), "before": show(before), "after": show(after)}]
