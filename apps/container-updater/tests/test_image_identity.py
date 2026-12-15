from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from docker.errors import ImageNotFound

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from image_identity import ImageMetadataError, Platform, RegistryDocuments
from updater import UpdateService


REPO = "ghcr.io/example/service"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"


class RegistryIdentityTests(unittest.TestCase):
    def setUp(self):
        self.payloads = {}
        self.arm = self.image("arm64", variant="v8")
        self.amd = self.image("amd64")
        self.root = self.document({"mediaType": OCI_INDEX, "manifests": [self.arm, self.amd]})
        self.inspect = Mock(side_effect=lambda *_args, **_kwargs: {"Descriptor": self.root})
        self.service = UpdateService(SimpleNamespace(api=SimpleNamespace(inspect_distribution=self.inspect)))
        transport = patch("image_identity.requests.get", side_effect=self.get_document)
        self.get = transport.start()
        self.addCleanup(transport.stop)

    def document(self, value):
        raw = json.dumps(value, sort_keys=True).encode()
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        self.payloads[digest] = raw
        return {"digest": digest, "mediaType": value.get("mediaType", ""), "size": len(raw)}

    def image(self, arch, *, variant="", rev="first"):
        platform = {"os": "linux", "architecture": arch}
        if variant:
            platform["variant"] = variant
        config = self.document({**platform, "rev": rev, "mediaType": OCI_CONFIG})
        return {**self.document({"mediaType": OCI_MANIFEST, "config": config}), "platform": platform}

    def get_document(self, url, **_kwargs):
        digest = url.rsplit("/", 1)[-1]
        response = requests.Response()
        if digest in self.payloads:
            response.status_code = 200
            response._content = self.payloads[digest]
        else:
            response.status_code = 404
            response._content = b"{}"
        response._content_consumed = True
        return response

    def local(self, root, arch):
        return SimpleNamespace(id=root["digest"], attrs={
            "Descriptor": root, "RepoDigests": [],
            "Os": "linux", "Architecture": arch,
        })

    def running(self, selected):
        return SimpleNamespace(attrs={"ImageManifestDescriptor": selected})

    def test_shared_scan_cache_keeps_architectures_separate(self):
        mine = self.local(self.document({"mediaType": OCI_INDEX, "manifests": []}), "amd64")
        cache = {}
        old_arm = self.image("arm64", variant="v8", rev="previous")
        self.assertIs(self.service._registry_digest(REPO, mine, self.running(self.amd), cache)[0], False)
        self.assertIs(self.service._registry_digest(REPO, mine, self.running(old_arm), cache)[0], True)
        self.inspect.assert_called_once()

    def test_nested_index_ignores_attestation_and_uses_running_arch_not_host_metadata(self):
        nested = self.document({"mediaType": OCI_INDEX, "manifests": [self.arm]})
        attestation = {**self.image("arm64", variant="v8", rev="signature"),
                       "annotations": {"vnd.docker.reference.type": "attestation-manifest"}}
        self.root = self.document({"mediaType": OCI_INDEX, "manifests": [nested, attestation, self.amd]})
        old = self.local(self.amd, "amd64")
        running = self.running(self.arm)
        self.assertIs(self.service._registry_digest(REPO, old, running)[0], False)
        self.assertTrue(all(call.args[0].endswith(self.root["digest"]) or call.args[0].endswith(nested["digest"])
                            or call.args[0].endswith(self.arm["digest"]) for call in self.get.call_args_list))

    def test_classic_store_compares_config_without_repo_digests(self):
        self.service.client.info = lambda: {"Driver": "overlay2"}
        config = json.loads(self.payloads[self.arm["digest"]])["config"]["digest"]
        image = SimpleNamespace(id=config, attrs={"Os": "linux", "Architecture": "arm64", "RepoDigests": []})
        self.assertIs(self.service._registry_digest(REPO, image)[0], False)
        image.id = "sha256:" + "f" * 64
        self.assertIs(self.service._registry_digest(REPO, image)[0], True)
        self.service.client.info = lambda: {"Driver": "overlayfs", "DriverStatus": [
            ["driver-type", "io.containerd.snapshotter.v1"],
        ]}
        self.assertIsNone(self.service._registry_digest(REPO, image)[0])

    def test_index_hash_difference_alone_cannot_establish_update(self):
        old_root = self.document({"mediaType": OCI_INDEX, "manifests": [self.arm]})
        self.assertIsNone(self.service._registry_digest(REPO, self.local(old_root, "arm64"))[0])

    def test_pinned_index_tracks_its_arm_child_with_no_repo_digests(self):
        pinned = f"{REPO}@{self.root['digest']}"
        local = self.local(self.arm, "arm64")
        self.assertIs(self.service._registry_digest(pinned, local)[0], False)
        self.assertIsNone(self.service._registry_digest(pinned, self.local(self.image("arm64", rev="other"), "arm64"))[0])
        self.assertIsNone(self.service._catalog_candidate(pinned, [{"image": REPO + ":2"}]))

    def test_registry_failure_does_not_reuse_previous_mutable_tag(self):
        old = self.local(self.image("arm64", rev="previous"), "arm64")
        self.assertIs(self.service._registry_digest(REPO, old)[0], True)
        self.inspect.side_effect = RuntimeError("manifest unknown 404")
        checked, message = self.service._registry_digest(REPO, old)
        self.assertIsNone(checked)
        self.assertIn("nie znalazł", message)

    def test_hash_mismatch_fails_closed_even_when_child_platform_looks_valid(self):
        original = self.root
        self.payloads[original["digest"]] = b'{"mediaType":"' + OCI_MANIFEST.encode() + b'"}'
        checked, message = self.service._registry_digest(REPO, self.local(self.arm, "arm64"))
        self.assertIsNone(checked)
        self.assertIn("nie pasuje", message)

    def test_http_registry_falls_back_to_immutable_daemon_pull(self):
        registry = "registry.local:5000/example/service"
        self.inspect.side_effect = None
        self.inspect.return_value = {"Descriptor": self.root, "Platforms": [self.arm["platform"], self.amd["platform"]]}
        self.get.side_effect = requests.exceptions.SSLError("HTTPS requested from an HTTP-only registry")
        cached_index = self.local(self.root, "amd64")
        images = self.service.client.images = Mock()
        images.get.side_effect = [ImageNotFound("uncached"), cached_index, cached_index]
        api = self.service.client.api
        api._url = Mock(return_value="local image inspection")
        api._get = Mock()
        api._result = Mock(return_value={
            "Id": self.arm["digest"], "Descriptor": self.arm, "Os": "linux", "Architecture": "arm64",
        })
        auth = {"username": "reader", "password": "test-registry-token"}
        self.service.registry_auth_loader = lambda _image: auth

        old_arm = self.image("arm64", variant="v8", rev="previous")
        old = self.local(old_arm, "arm64")
        result = self.service._compare_registry_image(registry + ":stable", old, self.running(old_arm))
        self.assertIs(result.available, True)
        self.assertEqual(result.reference_digest, self.arm["digest"])
        self.assertIs(self.service._registry_digest(registry + ":stable", old, self.running(self.arm))[0], False)

        pinned = f"{registry}@{self.root['digest']}"
        images.pull.assert_called_once_with(pinned, platform="linux/arm64/v8", auth_config=auth)
        api._url.assert_called_with("/images/{0}/json", pinned)
        self.assertEqual(json.loads(api._get.call_args.kwargs["params"]["platform"]), self.arm["platform"])

    def test_daemon_only_ca_compares_classic_config_separately_from_pull_reference(self):
        self.inspect.side_effect = None
        self.inspect.return_value = {"Descriptor": self.root, "Platforms": [self.arm["platform"]]}
        self.get.side_effect = requests.exceptions.SSLError("certificate signed by a private CA")
        config = json.loads(self.payloads[self.arm["digest"]])["config"]["digest"]
        platform = {"Os": "linux", "Architecture": "arm64"}
        image = SimpleNamespace(id="sha256:" + "f" * 64, attrs=platform)
        self.service.client.info = lambda: {"Driver": "overlay2"}
        images = self.service.client.images = Mock()
        images.get.return_value = SimpleNamespace(attrs={**platform, "Id": config})

        result = self.service._compare_registry_image(REPO, image)
        self.assertIs(result.available, True)
        self.assertEqual(result.target_digest, config)
        self.assertEqual(result.reference_digest, self.root["digest"])
        image.id = config
        self.assertIs(self.service._registry_digest(REPO, image)[0], False)
        images.pull.assert_not_called()

    def test_daemon_fallback_requires_a_unique_matching_platform(self):
        self.inspect.side_effect = None
        self.inspect.return_value = {"Descriptor": self.root, "Platforms": [self.arm["platform"]] * 2}
        self.get.side_effect = requests.exceptions.ConnectionError("HTTPS transport unavailable")
        images = self.service.client.images = Mock()
        self.assertIsNone(self.service._registry_digest(REPO, self.local(self.arm, "arm64"))[0])
        images.get.assert_not_called()
        images.pull.assert_not_called()

    def test_multiple_arm64_candidates_are_unknown(self):
        another = self.image("arm64", variant="v8", rev="second")
        self.root = self.document({"mediaType": OCI_INDEX, "manifests": [self.arm, another]})
        with self.assertRaisesRegex(ImageMetadataError, "niejednoznacznych"):
            RegistryDocuments(REPO, None).platform_image(self.root, Platform("linux", "arm64"))
