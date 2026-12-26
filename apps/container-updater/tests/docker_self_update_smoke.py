"""Native Docker tests against a private, loopback-only registry in a dedicated engine."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path

import docker
import requests


PANEL = "dcc-container-updater"
HELPER = "dcc-updater-self-update-helper"
LABEL = "com.hattimon.dcc-updater-self-update-helper"
REPOSITORY = "hattimon/dcc-container-updater"
IMAGE = "ghcr.io/" + REPOSITORY
FIXTURE = "hattimon/dcc-identity-fixture"
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFESTS = ", ".join((
    INDEX, "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
ADDRESS = "http://127.0.0.1:8788"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
OPTIONS = {"timeout": 12}
TARGET_VERSION = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()


def eventually(read, description, timeout=100):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if value := read():
                return value
        except (requests.RequestException, docker.errors.NotFound):
            pass
        time.sleep(0.7)
    raise AssertionError(f"Timed out: {description}")


def registry(repository, tag, method=requests.get, **kwargs):
    response = method(f"https://127.0.0.1/v2/{repository}/manifests/{tag}", **OPTIONS, **kwargs)
    response.raise_for_status()
    return response


def descriptor(repository, tag, arch):
    response = registry(repository, tag, headers={"Accept": MANIFESTS})
    manifest = response.json()
    if "manifests" in manifest:
        return next(entry for entry in manifest["manifests"] if entry.get("platform", {}).get("architecture") == arch)
    return {
        "mediaType": response.headers["Content-Type"],
        "digest": "sha256:" + hashlib.sha256(response.content).hexdigest(),
        "size": len(response.content), "platform": {"os": "linux", "architecture": arch},
    }


def retag(repository, ref, contents, revision):
    registry(repository, ref, method=requests.put, headers={"Content-Type": INDEX},
             json={"schemaVersion": 2, "mediaType": INDEX, "manifests": [contents],
                   "annotations": {"org.opencontainers.image.revision": revision}})


def remove_container(client, name):
    try:
        container = client.containers.get(name)
    except docker.errors.NotFound:
        return
    container.remove(force=True, v=False)


def start_panel(client, reference, data, *, readonly_opt, expect_broken=False):
    mounts = {
        "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
        data: {"bind": "/data", "mode": "rw"},
        "/qa/host-root": {"bind": "/root", "mode": "ro"},
        "/qa": {"bind": "/qa", "mode": "ro"},
    }
    if readonly_opt:
        mounts["/qa/host-opt"] = {"bind": "/opt", "mode": "ro"}
    panel = client.containers.create(
        reference, name=PANEL, network_mode="host", volumes=mounts,
        extra_hosts={"ghcr.io": "127.0.0.1"}, labels={"com.hattimon.dcc-updater": "true"},
        environment={"REQUESTS_CA_BUNDLE": "/qa/tls.crt", "DCC_UPDATER_AUTO_UPDATE_ON_START": "0",
                     "DCC_UPDATER_SELF_UPDATE_ON_START": "0"},
    )
    try:
        panel.start()
    except docker.errors.APIError:
        if expect_broken:
            return panel
        raise
    assert not expect_broken, "The original 1.1.10 unexpectedly started with /opt masked"
    healthy_panel(client)
    return panel


def healthy_panel(client, replaced=None):
    def ready():
        container = client.containers.get(PANEL)
        if container.id == replaced:
            return None
        if container.attrs["State"].get("Health", {}).get("Status") != "healthy":
            return None
        response = requests.get(f"{ADDRESS}/health", **OPTIONS)
        return container if response.ok else None

    return eventually(ready, "healthy panel")


def csrf(session, path="/"):
    response = session.get(ADDRESS + path, **OPTIONS)
    response.raise_for_status()
    match = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    assert match, "Missing CSRF token"
    return match[1]


def api(session, path, payload=None):
    if payload is None:
        response = session.get(ADDRESS + path, **OPTIONS)
    else:
        response = session.post(ADDRESS + path, json=payload, headers={"X-CSRF-Token": csrf(session)}, **OPTIONS)
    response.raise_for_status()
    return response.json()


def job(session, path, payload=None, *, expect_restart=False):
    queued = api(session, path, payload or {})

    def done():
        response = session.get(f"{ADDRESS}/api/job?id={queued['id']}", **OPTIONS)
        if response.status_code == 404 and expect_restart:
            state = api(session, "/api/job")
            if state["instance"] != queued["instance"]:
                return {"started": True}
        response.raise_for_status()
        state = response.json()
        assert state["status"] != "error", state["progress"]
        return state["results"] if state["status"] == "done" else None

    return eventually(done, path, timeout=125)


def expect_version(container, version):
    result = container.exec_run(["cat", "/app/VERSION"])
    assert result.exit_code == 0 and result.output.decode().strip() == version, "Incorrect panel version"


def sign_in(session):
    session.cookies.clear()
    response = session.post(f"{ADDRESS}/login", data={"password": session.panel_password,
                                                     "csrf_token": csrf(session, "/login")}, **OPTIONS)
    response.raise_for_status()
    assert session.get(f"{ADDRESS}/api/preferences", **OPTIONS).ok, "Existing panel password was rejected"


def seed(panel):
    match = re.search(rb"DCC_UPDATER_INITIAL_CREDENTIALS username=admin password=([A-Za-z0-9_-]+)", panel.logs())
    assert match, "Missing initial credentials for test-only volume"
    session = requests.Session()
    session.panel_password = match[1].decode()
    sign_in(session)
    api(session, "/api/preferences", {"theme": "blue", "sounds_enabled": False})
    api(session, "/api/schedule", {"enabled": False, "panel_first": True, "time": "03:17", "timezone": "Europe/Warsaw"})
    api(session, "/api/notifications", {"enabled": False, "scan_errors": True, "language": "pl"})
    api(session, "/api/scan-settings", {"auto_scan_on_refresh": True})
    marker = panel.exec_run(["/bin/sh", "-ec", "printf 'retained' > /data/qa-marker"])
    assert marker.exit_code == 0
    return session


def assert_preserved(panel, session, data):
    expect_version(panel, TARGET_VERSION)
    sign_in(session)
    assert api(session, "/api/preferences")["theme"] == "blue"
    schedule = api(session, "/api/schedule")["config"]
    assert schedule["time"] == "03:17" and schedule["panel_first"] and schedule["timezone"] == "Europe/Warsaw"
    notification = api(session, "/api/notifications")
    assert notification["scan_errors"] and notification["language"] == "pl"
    assert panel.exec_run(["cat", "/data/qa-marker"]).output == b"retained"
    mounts = {mount["Destination"]: mount for mount in panel.attrs["Mounts"]}
    assert mounts["/data"]["Name"] == data and mounts["/data"]["RW"]
    assert not mounts["/opt"]["RW"]


def manual_update(client, panel, pinned):
    image = client.images.get(pinned)
    assert DIGEST.fullmatch(image.id)
    helper = client.containers.run(
        pinned, ["python", "/app/self_update.py", panel.id, image.id, pinned, "--start-stopped"],
        name=HELPER, detach=True, network_mode="none", labels={LABEL: "true"},
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}},
        cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
    )
    status = helper.wait(timeout=150)["StatusCode"]
    assert status == 0, helper.logs(tail=12).decode(errors="replace")
    return healthy_panel(client, panel.id)


def check_registry_with_only_daemon_ca(panel, container):
    check = """import json, sys, docker, requests
