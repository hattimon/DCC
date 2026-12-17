import io
import sqlite3
import sys
import ast
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from image_identity import Platform, PlatformImage
from reports import ReportStore
from updater import SELF_IMAGE, SELF_LABEL, SELF_UPDATE_HELPER_LABEL, UpdateService


OLD_ID = "sha256:" + "a" * 64
NEW_ID = "sha256:" + "b" * 64
OLD_DIGEST = "sha256:" + "c" * 64
NEW_DIGEST = "sha256:" + "d" * 64
NEW_REFERENCE = f"ghcr.io/hattimon/dcc-container-updater@{NEW_DIGEST}"


class SelfUpdateTests(unittest.TestCase):
    def setUp(self):
        self.container = SimpleNamespace(
            id="c" * 64,
            name="dcc-container-updater",
            attrs={
                "Image": OLD_ID,
                "ImageManifestDescriptor": {"digest": OLD_DIGEST, "platform": {"os": "linux", "architecture": "arm64"}},
                "Config": {
                    "Image": SELF_IMAGE,
                    "Labels": {SELF_LABEL: "true"},
                    "ExposedPorts": {"8788/tcp": {}},
                },
                "HostConfig": {
                    "NetworkMode": "bridge",
                    "AutoRemove": False,
                    "Binds": ["/var/run/docker.sock:/var/run/docker.sock"],
                    "PortBindings": {"8788/tcp": [{"HostPort": "8788"}]},
                },
                "NetworkSettings": {"Networks": {"bridge": {}}},
                "State": {"Status": "running"},
                "Mounts": [{"Type": "volume", "Destination": "/data", "RW": True}, {
                    "Type": "bind",
                    "Source": "/var/run/docker.sock",
                    "Destination": "/var/run/docker.sock",
                    "RW": True,
                }],
            },
        )
        self.container.stop = Mock()
        self.old_image = SimpleNamespace(id=OLD_ID, attrs={
            "RepoTags": [SELF_IMAGE],
            "RepoDigests": [],
            "Os": "linux",
            "Architecture": "arm64",
            "Config": {"Env": []},
        })
        self.new_image = SimpleNamespace(id=NEW_ID, attrs={
            "RepoTags": [SELF_IMAGE],
            "RepoDigests": [NEW_REFERENCE],
            "Os": "linux",
            "Architecture": "arm64",
            "Config": {"Env": []},
        })

        class Api:
            def inspect_distribution(_self, _image):
                return {
                    "Platforms": [
                        {"os": "linux", "architecture": "amd64"},
                        {"os": "linux", "architecture": "arm64", "variant": "v8"},
                        {"os": "unknown", "architecture": "unknown"},
                    ],
                    "Descriptor": {"digest": NEW_DIGEST},
                }

        class Images:
            def __init__(_self, outer):
                _self.outer = outer
                _self.pulls = []

            def get(_self, image):
                if image in {OLD_ID, SELF_IMAGE}:
                    return _self.outer.old_image if image == OLD_ID else _self.outer.new_image
                if image in {NEW_ID, NEW_REFERENCE}:
                    return _self.outer.new_image
                raise KeyError(image)

            def pull(_self, image, **_kwargs):
                _self.pulls.append(image)

        class Containers:
            def __init__(_self, outer):
                _self.outer = outer
                _self.run_args = None
                _self.other_containers = []

            def list(_self, all=False, ignore_removed=False):
                return [_self.outer.container, *_self.other_containers]

            def get(_self, identifier):
                if identifier in {_self.outer.container.id, _self.outer.container.name}:
                    return _self.outer.container
                raise KeyError(identifier)

            def create(_self, *args, **kwargs):
                _self.run_args = (args, kwargs)
                return SimpleNamespace(id="helper-id", start=Mock())

        self.client = SimpleNamespace(api=Api())
        self.client.images = Images(self)
        self.client.containers = Containers(self)
        self.service = UpdateService(self.client)
        registry = patch("updater.RegistryDocuments.platform_image", return_value=PlatformImage(
            NEW_DIGEST, NEW_ID, Platform("linux", "arm64"),
        ))
        registry.start()
        self.addCleanup(registry.stop)

    def test_panel_detects_new_image_and_offers_manual_update(self):
        result = self.service.check_self_update()
        self.assertTrue(result["checked"])
        self.assertTrue(result["update_available"])
        self.assertTrue(result["supported"])
        self.assertEqual(result["target_image"], SELF_IMAGE)

    def sdk_inventory_with_removed_job(self):
        from docker.errors import NotFound
        from docker.models.containers import ContainerCollection

        attrs={**self.container.attrs,'Id':self.container.id,'Name':'/dcc-container-updater'}
        def inspect(identifier):
            if identifier=='removed-job':raise NotFound('No such container: removed-job')
            return attrs
        self.client.api.containers=Mock(return_value=[{'Id':'removed-job'},{'Id':self.container.id}])
        self.client.api.inspect_container=Mock(side_effect=inspect)
        self.client.containers=ContainerCollection(client=self.client)

    def test_real_sdk_removed_job_does_not_abort_panel_check(self):
        self.sdk_inventory_with_removed_job()
        result=self.service.check_self_update()
        self.assertTrue(result['checked'])
        self.assertTrue(result['update_available'])
        self.assertTrue(result['supported'])
        self.client.api.containers.assert_called_once()
        self.container.stop.assert_not_called()
        self.assertEqual(self.client.images.pulls,[])

    def test_real_sdk_missing_panel_is_not_replaced_by_another_container(self):
        from docker.errors import NotFound
        self.sdk_inventory_with_removed_job()
        self.client.api.inspect_container.side_effect=NotFound('No such container')
        result=self.service.check_self_update()
        self.assertFalse(result['checked'])
        self.assertFalse(result['update_available'])
        self.assertEqual(self.client.images.pulls,[])

    def test_real_sdk_daemon_error_is_not_ignored_as_a_removed_job(self):
        from docker.errors import APIError
        self.sdk_inventory_with_removed_job()
        self.client.api.inspect_container.side_effect=APIError('daemon unavailable')
        with self.assertRaises(APIError):self.service.check_self_update()
        self.assertEqual(self.client.images.pulls,[])

    def test_self_update_uses_new_image_helper_without_stopping_current_process(self):
        progress = []
        result = self.service.start_self_update(progress.append)
        self.assertTrue(result["started"])
        self.assertEqual(self.client.images.pulls, [NEW_REFERENCE])
        self.container.stop.assert_not_called()

        args, kwargs = self.client.containers.run_args
        self.assertEqual(args[0], NEW_REFERENCE)
        self.assertEqual(kwargs["command"], ["python", "/app/self_update.py", self.container.id, NEW_ID, NEW_REFERENCE])
        self.assertEqual(kwargs["name"], "dcc-updater-self-update-helper")
        self.assertEqual(kwargs["network_mode"], "none")
        self.assertEqual(kwargs["cap_drop"], ["ALL"])
        self.assertEqual(kwargs["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(kwargs["labels"][SELF_UPDATE_HELPER_LABEL], "true")
        self.assertEqual(kwargs["volumes"]["/var/run/docker.sock"]["bind"], "/var/run/docker.sock")

    def stale_helper(self, *, status="exited", exit_code=1, own=True, digest=None):
        labels = {SELF_UPDATE_HELPER_LABEL: "true"} if own else {}
        if digest:
            labels[SELF_UPDATE_HELPER_LABEL + ".digest"] = digest
        helper = SimpleNamespace(
            id="e" * 64, name="dcc-updater-self-update-helper",
            attrs={"Image": NEW_ID, "Created": "2020-01-01T00:00:00+00:00",
                   "Config": {"Labels": labels},
                   "State": {"Status": status, "ExitCode": exit_code,
                             "Running": status == "running", "Paused": status == "paused",
                             "Restarting": status == "restarting", "FinishedAt": "2020-01-01T00:01:00Z"}},
            reload=Mock(), remove=Mock(), logs=Mock(return_value=b"gunicorn executable file not found; secret=TEST_SECRET"),
        )
        self.client.containers.other_containers = [helper]
        return helper

    def test_legacy_failed_helper_is_archived_durably_before_removal(self):
        helper = self.stale_helper()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reports.json"
            store = ReportStore(path)
            notify = Mock()
            store.on_event = notify
            def verify_archive(**kwargs):
                entries = ReportStore(path).entries
                self.assertEqual(len(entries), 1)
                event = entries[0]
                self.assertEqual(event["kind"], "panel_helper")
                self.assertEqual(event["helper_id"], helper.id)
                self.assertEqual(event["exit_code"], 1)
                self.assertIsNone(event["digest"])
                self.assertIn("gunicorn", event["message"])
                self.assertNotIn("TEST_SECRET", path.read_text(encoding="utf-8"))
                self.assertEqual(kwargs, {"v": False})
            helper.remove.side_effect = verify_archive
            result = self.service.start_self_update(archive_helper=store.archive_panel_helper)
            self.assertTrue(result["started"], result)
            helper.remove.assert_called_once_with(v=False)
            ReportStore(path).archive_panel_helper(self.service._helper_diagnostic(helper))
            self.assertEqual(len(ReportStore(path).entries), 1)
            notify.assert_not_called()
            self.container.stop.assert_not_called()

    def test_successful_helper_is_archived_without_reading_logs(self):
        helper = self.stale_helper(exit_code=0)
        archive = Mock()
        result = self.service.start_self_update(archive_helper=archive)
        self.assertTrue(result["started"], result)
        self.assertEqual(archive.call_args.args[0]["exit_code"], 0)
        helper.logs.assert_not_called()
        helper.remove.assert_called_once_with(v=False)

    def test_nonterminal_or_foreign_helper_is_never_removed(self):
        for status, own in [(s, True) for s in ("running", "paused", "restarting", "created", "removing", "unknown")] + [("exited", False)]:
            with self.subTest(status=status, own=own):
                helper = self.stale_helper(status=status, own=own)
                archive = Mock()
                result = self.service.start_self_update(archive_helper=archive)
                self.assertFalse(result["started"], result)
                archive.assert_not_called()
                helper.remove.assert_not_called()
                self.assertIsNone(self.client.containers.run_args)

    def test_incomplete_or_contradictory_terminal_state_is_preserved(self):
        for key, value in [("Running", True), ("Paused", True), ("Restarting", True), ("ExitCode", None), ("ExitCode", True), ("Running", None)]:
            with self.subTest(key=key, value=value):
                helper = self.stale_helper()
                helper.attrs["State"][key] = value
                archive = Mock()
                self.assertFalse(self.service.start_self_update(archive_helper=archive)["started"])
                archive.assert_not_called()
                helper.remove.assert_not_called()

    def test_helper_is_preserved_if_archive_unavailable_or_fails(self):
        for archive in (None, Mock(side_effect=RuntimeError("disk full"))):
            with self.subTest(archive=archive):
                helper = self.stale_helper()
                result = self.service.start_self_update(archive_helper=archive)
                self.assertFalse(result["started"], result)
                helper.remove.assert_not_called()
                self.assertIsNone(self.client.containers.run_args)

    def test_helper_state_change_after_archive_blocks_removal(self):
        helper = self.stale_helper()
        def change_state():
            if helper.reload.call_count == 2:
                helper.attrs["State"]["Running"] = True
        helper.reload.side_effect = change_state
        archive = Mock()
        self.assertFalse(self.service.start_self_update(archive_helper=archive)["started"])
        archive.assert_called_once()
        helper.remove.assert_not_called()

    def test_report_write_error_preserves_finished_helper(self):
        helper = self.stale_helper()
        with tempfile.TemporaryDirectory() as tmp:
            store = ReportStore(Path(tmp) / "reports.json")
            with patch.object(store, "_write", side_effect=OSError("disk full")):
                result = self.service.start_self_update(archive_helper=store.archive_panel_helper)
            self.assertFalse(result["started"], result)
            self.assertEqual(store.entries, [])
            self.assertTrue(store.storage_error)
            helper.remove.assert_not_called()
            self.assertIsNone(self.client.containers.run_args)

    def test_name_conflict_does_not_remove_another_attempt(self):
        from docker.errors import APIError
        helper = self.stale_helper()
        competitor = Mock()
        def reserve(*args, **kwargs):
            self.client.containers.other_containers = [competitor]
            raise APIError("Conflict: container name is already in use")
        self.client.containers.create = Mock(side_effect=reserve)
        result = self.service.start_self_update(archive_helper=Mock())
        self.assertFalse(result["started"], result)
        helper.remove.assert_called_once_with(v=False)
        competitor.remove.assert_not_called()
        self.container.stop.assert_not_called()

    def test_same_failed_digest_requires_explicit_retry(self):
        helper = self.stale_helper(digest=NEW_DIGEST)
        archive = Mock()
        result = self.service.start_self_update(archive_helper=archive)
        self.assertTrue(result["retry_required"], result)
        helper.remove.assert_not_called()
        result = self.service.start_self_update(expected_digest=NEW_DIGEST, retry=True, archive_helper=archive)
        self.assertTrue(result["started"], result)
        helper.remove.assert_called_once_with(v=False)

    def test_classic_daemon_fallback_pins_registry_digest_and_records_config_id(self):
        from requests.exceptions import SSLError

        self.container.attrs.pop("ImageManifestDescriptor")
        self.client.info = lambda: {"Driver": "vfs"}
        self.client.api.inspect_distribution = lambda _image: {
            "Platforms": [{"os": "linux", "architecture": "arm64"}],
            "Descriptor": {"digest": NEW_DIGEST, "mediaType": "application/vnd.oci.image.index.v1+json"},
        }
        self.new_image.attrs["Id"] = NEW_ID
        prepare = Mock()
        with patch("updater.RegistryDocuments.platform_image", side_effect=SSLError("private CA")):
            result = self.service.start_self_update(prepare_restart=prepare, expected_digest=NEW_ID)

        self.assertTrue(result["started"])
        self.assertEqual(self.client.images.pulls, [NEW_REFERENCE])
        prepare.assert_called_once_with(NEW_ID, NEW_ID)

    def test_current_image_does_not_launch_a_helper_or_pull(self):
        self.client.api.inspect_distribution = lambda _image: {
            "Platforms": [
                {"os": "linux", "architecture": "amd64"},
                {"os": "linux", "architecture": "arm64", "variant": "v8"},
                {"os": "unknown", "architecture": "unknown"},
            ],
            "Descriptor": {"digest": OLD_DIGEST},
        }
        result = self.service.start_self_update()
        self.assertFalse(result["started"])
        self.assertFalse(result["update_available"])
        self.assertTrue(result["checked"])
        self.assertIn("jest aktualny. Nie ma nowszego obrazu.", result["message"])
        self.assertIsNone(self.client.containers.run_args)
        self.assertEqual(self.client.images.pulls, [])

    def test_registry_failure_leaves_current_panel_running(self):
        self.client.api.inspect_distribution = Mock(side_effect=RuntimeError("TLS handshake timeout"))
        with patch("updater.time.sleep"):
            result = self.service.start_self_update()
        self.assertFalse(result["started"])
        self.assertFalse(result["update_available"])
        self.container.stop.assert_not_called()
        self.assertIsNone(self.client.containers.run_args)
        self.assertEqual(self.client.images.pulls, [])

    def test_conflicting_published_port_blocks_self_update_before_pull(self):
        other = SimpleNamespace(
            id="d" * 64,
            name="other-service",
            attrs={
                "Config": {"Image": "example/service:latest", "Labels": {}},
                "HostConfig": {
                    "NetworkMode": "bridge",
                    "PortBindings": {"8080/tcp": [{"HostPort": "8788"}]},
                },
                "NetworkSettings": {"Networks": {"bridge": {}}},
                "State": {"Status": "exited"},
            },
        )
        self.client.containers.other_containers.append(other)
        result = self.service.start_self_update()
        self.assertTrue(result["update_available"])
        self.assertFalse(result["supported"])
        self.assertFalse(result["started"])
        self.assertIn("other-service", result["message"])
        self.assertEqual(self.client.images.pulls, [])
        self.assertIsNone(self.client.containers.run_args)

    def test_helper_accepts_only_a_self_container_and_official_pinned_image(self):
        with patch.object(self.service, "update_one", return_value="updated") as update_one:
            result = self.service.replace_self_from_helper(self.container.id, NEW_ID)
        self.assertEqual(result, "updated")
        update_one.assert_called_once_with(
            self.container,
            NEW_REFERENCE,
            _allow_self=True,
            _image_already_pulled=True,
            _expected_image_id=NEW_ID,
        )
        with self.assertRaisesRegex(ValueError, "identyfikator obrazu"):
            self.service.replace_self_from_helper(self.container.id, "--invalid")

    def test_helper_will_not_replace_panel_without_a_verified_immutable_named_reference(self):
        self.new_image.attrs['RepoDigests']=[]
        with patch.object(self.service,'update_one') as replace:
            with self.assertRaisesRegex(RuntimeError,'Brak przypiętej nazwy'):
                self.service.replace_self_from_helper(self.container.id,NEW_ID)
            replace.assert_not_called()
        self.container.stop.assert_not_called()

    def test_helper_rejects_digest_resolving_to_an_unexpected_image(self):
        original_get=self.client.images.get
        def resolve(reference):
            return self.old_image if reference==NEW_REFERENCE else original_get(reference)
        with patch.object(self.client.images,'get',side_effect=resolve), patch.object(self.service,'update_one') as replace:
            with self.assertRaisesRegex(RuntimeError,'Brak przypiętej nazwy'):
                self.service.replace_self_from_helper(self.container.id,NEW_ID)
            replace.assert_not_called()

    def test_wrong_replacement_image_is_rolled_back_before_it_can_start(self):
        self.container.rename=Mock()
        self.container.start=Mock()
        self.container.remove=Mock()
        replacement=SimpleNamespace(attrs={'Image':OLD_ID},start=Mock(),stop=Mock(),remove=Mock())
        self.client.api.create_container_from_config=Mock(return_value={'Id':'replacement-id'})
        original_get=self.client.containers.get
        with patch.object(self.client.containers,'get',side_effect=lambda value:replacement if value=='replacement-id' else original_get(value)), \
                patch.object(self.service,'_create_config',return_value={}):
            with self.assertRaises(RuntimeError):
                self.service.update_one(self.container,NEW_REFERENCE,_allow_self=True,_image_already_pulled=True,_expected_image_id=NEW_ID)
        replacement.start.assert_not_called()
        replacement.remove.assert_called_once_with(v=False, force=True)
        self.container.start.assert_called_once()
        self.assertEqual(self.container.rename.call_args.args[0],self.container.name)
        self.container.remove.assert_not_called()

    def test_named_digest_is_recognised_by_existing_desktop_store_matching(self):
        source=Path(__file__).resolve().parents[3]/'DockerControlCenter.py'
        if not source.exists():self.skipTest('Desktop source is not included in standalone app checkout')
        names={'normalize_container_image','container_image_name','template_matches_container'}
        module=ast.parse(source.read_text(encoding='utf-8-sig'))
        functions=ast.Module(body=[node for node in module.body if isinstance(node,ast.FunctionDef) and node.name in names],type_ignores=[])
        scope={'ImageTemplate':SimpleNamespace}
        exec(compile(functions,str(source),'exec'),scope)
        template=SimpleNamespace(image=SELF_IMAGE,default_name='dcc-container-updater')
        running=SimpleNamespace(name=template.default_name,attrs={'Config':{'Image':NEW_ID}})
        self.assertFalse(scope['template_matches_container'](template,running))
        running.attrs['Config']['Image']=NEW_REFERENCE
        self.assertTrue(scope['template_matches_container'](template,running))

    def test_external_orchestrator_updates_arm64_panel_with_empty_repodigests_opt_ro_and_backup(self):
        arm_manifest = "sha256:" + "4" * 64
        arm_config = "sha256:" + "5" * 64
        arm_ref = f"ghcr.io/hattimon/dcc-container-updater@{arm_manifest}"
        arm_old_image = SimpleNamespace(
            id=OLD_ID,
            attrs={
                "Id": OLD_ID,
                "Os": "linux",
                "Architecture": "arm64",
                "RepoTags": ["ghcr.io/hattimon/dcc-container-updater:latest"],
                "RepoDigests": [],
                "Config": {"Env": ["PATH=/usr/local/bin:/usr/bin:/bin"], "Cmd": ["gunicorn"], "Entrypoint": None},
            },
        )
        arm_new_image = SimpleNamespace(
            id=arm_config,
            attrs={
                "Id": arm_config,
                "Os": "linux",
                "Architecture": "arm64",
                "RepoTags": [],
                "RepoDigests": [arm_ref],
                "Config": {"Env": ["PATH=/usr/local/lib/dcc-updater/venv/bin:/usr/local/bin:/usr/bin:/bin"], "Cmd": ["gunicorn"], "Entrypoint": None},
            },
        )
        rpi_panel = SimpleNamespace(
            id="rpi119panel1234567890",
            name="dcc-container-updater",
            status="running",
            image=arm_old_image,
            attrs={
                "Name": "/dcc-container-updater",
                "Image": OLD_ID,
                "State": {"Status": "running", "Health": {"Status": "healthy"}},
                "Config": {
                    "Image": SELF_IMAGE,
                    "Labels": {"com.hattimon.dcc-updater": "true"},
                    "Env": ["PATH=/usr/local/bin:/usr/bin:/bin"],
                    "ExposedPorts": {"8788/tcp": {}},
                    "Healthcheck": {"Test": ["CMD", "python", "-c", "print(1)"]},
                },
                "HostConfig": {
                    "NetworkMode": "bridge",
                    "PortBindings": {"8788/tcp": [{"HostIp": "", "HostPort": "8788"}]},
                    "Binds": ["/var/run/docker.sock:/var/run/docker.sock", "/opt:/opt:ro"],
                    "Mounts": [{"Type": "volume", "Source": "dcc_updater_data", "Target": "/data", "ReadOnly": False}],
                },
                "Mounts": [
                    {"Type": "volume", "Name": "dcc_updater_data", "Destination": "/data", "RW": True},
                    {"Type": "bind", "Source": "/opt", "Destination": "/opt", "RW": False},
                    {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True},
                ],
                "NetworkSettings": {"Networks": {"bridge": {}}, "Ports": {"8788/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8788"}]}},
            },
            stop=Mock(),
            rename=Mock(),
            start=Mock(),
            remove=Mock(),
            get_archive=Mock(side_effect=lambda _path: ([self._tar_bytes({"data/schedule.json": b'{"enabled": false}'})], {"name": "data"})),
        )
        replacement = SimpleNamespace(
            id="rpi1111panel9876543210",
            name="dcc-container-updater",
            status="running",
            image=arm_new_image,
            attrs={
                **rpi_panel.attrs,
                "Image": arm_config,
                "Config": {**rpi_panel.attrs["Config"], "Image": arm_ref},
                "State": {"Status": "running", "Health": {"Status": "healthy"}},
            },
            start=Mock(),
            stop=Mock(),
            remove=Mock(),
            reload=Mock(),
        )
        client = MagicMock()
        client.info.return_value = {"Driver": "overlay2", "DriverStatus": []}
        client.containers.list.return_value = [rpi_panel]
        client.containers.get.side_effect = lambda cid: replacement if cid == replacement.id else rpi_panel
        client.images.get.side_effect = lambda ref: arm_new_image if ref in {arm_ref, arm_config} else arm_old_image
        client.api.create_container_config.side_effect = lambda **kw: kw
        client.api.create_container_from_config.return_value = {"Id": replacement.id}

        # Internal updater service MUST continue blocking self-replacement via inspect_container/update_one.
        internal = UpdateService(client, catalog_loader=lambda: [])
        internal_scan = internal.inspect_container(rpi_panel, [], all_containers=[rpi_panel])
        self.assertFalse(internal_scan["supported"])
        with self.assertRaisesRegex(RuntimeError, "Aktualizacja samego panelu"):
            internal.update_one(rpi_panel, arm_ref)

        # External orchestrator (DCC Web) checks, backs up /data, preserves /opt:ro, updates and verifies current state.
        from image_identity import Platform, PlatformImage
        from updater import RegistryComparison
        target_platform = Platform("linux", "arm64")
        avail_cmp = RegistryComparison(True, "Porównano digest obrazu z rejestrem.", PlatformImage(arm_manifest, arm_config, target_platform), arm_config, arm_manifest)
        current_cmp = RegistryComparison(False, "Porównano digest obrazu z rejestrem.", PlatformImage(arm_manifest, arm_config, target_platform), arm_config, arm_manifest)
        with tempfile.TemporaryDirectory() as tmp:
            backup_dir = Path(tmp) / "updater-backups"
            external = UpdateService(client, catalog_loader=lambda: [], external_orchestrator=True, backup_directory=backup_dir)
            with patch.object(external, "_compare_registry_image", return_value=avail_cmp):
                checked = external.inspect_container(rpi_panel, [], all_containers=[rpi_panel])
                self.assertTrue(checked["update_available"], checked)
                self.assertTrue(checked["supported"], checked)
                self.assertFalse(checked["auto_update_supported"])
                self.assertEqual(checked["target_image"], arm_ref)
                applied = external.update_selected([rpi_panel.id])
            self.assertEqual(len(applied), 1)
            self.assertTrue(applied[0]["ok"], applied)
            self.assertIn("Kopia danych:", applied[0]["result"])
            backups = list(backup_dir.glob("dcc-updater-data-*.tar"))
            self.assertEqual(len(backups), 1)
            with tarfile.open(backups[0], "r:*") as arc:
                self.assertIn("data/schedule.json", arc.getnames())
            client.images.pull.assert_called_once_with(arm_ref)
            created_cfg = client.api.create_container_from_config.call_args.args[0]
            self.assertIn("/opt:/opt:ro", created_cfg["host_config"]["Binds"])
            rpi_panel.stop.assert_called_once()
            replacement.start.assert_called_once()
            rpi_panel.remove.assert_called_once_with(v=False)

            with patch.object(external, "_compare_registry_image", return_value=current_cmp):
                post = external.inspect_container(replacement, [], all_containers=[replacement])
            self.assertFalse(post["update_available"])
            self.assertFalse(post["check_error"])
            self.assertIn("aktualny", post["message"].lower())

    def test_external_orchestrator_aborts_before_stop_if_backup_fails(self):
        arm_ref = f"ghcr.io/hattimon/dcc-container-updater@sha256:{'4' * 64}"
        self.container.attrs["Mounts"] = [
            {"Type": "volume", "Name": "dcc_updater_data", "Destination": "/data", "RW": True},
        ]
        self.container.get_archive = Mock(side_effect=RuntimeError("archive read denied"))
        self.container.rename = Mock()
        self.client.api.create_container_config = Mock(return_value={})
        self.new_image.attrs["Os"] = "linux"
        self.new_image.attrs["Architecture"] = "arm64"
        self.new_image.attrs["Config"] = {"Env": [], "Cmd": ["gunicorn"], "Entrypoint": None}
        original_get = self.client.images.get
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.client.images, "get", side_effect=lambda ref: self.new_image if ref == arm_ref else original_get(ref)
        ):
            external = UpdateService(self.client, catalog_loader=lambda: [], external_orchestrator=True, backup_directory=Path(tmp))
            with self.assertRaisesRegex(RuntimeError, "automatycznej kopii zapasowej /data"):
                external.update_one(self.container, arm_ref, _image_already_pulled=True)
        self.container.stop.assert_not_called()
        self.container.rename.assert_not_called()

    def test_missing_local_metadata_reports_distinct_diagnostic_from_registry_error(self):
        from image_identity import Platform, PlatformImage
        self.client.api.inspect_distribution = Mock(return_value={
            "Descriptor": {"digest": "sha256:" + "8" * 64, "mediaType": "application/vnd.oci.image.index.v1+json"},
            "Platforms": [{"os": "linux", "architecture": "arm64"}],
        })
        self.client.info = Mock(return_value={"Driver": "unknown-driver", "DriverStatus": []})
        local = SimpleNamespace(id="sha256:" + "9" * 64, attrs={"Os": "linux", "Architecture": "arm64", "RepoDigests": []})
        with patch("updater.RegistryDocuments.platform_image", return_value=PlatformImage("sha256:" + "a" * 64, "sha256:" + "b" * 64, Platform("linux", "arm64"))):
            available, detail = self.service._registry_digest(SELF_IMAGE, local)
        self.assertIsNone(available)
        self.assertIn("RepoDigests", detail)
        self.assertNotIn("Rejestr nie udostępnił", detail)

    @staticmethod
    def _tar_bytes(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as arc:
            for name, payload in files.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                arc.addfile(info, io.BytesIO(payload))
        return buf.getvalue()

    def test_external_orchestrator_verifies_sqlite_backup_with_active_uncheckpointed_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "live"
            src_dir.mkdir()
            db_file = src_dir / "state.db"
            conn = sqlite3.connect(str(db_file))
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_autocheckpoint=0")
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
                conn.execute("INSERT INTO items (val) VALUES ('committed-in-wal-only')")
                conn.commit()
                wal_file = Path(f"{db_file}-wal")
                self.assertTrue(wal_file.exists() and wal_file.stat().st_size > 0, "Expected active uncheckpointed WAL")
                entries = {"data/state.db": db_file.read_bytes(), "data/state.db-wal": wal_file.read_bytes()}
                shm_file = Path(f"{db_file}-shm")
                if shm_file.exists():
                    entries["data/state.db-shm"] = shm_file.read_bytes()
                tar_payload = self._tar_bytes(entries)
            finally:
                conn.close()

            backup_dir = Path(tmp) / "backups"
            panel = SimpleNamespace(
                id="walpanel1234567890",
                attrs={"Mounts": [{"Destination": "/data", "Type": "volume", "Name": "dcc_updater_data"}]},
                get_archive=Mock(return_value=([tar_payload], {"name": "data"})),
            )
            external = UpdateService(self.client, catalog_loader=lambda: [], external_orchestrator=True, backup_directory=backup_dir)
            saved = external._backup_panel_data(panel)
            self.assertIsNotNone(saved)
            self.assertTrue(saved.is_file())

            # Extract saved backup and prove the active WAL row is intact and passes integrity_check.
            restore_dir = Path(tmp) / "restore"
            restore_dir.mkdir()
            with tarfile.open(saved, "r:*") as arc:
                arc.extractall(restore_dir, filter="data")
            check = sqlite3.connect(str(restore_dir / "data" / "state.db"))
            try:
                self.assertEqual(check.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(check.execute("SELECT val FROM items").fetchall(), [("committed-in-wal-only",)])
            finally:
                check.close()

    def test_external_orchestrator_rejects_corrupt_sqlite_backup_and_supports_online_snapshot_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Corrupt SQLite without online snapshot recovery -> MUST abort.
            corrupt_tar = self._tar_bytes({"data/broken.db": b"SQLite format 3\x00" + b"\xff" * 4096})
            backup_dir = Path(tmp) / "backups"
            panel_no_exec = SimpleNamespace(
                id="corruptpanel123456",
                attrs={"Mounts": [{"Destination": "/data", "Type": "volume", "Name": "dcc_updater_data"}]},
                get_archive=Mock(return_value=([corrupt_tar], {"name": "data"})),
            )
            external = UpdateService(self.client, catalog_loader=lambda: [], external_orchestrator=True, backup_directory=backup_dir)
            with self.assertRaisesRegex(RuntimeError, "kopii zapasowej /data"):
                external._backup_panel_data(panel_no_exec)
            self.assertEqual(list(backup_dir.glob("dcc-updater-data-*.tar")), [])

            # 2) Torn hot-copy + valid online SQLite Backup API snapshot -> recovers and strips stale WAL/SHM.
            good_db = Path(tmp) / "good.db"
            c = sqlite3.connect(str(good_db))
            c.execute("CREATE TABLE ok (k TEXT)")
            c.execute("INSERT INTO ok VALUES ('recovered')")
            c.commit()
            c.close()
            import base64
            encoded = base64.b64encode(good_db.read_bytes())
            torn_tar = self._tar_bytes({
                "data/broken.db": b"SQLite format 3\x00" + b"\xff" * 4096,
                "data/broken.db-wal": b"stale-wal",
            })
            panel_with_exec = SimpleNamespace(
                id="recoverpanel123456",
                attrs={"Mounts": [{"Destination": "/data", "Type": "volume", "Name": "dcc_updater_data"}]},
                get_archive=Mock(return_value=([torn_tar], {"name": "data"})),
                exec_run=Mock(return_value=SimpleNamespace(exit_code=0, output=encoded)),
            )
            saved = external._backup_panel_data(panel_with_exec)
            self.assertIsNotNone(saved)
            with tarfile.open(saved, "r:*") as arc:
                names = arc.getnames()
                self.assertIn("data/broken.db", names)
                self.assertNotIn("data/broken.db-wal", names)
                restored = Path(tmp) / "restored-online"
                restored.mkdir()
                arc.extractall(restored, filter="data")
            verify = sqlite3.connect(str(restored / "data" / "broken.db"))
            try:
                self.assertEqual(verify.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(verify.execute("SELECT k FROM ok").fetchall(), [("recovered",)])
            finally:
                verify.close()

    def test_manual_container_update_cannot_enable_self_replacement(self):
        with self.assertRaisesRegex(RuntimeError, "samego panelu"):
            self.service.update_one(self.container, NEW_ID)


if __name__ == "__main__":
    unittest.main()
