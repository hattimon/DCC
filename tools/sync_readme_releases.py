#!/usr/bin/env python3
"""Synchronize the README with stable, successfully published DCC releases."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from difflib import unified_diff
from itertools import count
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.update_catalog_metadata import github_json, registry_image_platforms


REPO = "hattimon/DCC"
API = f"/repos/{REPO}"
SITE = f"https://github.com/{REPO}"
START = "<!-- dcc-release-links:start -->"
END = "<!-- dcc-release-links:end -->"
PUBLISH_WORKFLOWS = {
    "v": "release.yml",
    "dcc-web-v": "dcc-web-image.yml",
    "updater-v": "container-updater.yml",
}
WEB_DOCS = {
    "dcc-web-overview": "apps/dcc-web/README.md",
    "dcc-web-install-en": "apps/dcc-web/docs/installation.md",
    "dcc-web-install-pl": "apps/dcc-web/docs/installation.pl.md",
    "dcc-web-features-en": "apps/dcc-web/docs/feature-matrix.md",
    "dcc-web-features-pl": "apps/dcc-web/docs/feature-matrix.pl.md",
    "dcc-web-mcp-en": "apps/dcc-web/docs/mcp.md",
    "dcc-web-mcp-pl": "apps/dcc-web/docs/mcp.pl.md",
}
UPDATER_README = "apps/container-updater/README.md"


@dataclass(frozen=True)
class Release:
    tag: str
    version: str
    assets: dict[str, str]

    @property
    def url(self) -> str:
        return f"{SITE}/releases/tag/{self.tag}"

    def download(self, name: str) -> str:
        url = f"{SITE}/releases/download/{self.tag}/{name}"
        if self.assets.get(name) != url:
            raise ValueError(f"{self.tag}: missing or invalid download for {name}")
        return url

    def doc(self, path: str) -> str:
        return f"{SITE}/blob/{self.tag}/{path}"


def published_releases():
    for page in count(1):
        releases = github_json(f"{API}/releases?per_page=100&page={page}")
        for release in releases:
            if not release["draft"] and not release["prerelease"] and release["published_at"]:
                yield release
        if len(releases) < 100:
            break


def publish_succeeded(prefix: str, tag: str) -> bool:
    commit = github_json(f"{API}/commits/{tag}")["sha"]
    workflow = PUBLISH_WORKFLOWS[prefix]
    runs = github_json(
        f"{API}/actions/workflows/{workflow}/runs"
        f"?head_sha={commit}&status=success&per_page=100"
    )["workflow_runs"]
    # Web and Desktop publish from version tags. Updater publishes from main,
    # and its GitHub Release is created separately at the published commit.
    branch = "main" if prefix == "updater-v" else tag
    events = {"push", "workflow_dispatch"} if prefix == "updater-v" else {"push"}
    for run in runs:
        if run["head_branch"] != branch or run["event"] not in events:
            continue
        jobs = github_json(f"{API}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        if any(job["name"] == "publish" and job["conclusion"] == "success" for job in jobs):
            return True
    return False


def select_releases() -> dict[str, Release]:
    published = list(published_releases())
    selected = {}
    for prefix in PUBLISH_WORKFLOWS:
        candidates = []
        for release in published:
            tag = release["tag_name"]
            if re.fullmatch(rf"{prefix}[0-9]+\.[0-9]+\.[0-9]+", tag):
                version = tag.removeprefix(prefix)
                candidates.append((tuple(map(int, version.split("."))), release))
        for _, release in sorted(candidates, key=lambda item: item[0], reverse=True):
            tag = release["tag_name"]
            if not publish_succeeded(prefix, tag):
                print(f"{tag}: awaiting successful publication of this revision", file=sys.stderr)
                continue
            assets = {
                asset["name"]: asset["browser_download_url"]
                for asset in release["assets"]
                if asset["state"] == "uploaded" and asset["size"] > 0
            }
            selected[prefix] = Release(tag, tag.removeprefix(prefix), assets)
            break
        else:
            raise ValueError(f"No published stable release with a successful publish job for {prefix}*")
    return selected


def verify_web_docs(release: Release) -> None:
    tree = github_json(f"{API}/git/trees/{release.tag}?recursive=1")
    if tree["truncated"]:
        raise ValueError(f"{release.tag}: GitHub truncated the tree while checking documentation")
    files = {entry["path"] for entry in tree["tree"] if entry["type"] == "blob"}
    required = set(WEB_DOCS.values()) | {f"apps/dcc-web/RELEASE_NOTES_{release.version}.md"}
    missing = required - files
    if missing:
        raise ValueError(f"{release.tag}: missing documentation: {', '.join(sorted(missing))}")


def verify_updater_install(release: Release) -> None:
    document = github_json(f"{API}/contents/{UPDATER_README}?ref={release.tag}")
    readme = base64.b64decode(document["content"]).decode("utf-8")
    if not re.search(r"^#{1,6}[ \t]+install[ \t]*\r?$", readme, re.IGNORECASE | re.MULTILINE):
        raise ValueError(f"{release.tag}: missing installation section in {UPDATER_README}")


def verify_images(web: Release, updater: Release) -> None:
    required = {("linux", "amd64"), ("linux", "arm64")}
    for name, release in (("dcc-web", web), ("dcc-container-updater", updater)):
        image = f"ghcr.io/hattimon/{name}:{release.version}"
        missing = required - registry_image_platforms(image)
        if missing:
            platforms = ", ".join("/".join(platform) for platform in sorted(missing))
            raise ValueError(f"{image}: missing public image platforms: {platforms}")


def render_block(releases: dict[str, Release]) -> str:
    desktop = releases["v"]
    web = releases["dcc-web-v"]
    updater = releases["updater-v"]
    desktop_version = desktop.version
    windows = desktop.download(f"DockerControlCenter-Setup-{desktop_version}.exe")
    debian = desktop.download(f"DockerControlCenter_{desktop_version}_amd64.deb")
    desktop.download(f"SHA256SUMS-{desktop_version}.txt")
    archive = f"DCC-Web-{web.version}-source.zip"
    web_zip = web.download(archive)
    web.download(f"{archive}.sha256")

    verify_web_docs(web)
    verify_updater_install(updater)
    verify_images(web, updater)

    updater_readme = updater.doc(UPDATER_README)
    badges = "https://img.shields.io/badge"
    docker_logo = "?logo=docker&logoColor=white"
    references = "\n".join(f"[{label}]: {web.doc(path)}" for label, path in WEB_DOCS.items())
    return (
        f"[![Windows EXE v{desktop_version}]"
        f"({badges}/Windows-EXE%20v{desktop_version}-blue)]({windows})\n"
        f"[![Linux DEB v{desktop_version}]"
        f"({badges}/Linux-DEB%20v{desktop_version}-orange)]({debian})\n"
        f"[![DCC Web v{web.version}]"
        f"({badges}/DCC%20Web-v{web.version}-20bfc8{docker_logo})]({web_zip}) "
        f"[Download / Pobierz DCC Web]({web_zip})\n"
        f"[![DCC Container Updater v{updater.version}]"
        f"({badges}/DCC%20Container%20Updater-v{updater.version}-2496ED{docker_logo})]({updater.url})\n\n"
        "DCC Web: Windows, macOS, Linux · Docker Compose.\n\n"
        "[Install DCC Web (EN)][dcc-web-install-en] · [Instalacja DCC Web (PL)][dcc-web-install-pl]\n\n"
        f"Release notes / Opisy wydań: [DCC Desktop {desktop_version}]({desktop.url}) · "
        f"[DCC Web {web.version}]({web.url}) · [DCC Container Updater {updater.version}]({updater.url}) · "
        f"[All releases / Wszystkie wydania]({SITE}/releases)\n\n"
        f"{references}\n"
        f"[dcc-updater-docs]: {updater_readme}\n"
        f"[dcc-updater-install]: {updater_readme}#install"
    )


def replace_block(readme: str, block: str) -> str:
    if readme.count(START) != 1 or readme.count(END) != 1 or readme.index(END) < readme.index(START):
        raise ValueError("README.md must contain one pair of dcc-release-links markers in order")
    before, _, remaining = readme.partition(START)
    _, _, after = remaining.partition(END)
    return f"{before}{START}\n{block}\n{END}{after}"


def verify_doc_references(readme: str) -> None:
    references = set(re.findall(r"\]\[(dcc-(?:web|updater)-[^\]\n]+)\]", readme))
    definitions = set(re.findall(r"^\[([^\]]+)\]:", readme, re.MULTILINE))
    missing = references - definitions
    if missing:
        raise ValueError(f"README.md has undefined release links: {', '.join(sorted(missing))}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="fail if the release block is out of date")
    mode.add_argument("--write", action="store_true", help="update the release block")
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    args = parser.parse_args()

    try:
        readme = args.readme.read_text(encoding="utf-8")
        releases = select_releases()
        updated = replace_block(readme, render_block(releases))
        verify_doc_references(updated)
    except (OSError, ValueError) as exc:
        print(f"README release links: {exc}", file=sys.stderr)
        return 1
    print("Verified releases: " + ", ".join(release.tag for release in releases.values()))
    if readme == updated:
        return 0
    if args.write:
        args.readme.write_text(updated, encoding="utf-8", newline="\n")
        return 0
    print("README release links are out of date. Run tools/sync_readme_releases.py --write.", file=sys.stderr)
    sys.stdout.writelines(unified_diff(readme.splitlines(True), updated.splitlines(True), "README.md", "expected"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
