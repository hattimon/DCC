import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import sync_readme_releases as sync


def release_record(tag, *, draft=False, prerelease=False):
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": "2026-12-15T20:26:46Z",
        "assets": [],
    }


class ReadmeReleaseSyncTests(unittest.TestCase):
    def test_select_independent_versions_and_wait_for_updater_publication(self):
        releases = [
            release_record("v1.4.0", draft=True),
            release_record("dcc-web-v0.4.0", prerelease=True),
            release_record("dcc-web-v0.3.8"),
            release_record("updater-v1.1.9"),
            release_record("v1.3.12"),
            release_record("updater-v1.1.11"),
            release_record("dcc-web-v0.3.9"),
            release_record("updater-v1.1.12"),
            release_record("updater-v1.2.0-rc.1"),
            release_record("kiri-manager-v0.1.3"),
        ]
        with (
            patch.object(sync, "github_json", return_value=releases),
            patch.object(sync, "publish_succeeded") as verified,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            verified.side_effect = lambda _, tag: tag != "updater-v1.1.12"
            before = sync.select_releases()
            self.assertEqual(
                {prefix: item.version for prefix, item in before.items()},
                {"v": "1.3.12", "dcc-web-v": "0.3.9", "updater-v": "1.1.11"},
            )
            verified.side_effect = None
            verified.return_value = True
            after = sync.select_releases()
        self.assertEqual(after["updater-v"].version, "1.1.12")
        self.assertEqual(after["v"], before["v"])
        self.assertEqual(after["dcc-web-v"], before["dcc-web-v"])

    def test_successful_run_without_publish_job_does_not_count(self):
        tag = "updater-v1.1.12"
        commit = "a" * 40
        runs = {
            "workflow_runs": [
                {"head_branch": "main", "event": "pull_request", "id": 41},
                {"head_branch": "main", "event": "push", "id": 42},
            ]
        }
        with patch.object(sync, "github_json") as api:
            for conclusion, expected in (("skipped", False), ("success", True)):
                api.reset_mock()
                api.side_effect = [
                    {"sha": commit}, runs, {"jobs": [{"name": "publish", "conclusion": conclusion}]},
                ]
                with self.subTest(conclusion=conclusion):
                    self.assertEqual(sync.publish_succeeded("updater-v", tag), expected)
                    self.assertEqual(api.call_args_list[0].args[0], f"{sync.API}/commits/{tag}")
                    self.assertIn(f"head_sha={commit}&status=success", api.call_args_list[1].args[0])
                    self.assertIn("/runs/42/jobs", api.call_args_list[2].args[0])

    def test_broken_download_and_versioned_docs_are_rejected(self):
        release = sync.Release("dcc-web-v0.3.9", "0.3.9", {})
        with self.assertRaisesRegex(ValueError, "missing or invalid download"):
            release.download("DCC-Web-0.3.9-source.zip")
        files = set(sync.WEB_DOCS.values()) | {"apps/dcc-web/RELEASE_NOTES_0.3.9.md"}
        missing = "apps/dcc-web/docs/installation.pl.md"
        tree = {"truncated": False, "tree": [{"path": path, "type": "blob"} for path in files - {missing}]}
        with patch.object(sync, "github_json", return_value=tree):
            with self.assertRaisesRegex(ValueError, "installation.pl.md"):
                sync.verify_web_docs(release)

    def test_requires_both_public_image_architectures(self):
        web = sync.Release("dcc-web-v0.3.9", "0.3.9", {})
        updater = sync.Release("updater-v1.1.11", "1.1.11", {})
        with patch.object(sync, "registry_image_platforms", return_value={("linux", "amd64")}):
            with self.assertRaisesRegex(ValueError, "dcc-web:0.3.9.*linux/arm64"):
                sync.verify_images(web, updater)

    def test_only_the_managed_block_is_changed(self):
        readme = f"# Docker Control Center\n\n{sync.START}\nold\n{sync.END}\n\n## Polski\n"
        refreshed = sync.replace_block(readme, "new")
        self.assertEqual(refreshed, readme.replace("\nold\n", "\nnew\n"))
        self.assertEqual(sync.replace_block(refreshed, "new"), refreshed)
        with self.assertRaisesRegex(ValueError, "markers"):
            sync.replace_block(readme + sync.START, "new")

    def test_check_rejects_stale_links_and_write_updates_them(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sync, "select_releases", return_value={}),
            patch.object(sync, "render_block", return_value="new"),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            readme = Path(directory) / "README.md"
            original = f"{sync.START}\nold\n{sync.END}\n"
            readme.write_text(original, encoding="utf-8")
            with patch.object(sys, "argv", ["sync_readme_releases.py", "--check", "--readme", str(readme)]):
                self.assertEqual(sync.main(), 1)
            self.assertEqual(readme.read_text(encoding="utf-8"), original)
            with patch.object(sys, "argv", ["sync_readme_releases.py", "--write", "--readme", str(readme)]):
                self.assertEqual(sync.main(), 0)
            self.assertEqual(readme.read_text(encoding="utf-8"), original.replace("old", "new"))

    def test_broken_documentation_reference_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "dcc-web-install-pl"):
            sync.verify_doc_references("[Instalacja][dcc-web-install-pl]\n")


if __name__ == "__main__":
    unittest.main()
