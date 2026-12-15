"""Read the platform-specific identity of an OCI or Docker registry image."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from requests.utils import parse_dict_header


INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
METADATA_LIMIT = 4 * 1024 * 1024


class ImageMetadataError(ValueError):
    """The available metadata cannot identify a single runnable platform image."""


def sha256(value) -> str | None:
    if isinstance(value, str) and DIGEST.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class Platform:
    os: str
    architecture: str
    variant: str = ""
    os_version: str = ""

    @classmethod
    def from_metadata(cls, value) -> Platform | None:
        if not isinstance(value, dict):
            return None
        os_name = str(value.get("os") or value.get("Os") or value.get("OS") or "").lower()
        arch = str(value.get("architecture") or value.get("Architecture") or "").lower()
        variant = str(value.get("variant") or value.get("Variant") or "").lower()
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", part) and part != "unknown" for part in (os_name, arch)):
            return None
        if variant and not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", variant):
            return None
        return cls(os_name, arch, variant, str(value.get("os.version") or value.get("OsVersion") or ""))

    def __str__(self):
        return "/".join(part for part in (self.os, self.architecture, self.variant) if part)

    def matches(self, other: Platform, *, exact: bool = True) -> bool:
        if (self.os, self.architecture) != (other.os, other.architecture):
            return False
        if self.os_version and other.os_version and self.os_version != other.os_version:
            return False
        if not exact:
            return True
        default = {"arm64": "v8", "amd64": "v1"}.get(self.architecture, "")
        # ARM variants without a default are ambiguous if an index offers more than one.
        return not (self.variant or default) or (self.variant or default) == (other.variant or default)


@dataclass(frozen=True)
class PlatformImage:
    manifest: str | None
    config: str | None
    platform: Platform


class RegistryDocuments:
    """Fetch only hash-verified metadata by digest, without pulling or retagging images."""

    def __init__(self, repository: str, auth: dict | None):
        host, path = repository.split("/", 1)
        if host == "docker.io":
            host = "registry-1.docker.io"
        self.host = host
        self.path = path
        self.base = f"https://{host}/v2/{path}"
        if urlsplit(self.base).netloc != host or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*", path):
            raise ImageMetadataError("Nieprawidłowa nazwa repozytorium obrazu.")
        self.credentials = (auth["username"], auth["password"]) if auth else None
        self.authorization = None

    def _authorize(self, challenge: str) -> None:
        scheme, _, parameters = challenge.partition(" ")
        if scheme.lower() == "basic" and self.credentials:
            self.authorization = self.credentials
            return
        if scheme.lower() != "bearer":
            raise ImageMetadataError("Rejestr wymaga obsługiwanej metody logowania.")
        parameters = parse_dict_header(parameters)
        realm = urlsplit(parameters.get("realm") or "")
        if realm.scheme != "https" or not realm.hostname or realm.username or realm.password:
            raise ImageMetadataError("Rejestr zwrócił nieprawidłowy adres autoryzacji.")
        trusted = realm.netloc == self.host or (
            self.host == "registry-1.docker.io" and realm.netloc == "auth.docker.io"
        )
        with requests.get(
            realm.geturl(),
            params={"service": parameters.get("service", ""), "scope": f"repository:{self.path}:pull"},
            auth=self.credentials if trusted and self.credentials else lambda request: request,
            timeout=(4, 8),
            allow_redirects=False,
            stream=True,
        ) as response:
            token = self._read_json(response, limit=65536)[0]
        self.authorization = token.get("token") or token.get("access_token")
        if not isinstance(self.authorization, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", self.authorization):
            raise ImageMetadataError("Rejestr nie zwrócił poprawnego tokenu odczytu.")

    @staticmethod
    def _read_json(response, digest=None, *, limit=METADATA_LIMIT):
        response.raise_for_status()
        if response.status_code != 200:
            raise ImageMetadataError("Rejestr nie zwrócił dokumentu obrazu.")
        raw = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            raw.extend(chunk)
            if len(raw) > limit:
                raise ImageMetadataError("Dokument rejestru przekracza dozwolony rozmiar.")
        if digest and "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
            raise ImageMetadataError("Treść dokumentu rejestru nie pasuje do żądanego digestu.")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ImageMetadataError("Rejestr zwrócił nieprawidłowy dokument obrazu.") from exc
        if not isinstance(result, dict):
            raise ImageMetadataError("Rejestr zwrócił nieprawidłowy dokument obrazu.")
        return result, response.headers.get("Content-Type", "").partition(";")[0].strip()

    def _document(self, endpoint: str, digest: str):
        headers = {"Accept": ", ".join(sorted(INDEX_TYPES | MANIFEST_TYPES))} if endpoint == "manifests" else {}
        for attempt in range(2):
            auth = self.authorization if isinstance(self.authorization, tuple) else lambda request: request
            if isinstance(self.authorization, str):
                headers["Authorization"] = f"Bearer {self.authorization}"
            with requests.get(
                f"{self.base}/{endpoint}/{digest}", headers=headers, auth=auth, timeout=(4, 8),
                stream=True,
            ) as response:
                if response.status_code != 401 or attempt:
                    return self._read_json(response, digest)
                challenge = response.headers.get("WWW-Authenticate", "")
            self._authorize(challenge)

    def platform_image(self, root: dict, platform: Platform) -> PlatformImage:
        """Resolve the selected manifest, ignoring index entries for attestations."""
        candidates = {}
        documents = {}
        stack = [(root, None, 0)]
        while stack:
            descriptor, hint, depth = stack.pop()
            digest = sha256(descriptor.get("digest"))
            if not digest or depth > 4:
                raise ImageMetadataError("Rejestr nie udostępnił porównywalnego digestu obrazu.")
            if digest not in documents:
                if len(documents) == 32:
                    raise ImageMetadataError("Indeks obrazu zawiera zbyt wiele pasujących dokumentów.")
                documents[digest] = self._document("manifests", digest)
            document, content_type = documents[digest]
            media = document.get("mediaType") or descriptor.get("mediaType") or content_type
            if media in MANIFEST_TYPES:
                config = document.get("config") or {}
                config_digest = sha256(config.get("digest")) if isinstance(config, dict) else None
                if not config_digest or config.get("mediaType") not in CONFIG_TYPES:
                    raise ImageMetadataError("Manifest nie zawiera prawidłowej konfiguracji obrazu.")
                if hint is None:
                    metadata, _ = self._document("blobs", config_digest)
                    hint = Platform.from_metadata(metadata)
                if hint and platform.matches(hint):
                    candidates[digest] = PlatformImage(digest, config_digest, hint)
                continue
            if media not in INDEX_TYPES or not isinstance(document.get("manifests"), list):
                raise ImageMetadataError("Rejestr nie udostępnił porównywalnego digestu obrazu.")
            for entry in document["manifests"]:
                if not isinstance(entry, dict) or entry.get("mediaType") not in INDEX_TYPES | MANIFEST_TYPES:
                    continue
                annotations = entry.get("annotations") or {}
                if entry.get("artifactType") or (isinstance(annotations, dict) and
                        annotations.get("vnd.docker.reference.type") == "attestation-manifest"):
                    continue
                declared = entry.get("platform")
                entry_platform = Platform.from_metadata(declared) if declared is not None else hint
                if (declared is not None and entry_platform is None) or (entry_platform and not platform.matches(entry_platform)):
                    continue
                stack.append((entry, entry_platform, depth + 1))
            if len(stack) > 32:
                raise ImageMetadataError("Indeks obrazu zawiera zbyt wiele pasujących dokumentów.")
        if not candidates:
            raise ImageMetadataError(f"Obraz w rejestrze nie zawiera wariantu {platform}.")
        if len(candidates) != 1:
            raise ImageMetadataError(f"Rejestr udostępnił kilka niejednoznacznych manifestów dla {platform}.")
        return next(iter(candidates.values()))
