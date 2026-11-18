"""Adopt only exact installed releases, with no intermediate baseline commit."""
import hashlib
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
loader = importlib.machinery.SourceFileLoader('adopt_updater', str(ROOT / 'server-tools/bin/wp-update'))
u = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(u)


class AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'htdocs'
        self.kind = getattr(self, 'kind', 'plugin')
        self.target = self.root / f'wp-content/{self.kind}s/demo'
        self.target.mkdir(parents=True)
        for name in ('conf', 'owner-tmp'):
            (self.base / name).mkdir()
        self.site = dict(base=self.base, domain='specific.example', SITE_USER=pwd.getpwuid(os.getuid()).pw_name)
        self.file = self.target / 'demo.php'
        self.file.write_text('old')
        (self.root / 'outside').write_text('baseline')
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline')
        self.head = self.git('rev-parse', 'HEAD')
        (self.target / 'languages').mkdir()
        self.language = self.target / 'languages/demo.php'
        self.language.write_text('old language')
        self.expected = {'demo.php': self.sha('old'), 'languages/demo.php': self.sha('old language')}
        (self.root / 'outside').write_text('staged unrelated patch')
        self.git('add', 'outside')
        self.index = self.git('ls-files', '--stage', 'outside')
        self.current = '1.0'
        self.installs = []

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], text=True, capture_output=True, check=True).stdout

    @staticmethod
    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()

    def apply(self, *, health='200', source_unavailable=False, mutate_before_install=None, outside_change=False, bad_destination=False):
        args = SimpleNamespace(action='apply', scope=f'{self.kind}:demo', policy='latest', automatic=False,
            no_maintenance=False, skip_backup_check=False, allow_dirty_target=False, allow_untracked_release_files=True)
        actual = u.command
        actual_run = subprocess.run
        def run(argv, **kwargs):
            if argv[0] == '/usr/local/sbin/tg-alert':
                return SimpleNamespace(returncode=0)
            return actual_run(argv, **kwargs)
        def command(argv, **kwargs):
            if argv[0] == 'runuser':
                return actual(argv[4:], **kwargs)
            if argv[0] == 'curl':
                return SimpleNamespace(stdout=health)
            if str(argv[0]).endswith('/site-fix-perms'):
                return SimpleNamespace(stdout='')
            return actual(argv, **kwargs)
        def wp(s, *argv, **kwargs):
            if argv[:2] == (self.kind, 'install'):
                self.installs.append(argv)
                self.file.write_text('new')
                self.language.write_text('new language')
                self.current = '2.0'
                if outside_change:
                    (self.root / 'outside').write_text('unexpected second edit')
                if bad_destination:
                    (self.target / 'unexpected.php').write_text('extra')
            return SimpleNamespace(returncode=0, stdout='active' if '--field=status' in argv else self.current)
        def manifest(kind, name, version):
            if version == '1.0':
                if source_unavailable:
                    raise RuntimeError('Trusted source package unavailable')
                return self.expected
            return {'demo.php': self.sha('new'), 'languages/demo.php': self.sha('new language')}
        def archive(*args):
            if mutate_before_install:
                mutate_before_install()
            return '/private/original.tar'
        with patch.object(u, 'command', side_effect=command), patch.object(u, 'wp', side_effect=wp), \
             patch.object(u, 'backup_today', return_value=('snapshot', 'today')), \
             patch.object(u, 'policy', return_value={}), \
             patch.object(u, 'inventory', return_value=[(self.kind, 'demo', '1.0', '2.0', [f'wp-content/{self.kind}s/demo'])]), \
             patch.object(u, 'release_manifest', side_effect=manifest), \
             patch.object(u, 'preserve_target', side_effect=archive) as saved, \
             patch.object(u, 'report') as report, patch.object(u.subprocess, 'run', side_effect=run):
            failed = u.apply(self.site, args)
        self.assertFalse((self.base / 'conf/maintenance').exists())
        self.assertEqual(self.git('ls-files', '--stage', 'outside'), self.index)
        return failed, '\n'.join(report.call_args.args[1]), saved.call_count

    def test_verified_untracked_files_produce_one_final_commit(self):
        with patch.object(u, 'git', side_effect=lambda s, *args: SimpleNamespace(stdout=self.git(*args))):
            details = '\n'.join(u.dirty_details(self.site, self.kind, 'demo'))
        self.assertIn('untracked=1', details)
        self.assertIn('languages/demo.php', details)
        failed, report, saved = self.apply()
        self.assertFalse(failed, report)
        self.assertEqual(saved, 1)
        self.assertEqual(self.git('rev-list', '--count', self.head.strip() + '..HEAD').strip(), '1')
        self.assertEqual(set(self.git('show', '--format=', '--name-only', 'HEAD').splitlines()),
                         {f'wp-content/{self.kind}s/demo/demo.php', f'wp-content/{self.kind}s/demo/languages/demo.php'})
        self.assertIn(f'VERIFIED {self.kind}:demo', report)
        self.assertEqual(self.current, '2.0')

    def test_theme_uses_the_same_verified_adoption_flow(self):
        fixture = AdoptionTests('test_verified_untracked_files_produce_one_final_commit')
        fixture.kind = 'theme'
        fixture.setUp()
        try:
            fixture.test_verified_untracked_files_produce_one_final_commit()
        finally:
            fixture.doCleanups()

    def test_untrusted_source_states_never_install_or_commit(self):
        cases = ['modified', 'missing', 'staged', 'extra', 'symlink', 'gitlink', 'unavailable', 'untracked-mismatch', 'staged-reverted']
        # Each subcase needs an independent real Git repository.
        for case in cases:
            with self.subTest(case=case):
                fixture = AdoptionTests('test_verified_untracked_files_produce_one_final_commit')
                fixture.setUp()
                try:
                    if case == 'staged-reverted':
                        fixture.file.write_text('staged patch')
                        fixture.git('add', 'wp-content/plugins/demo/demo.php')
                        fixture.file.write_text('old')
                    elif case == 'untracked-mismatch':
                        fixture.language.write_text('unexpected code')
                    elif case == 'modified':
                        fixture.file.write_text('local patch')
                    elif case == 'missing':
                        fixture.file.unlink()
                    elif case == 'staged':
                        fixture.git('add', 'wp-content/plugins/demo/languages')
                    elif case == 'extra':
                        (fixture.target / 'extra.php').write_text('unknown')
                    elif case == 'symlink':
                        (fixture.target / 'link').symlink_to('/etc/passwd')
                    elif case == 'gitlink':
                        fixture.git('update-index', '--add', '--cacheinfo', '160000,' + '1' * 40 + ',wp-content/plugins/demo/vendor')
                    failed, report, saved = fixture.apply(source_unavailable=case == 'unavailable')
                    self.assertTrue(failed, report)
                    self.assertFalse(fixture.installs)
                    self.assertEqual(saved, 0)
                    self.assertEqual(fixture.git('rev-parse', 'HEAD'), fixture.head)
                finally:
                    fixture.doCleanups()

    def test_source_change_during_archive_is_detected_before_install(self):
        failed, report, _ = self.apply(mutate_before_install=lambda: self.language.write_text('changed during archive'))
        self.assertTrue(failed)
        self.assertIn('content mismatch', report)
        self.assertFalse(self.installs)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.head)

    def test_health_failure_keeps_archive_without_baseline_commit(self):
        failed, report, saved = self.apply(health='503')
        self.assertTrue(failed)
        self.assertEqual(saved, 1)
        self.assertEqual(self.current, '2.0')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.head)
        self.assertIn('version after failure: 2.0', report)
        self.assertIn('No baseline commit was created', report)

    def test_destination_and_scope_failures_do_not_commit(self):
        for option in ('outside_change', 'bad_destination'):
            with self.subTest(option=option):
                fixture = AdoptionTests('test_verified_untracked_files_produce_one_final_commit')
                fixture.setUp()
                try:
                    failed, report, saved = fixture.apply(**{option: True})
                    self.assertTrue(failed, report)
                    self.assertEqual(saved, 1)
                    self.assertEqual(fixture.git('rev-parse', 'HEAD'), fixture.head)
                    self.assertIn('scope-check' if option == 'outside_change' else 'verify-package', report)
                finally:
                    fixture.doCleanups()

    def test_flag_rejects_automatic_bulk_core_and_combined_bypass(self):
        for args in [ ['run', '--automatic', '--all-sites'],
                      ['apply', 'specific.example', '--scope', 'core', '--policy', 'latest'],
                      ['apply', 'specific.example', '--scope', 'plugins', '--policy', 'latest'],
                      ['reinstall', 'specific.example', '--scope', 'plugin:demo'],
                      ['apply', 'specific.example', '--scope', 'plugin:demo', '--allow-dirty-target'] ]:
            with self.subTest(args=args), patch.object(sys, 'stderr', io.StringIO()):
                with self.assertRaises(SystemExit):
                    u.main([*args, '--allow-untracked-release-files'])