from updater import UpdateService
try:
    requests.get("https://ghcr.io/v2/", timeout=5).raise_for_status()
except requests.exceptions.SSLError:
    pass
else:
    raise AssertionError("The panel trusts the test CA independently of Docker")
client = docker.from_env(timeout=180)
service = UpdateService(client, catalog_loader=lambda: [])
print(json.dumps(service.inspect_container(client.containers.get(sys.argv[1]), [])))"""
    result = panel.exec_run(["python", "-c", check, container.id], environment={"REQUESTS_CA_BUNDLE": ""})
    assert result.exit_code == 0, result.output.decode(errors="replace")
    return json.loads(result.output)


def offered_update_digest(session, manifest, manifest_store):
    reference_digest = manifest["digest"]
    expected = reference_digest
    if not manifest_store:
        response = registry(REPOSITORY, reference_digest, headers={"Accept": manifest["mediaType"]})
        assert "sha256:" + hashlib.sha256(response.content).hexdigest() == reference_digest
        expected = response.json()["config"]["digest"]
        assert DIGEST.fullmatch(expected)

    offered = job(session, "/api/self-update/check")
    assert offered["checked"] and offered["update_available"] and offered["supported"], offered
    assert offered["target_reference_digest"] == reference_digest, offered
    assert offered["target_digest"] == expected, offered
    return expected


def expect_current(session):
    for _ in range(3):
        result = job(session, "/api/self-update/check")
        assert result["checked"] and not result["update_available"], result


def update_from_web(client, target, suffix):
    """Use the authenticated DCC Web 0.3.9 job against the isolated Docker engine."""
    retag(REPOSITORY, "latest", target, "external-web-update")
    client.images.get(IMAGE + ":1.1.12").tag(IMAGE, "latest")
    data = f"dcc-qa-external-{suffix}"
    panel = start_panel(client, IMAGE + ":latest", data, readonly_opt=True)
    expect_version(panel, "1.1.12")
    origin = "http://127.0.0.1:8789"
    web = client.containers.run(
        "ghcr.io/hattimon/dcc-web:0.3.9", name=f"dcc-qa-external-web-{suffix}",
        detach=True, network_mode="host", extra_hosts={"ghcr.io": "127.0.0.1"},
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
                 "/qa": {"bind": "/qa", "mode": "ro"}},
        environment={"REQUESTS_CA_BUNDLE": "/qa/tls.crt"},
    )
    try:
        version = eventually(lambda: requests.get(origin + "/api/health", **OPTIONS).json(), "DCC Web API")
        assert version["version"] == "0.3.9", version
        credentials = re.search(rb"DCC_WEB_INITIAL_CREDENTIALS username=(\S+) password=(\S+)", web.logs())
        assert credentials, "Missing credentials for isolated Web fixture"
        with seed(panel) as updater_session, requests.Session() as session:
            login = session.get(origin + "/login", **OPTIONS)
            csrf_value = re.search(r'name="csrf" value="([^"]+)"', login.text)
            assert csrf_value, "Missing DCC Web login CSRF token"
            home = session.post(origin + "/login", data={"username": credentials[1].decode(),
                                "password": credentials[2].decode(), "csrf": csrf_value[1]}, **OPTIONS)
            csrf_value = re.search(r'name="csrf-token" content="([^"]+)"', home.text)
            assert csrf_value, "DCC Web fixture login failed"
            headers = {"X-CSRF-Token": csrf_value[1]}

            def post(path, payload):
                response = session.post(origin + path, json=payload, headers=headers, **OPTIONS)
                response.raise_for_status()
                return response.json()

            def run_job(action):
                token = post("/api/confirmations", {"action": "update." + action,
                             "target": panel.id, "profile": profile})["confirmation"]
                queued = post(f"/api/updates/{panel.id}/{action}", {"profile": profile, "confirmation": token})

                def completed():
                    response = session.get(origin + "/api/jobs/" + queued["id"], **OPTIONS)
                    response.raise_for_status()
                    state = response.json()
                    assert state["status"] != "error", state.get("error")
                    return state if state["status"] == "success" else None

                return eventually(completed, "DCC Web update." + action, timeout=160)["result"]

            profile = post("/api/profiles", {"name": "Isolated Updater", "kind": "local",
                           "permissions": ["read", "update"]})["id"]
            assert run_job("check")[0]["update_available"]
            run_job("apply")
            replacement = healthy_panel(client, panel.id)
            assert_preserved(replacement, updater_session, data)
            expect_current(updater_session)
    finally:
        remove_container(client, web.name)
    print("PASS authenticated DCC Web 0.3.9 -> Updater with retained settings", flush=True)


def main():
    assert Path("/qa/isolated-engine").is_file(), "Run only in the dedicated test engine"
    client = docker.from_env(timeout=180)
    mapping = {"aarch64": "arm64", "x86_64": "amd64"}
    info = client.info()
    manifest_store = dict(info.get("DriverStatus") or []).get("driver-type") == "io.containerd.snapshotter.v1"
    arch = mapping.get(info["Architecture"], info["Architecture"])
    print(f"Native {arch}, Docker {info['ServerVersion']}, storage {info['Driver']}", flush=True)

    suffix = uuid.uuid4().hex[:8]
    good = descriptor(REPOSITORY, "good", arch)
    broken = descriptor(REPOSITORY, "broken", arch)
    good_ref = f"{IMAGE}@{good['digest']}"
    retag(REPOSITORY, "latest", good, "in-panel-upgrade")
    client.images.pull(good_ref)

    for source_version in ("1.1.9", "1.1.11", "1.1.12", "1.2.0"):
        data = f"dcc-qa-{source_version.replace('.', '')}-{suffix}"
        first = start_panel(client, f"{IMAGE}:{source_version}", data, readonly_opt=True)
        expect_version(first, source_version)
        with seed(first) as session:
            assert job(session, "/api/self-update/check")["update_available"]
            assert job(session, "/api/self-update", expect_restart=True)["started"]
            replacement = healthy_panel(client, first.id)
            assert_preserved(replacement, session, data)
            eventually(lambda: client.containers.get(HELPER).attrs["State"]["Status"] == "exited", "update helper exit")
            expect_current(session)
        print(f"PASS {source_version} -> {TARGET_VERSION} in-panel with /opt:ro and persisted settings", flush=True)
        remove_container(client, HELPER)
        remove_container(client, PANEL)

    data = f"dcc-qa-110-{suffix}"
    first = start_panel(client, IMAGE + ":1.1.10", data, readonly_opt=False)
    expect_version(first, "1.1.10")
    with seed(first) as session:
        remove_container(client, PANEL)
        first = start_panel(client, IMAGE + ":1.1.10", data, readonly_opt=True, expect_broken=True)
        replacement = manual_update(client, first, good_ref)
        assert_preserved(replacement, session, data)
        expect_current(session)
    print(f"PASS 1.1.10 -> {TARGET_VERSION} recovery with /opt:ro and persisted settings", flush=True)
    remove_container(client, HELPER)
    remove_container(client, PANEL)

    original = client.images.get(IMAGE + ":1.1.9")
    pinned = next(ref for ref in original.attrs["RepoDigests"] if ref.startswith(IMAGE + "@"))
    data = f"dcc-qa-pinned-{suffix}"
    first = start_panel(client, pinned, data, readonly_opt=True)
    with seed(first) as session:
        # Keep the original content available for a repeated test after removing
        # its named references, as in the actual containerd rollback.
        keeper = client.containers.create(original.id, name=f"dcc-qa-keep-{suffix}")
        client.images.remove(IMAGE + ":1.1.9", force=True, noprune=True)
        if pinned in client.images.get(first.attrs["Image"]).attrs.get("RepoDigests", []):
            client.images.remove(pinned, force=True, noprune=True)
        assert not client.images.get(first.attrs["Image"]).attrs.get("RepoDigests"), "RepoDigests must actually be empty"
        assert not job(session, "/api/self-update/check")["checked"]
        replacement = manual_update(client, first, good_ref)
        client.images.get(original.id).tag(IMAGE, "1.1.9")
        keeper.remove(v=False)
        assert_preserved(replacement, session, data)
        assert replacement.attrs["Config"]["Image"] == good_ref
        current = client.images.get(replacement.attrs["Image"])
        for tag in current.attrs.get("RepoTags") or []:
            client.images.remove(tag, force=True, noprune=True)
        for ref in client.images.get(replacement.attrs["Image"]).attrs.get("RepoDigests") or []:
            client.images.remove(ref, force=True, noprune=True)
        assert not client.images.get(replacement.attrs["Image"]).attrs.get("RepoDigests"), "Candidate RepoDigests must actually be empty"
        expect_current(session)
        print("PASS digest-pinned 1.1.9 with empty RepoDigests and manual recovery", flush=True)
        remove_container(client, HELPER)

        retag(REPOSITORY, "latest", broken, "rollback")
        broken_digest = offered_update_digest(session, broken, manifest_store)
        assert job(session, "/api/self-update", {"target_digest": broken_digest}, expect_restart=True)["started"]
        helper = eventually(lambda: client.containers.get(HELPER), "rollback helper")
        assert helper.wait(timeout=120)["StatusCode"] == 1
        restored = healthy_panel(client)
        assert restored.id == replacement.id
        assert_preserved(restored, session, data)

        first_check = job(session, "/api/self-update/check")
        assert first_check["retry_required"], first_check
        restored.restart()
        healthy_panel(client)
        sign_in(session)
        retag(REPOSITORY, "latest", broken, "same-manifest-new-index")
        for _ in range(5):
            result = job(session, "/api/self-update/check")
            assert result["retry_required"] and result["target_digest"] == broken_digest, result
        denied = job(session, "/api/self-update", {"target_digest": broken_digest})
        assert not denied["started"] and denied["retry_required"]
        assert client.containers.get(HELPER).id == helper.id
        failures = [item for item in api(session, "/api/reports?issues_only=1")["entries"]
                    if item["kind"] == "panel_update" and item["status"] == "error"]
        assert len(failures) == 1 and failures[0]["digest"] == broken_digest, failures
        print("PASS rollback and persisted suppression after restart and five refresh checks", flush=True)

        fixture_ref = f"ghcr.io/{FIXTURE}:stable"
        fixture = descriptor(FIXTURE, "stable", arch)
        client.images.pull(fixture_ref)
        monitor = client.containers.run(fixture_ref, ["/bin/sh", "-ec", "sleep 900"], name="dcc-qa-other",
                                        detach=True, network_mode="none")
        retag(FIXTURE, "stable", fixture, "only-index-changed")
        result = job(session, "/api/scan", {"container_ids": [monitor.id]})
        assert len(result["containers"]) == 1 and not result["containers"][0]["update_available"], result
        assert not result["containers"][0]["check_error"], result
        assert client.containers.get(monitor.id).attrs["State"]["Running"]
        print("PASS independent tagged service after index-only change", flush=True)

        installed = client.images.get(fixture_ref).id
        result = check_registry_with_only_daemon_ca(restored, monitor)
        assert not result["update_available"] and not result["check_error"], result
        retag(FIXTURE, "stable", descriptor(FIXTURE, "changed", arch), "platform-changed")
        result = check_registry_with_only_daemon_ca(restored, monitor)
        assert result["update_available"] and not result["check_error"], result
        assert client.images.get(fixture_ref).id == installed
        print("PASS registry with a CA trusted only by the daemon", flush=True)

        retag(REPOSITORY, "latest", good, "same-installed-manifest")
        expect_current(session)

        good_next = descriptor(REPOSITORY, "good-next", arch)
        retag(REPOSITORY, "latest", good_next, "retry-after-failed-helper")
        target_digest = offered_update_digest(session, good_next, manifest_store)
        assert job(session, "/api/self-update", {"target_digest": target_digest}, expect_restart=True)["started"]
        next_panel = healthy_panel(client, restored.id)
        assert_preserved(next_panel, session, data)
        next_helper = client.containers.get(HELPER)
        assert next_helper.id != helper.id
        assert next_helper.wait(timeout=120)["StatusCode"] == 0
        archived = [item for item in api(session, "/api/reports?issues_only=1")["entries"]
                    if item["kind"] == "panel_helper" and item["helper_id"] == helper.id]
        assert len(archived) == 1 and archived[0]["exit_code"] == 1 and archived[0]["digest"] == broken_digest, archived
        assert client.containers.get(monitor.id).attrs["State"]["Running"]
        expect_current(session)
        print("PASS standard retry after a failed helper, durable diagnostics and retained configuration", flush=True)

        # Reproduce the legacy 1.1.10 helper without a digest label.
        next_helper.remove(v=False)
        legacy = client.containers.run(good_ref, ["/bin/sh", "-ec", "exit 1"],
                                       name=HELPER, detach=True, network_mode="none", labels={LABEL: "true"})
        assert legacy.wait(timeout=30)["StatusCode"] == 1
        retag(REPOSITORY, "latest", good, "retry-after-legacy-helper")
        target_digest = offered_update_digest(session, good, manifest_store)
        assert job(session, "/api/self-update", {"target_digest": target_digest}, expect_restart=True)["started"]
        final_panel = healthy_panel(client, next_panel.id)
        assert_preserved(final_panel, session, data)
        final_helper = client.containers.get(HELPER)
        assert final_helper.id != legacy.id and final_helper.wait(timeout=120)["StatusCode"] == 0
        archived = [item for item in api(session, "/api/reports?issues_only=1")["entries"]
                    if item["kind"] == "panel_helper" and item["helper_id"] == legacy.id]
        assert len(archived) == 1 and archived[0]["exit_code"] == 1 and archived[0]["digest"] is None, archived
        assert client.containers.get(monitor.id).attrs["State"]["Running"]
        expect_current(session)
        print("PASS standard retry after legacy exited helper without digest", flush=True)
    remove_container(client, HELPER)
    remove_container(client, PANEL)
    update_from_web(client, good, suffix)
    print(f"PASS native matrix {arch}", flush=True)


if __name__ == "__main__":
    main()
