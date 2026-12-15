import json
from pathlib import Path
import re
import unittest

from dcc_catalog import catalog_application_key, catalog_image_is_older, parse_access_details, redact_log_access_details, validate_catalog_uniqueness


class CatalogIdentityTests(unittest.TestCase):
    def test_access_details_preserve_quoted_values_and_ignore_metadata(self):
        structured = json.dumps({
            'password_hash': 'ignored-hash',
            'token_type': 'Bearer',
            'credentials': [{'userName': 'fixture user', 'initialAdminPassword': ' [Czy to "hasło"?]; '}],
            'message': json.dumps({'apiKey': 'fixture-key==', 'password': '[REDACTED]'}),
        })
        log = ('2026-11-25T14:55:00.123Z INFO ' + structured
               + '\nPGPASSWORD => fixture-db-pass!\n'
                 'A temporary password is provided for this session: fixture-once!\n'
                 '{"password": false}\n')
        self.assertEqual(parse_access_details(log, lang='PL'), [
            ('Login', 'fixture user'),
            ('Hasło', ' [Czy to "hasło"?]; '),
            ('Klucz API', 'fixture-key=='),
            ('Hasło', 'fixture-db-pass!'),
            ('Hasło', 'fixture-once!'),
        ])
        masked = redact_log_access_details(log)
        self.assertIn('ignored-hash', masked)
        self.assertIn('Bearer', masked)
        self.assertNotIn('fixture-db-pass!', masked)
        self.assertNotIn('fixture-once!', masked)
        self.assertNotIn('fixture-key==', masked)
        self.assertNotIn('Czy to', masked)

    def test_published_catalog_defines_each_application_once(self):
        apps = json.loads((Path(__file__).resolve().parents[1] / 'dcc-catalog.json').read_text(encoding='utf-8'))['apps']
        validate_catalog_uniqueness(apps)
        for name in ('DCC Web', 'DCC Container Updater'):
            self.assertEqual(sum(app['name'] == name for app in apps), 1)

    def test_new_version_is_not_a_new_application_or_category_entry(self):
        one = dict(name='DCC Web', image='ghcr.io/hattimon/dcc-web:0.1.1', category='WWW')
        two = dict(one, image='ghcr.io/hattimon/dcc-web:0.1.3', category='DCC')
        with self.assertRaisesRegex(ValueError, 'Duplicate catalog application'):
            validate_catalog_uniqueness([one, two])
        self.assertEqual(catalog_application_key(one['name'], one['image']),
                         catalog_application_key(two['name'], two['image'], 'dcc-web'))

    def test_version_order_is_numeric_and_ignores_registry_port(self):
        repo = 'registry.example:5000/team/app:'
        self.assertTrue(catalog_image_is_older(repo + '1.9', repo + 'v1.10.0'))
        self.assertFalse(catalog_image_is_older(repo + '1.10.0', repo + '1.9'))
        self.assertFalse(catalog_image_is_older(repo + '1.10', repo + '1.10.0'))
        for tag in ('latest', 'stable', '1.11-rc.1', '1.10@sha256:abc'):
            self.assertFalse(catalog_image_is_older(repo + tag, repo + '1.10.0'))
        self.assertFalse(catalog_image_is_older('other/app:1', repo + '2'))

    def test_explicit_variants_and_unrelated_repositories_are_preserved(self):
        apps = [dict(name='App', image='example/app:1', default_name='app-v1'),
                dict(name='App', image='example/app:2', default_name='app'),
                dict(name='App', image='other/app:1', default_name='app')]
        validate_catalog_uniqueness(apps)

    def test_first_party_catalog_entries_have_consistent_release_image_and_links(self):
        apps = json.loads((Path(__file__).resolve().parents[1] / 'dcc-catalog.json').read_text(encoding='utf-8'))['apps']
        checked = 0
        for app in apps:
            image = str(app.get('image') or '')
            if str(app.get('upstream_repo') or '').lower() != 'hattimon/dcc' or not image.lower().startswith('ghcr.io/hattimon/'):
                continue
            pattern = str(app.get('release_tag_pattern') or '')
            if not pattern:
                continue
            checked += 1
            release = str(app.get('latest_release') or '')
            self.assertRegex(release, f'^(?:{pattern})$', f"{app['name']} latest_release does not match release_tag_pattern")
            self.assertEqual(
                app.get('latest_release_url'),
                f'https://github.com/hattimon/DCC/releases/tag/{release}',
                f"{app['name']} latest_release_url must match latest_release",
            )
            strategy = str(app.get('image_tag_from_release') or '')
            if strategy.startswith('strip-prefix:'):
                prefix = strategy.split(':', 1)[1]
                self.assertTrue(release.startswith(prefix), f"{app['name']} release {release} missing prefix {prefix}")
                expected_tag = release[len(prefix):]
                self.assertEqual(image.rsplit(':', 1)[1], expected_tag, f"{app['name']} image tag drifted from latest_release")
            for url_key in ('source_url', 'docs_url', 'homepage_url'):
                url = str(app.get(url_key) or '')
                match = re.search(r'/tree/([^/]+)/', url)
                if match and match.group(1) != 'main':
                    self.assertEqual(match.group(1), release, f"{app['name']} {url_key} tag drifted from latest_release")
        self.assertGreaterEqual(checked, 2)


if __name__ == '__main__':
    unittest.main()
