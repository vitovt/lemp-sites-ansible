import hashlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'server-tools/lib'))
import wp_dropins as dropin

loader = importlib.machinery.SourceFileLoader('wp_update_redis', str(ROOT / 'server-tools/bin/wp-update'))
spec = importlib.util.spec_from_loader(loader.name, loader)
update = importlib.util.module_from_spec(spec)
loader.exec_module(update)
run = subprocess.run


def redis_template(version):
    name, uri = dropin.REDIS_HEADER
    return f'<?php\n/*\n * Plugin Name: {name}\n * Plugin URI: {uri}\n * Version: {version}\n */\n'.encode()


class RedisDropinTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / 'htdocs'
        self.root.mkdir()
        (self.base / 'conf').mkdir()
        (self.base / 'owner-tmp').mkdir()
        self.site = {'base': self.base, 'domain': 'redis.example',
                     'SITE_USER': pwd.getpwuid(os.getuid()).pw_name, 'PHP_VERSION': ''}
        self.old, self.new = redis_template('3.0.0'), redis_template('3.0.1')
        self.target = self.root / dropin.REDIS_DROPIN
        self.template = self.root / dropin.REDIS_TEMPLATE
        self.main = self.root / dropin.REDIS_PLUGIN
        self.template.parent.mkdir(parents=True)
        self.install('3.0.0', self.old)
        self.target.write_bytes(self.old)
        self.target.chmod(0o640)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.com')
        self.git('add', '.')
        self.git('commit', '-qm', 'Baseline')
        self.head = self.git('rev-parse', 'HEAD').stdout.strip()

    def git(self, *args, **kwargs):
        return run(['git', '-C', str(self.root), *args], check=True, text=True, capture_output=True, **kwargs)

    def install(self, version, template):
        self.template.write_bytes(template)
        self.main.write_text(f'<?php\n/*\n * Plugin Name: Redis Object Cache\n * Version: {version}\n */\n')

    def test_current_manual_update_and_audit_of_other_providers(self):
        self.install('3.0.1', self.new)
        self.target.write_bytes(self.new)
        (self.root / 'wp-content/db.php').symlink_to('plugins/query-monitor/wp-content/db.php')
        (self.root / 'wp-content/advanced-cache.php').write_text('<?php /* WP Rocket */')
        self.git('add', '--', dropin.REDIS_DROPIN)
        self.git('commit', '-qm', 'Manual Redis drop-in update')
        with patch.object(dropin, 'permissions', return_value=[]):
            lines, attention = dropin.audit(self.site, self.git)
        text = '\n'.join(lines)
        self.assertFalse(attention)
        self.assertIn('current; installed=3.0.1 template=3.0.1 git=clean', text)
        self.assertIn('Query Monitor (link path)', text)
        self.assertIn('WP Rocket (file marker)', text)
        self.assertIn('fatal-error-handler.php: missing', text)
        self.assertNotIn('After review, retry', text)

    def test_untracked_dropin_is_a_noop_when_current_and_blocks_replacement_when_outdated(self):
        self.git('rm', '--cached', '--', dropin.REDIS_DROPIN)
        self.git('commit', '-qm', 'Drop-in missing from Git baseline')
        baseline = self.git('rev-parse', 'HEAD').stdout
        for outdated in (False, True):
            with self.subTest(outdated=outdated):
                if outdated:
                    self.install('3.0.1', self.new)
                lines = []
                with patch.object(dropin, 'permissions', return_value=[]), \
                     patch.object(update, 'git', side_effect=lambda site, *args: self.git(*args)), \
                     patch.object(update, 'backup_today', side_effect=AssertionError('backup queried')), \
                     patch.object(update, 'file_state', side_effect=AssertionError('site snapshotted')), \
                     patch.object(update, 'release_manifest', side_effect=AssertionError('package downloaded')), \
                     patch.object(update, 'report', side_effect=lambda site, report: lines.extend(report)):
                    self.assertEqual(update.retry_dropin(self.site, SimpleNamespace(skip_backup_check=False)),
                                     outdated)
                report = '\n'.join(lines)
                self.assertIn('git=untracked', report)
                self.assertIn('cmp -- ', report)
                self.assertNotIn('diff HEAD', report)
                self.assertNotIn('After review, retry', report)
                if not outdated:
                    self.assertIn('current; no replacement needed', report)
                    self.assertEqual(lines[-1], 'PASS')
                self.assertFalse((self.base / 'conf/maintenance').exists())
                self.assertEqual(self.target.read_bytes(), self.old)
                self.assertEqual(self.git('rev-parse', 'HEAD').stdout, baseline)

    def test_audit_classifies_outdated_newer_missing_foreign_and_missing_template(self):
        self.install('3.0.1', self.new)
        with patch.object(dropin, 'permissions', return_value=[]):
            self.assertEqual(dropin.inspect_redis(self.site, self.git)[:4],
                             ('outdated', '3.0.0', '3.0.1', 'clean'))
            self.target.write_bytes(redis_template('3.1.0'))
            self.assertEqual(dropin.inspect_redis(self.site, self.git)[0], 'newer')
            self.target.write_bytes(b'<?php /* Another cache */')
            self.assertEqual(dropin.inspect_redis(self.site, self.git)[0], 'unrecognized signature or version')
            self.target.unlink()
            self.assertEqual(dropin.inspect_redis(self.site, self.git)[0], 'missing')
            self.target.write_bytes(self.old)
            self.template.unlink()
            self.assertEqual(dropin.inspect_redis(self.site, self.git)[0], 'template unavailable')

    def test_git_flags_and_index_changes_are_visible(self):
        self.git('update-index', '--assume-unchanged', dropin.REDIS_DROPIN)
        self.assertIn('flags', dropin.clean_baseline(self.git, self.old))
        self.target.write_bytes(self.new)
        self.assertIn('differs', dropin.clean_baseline(self.git, self.new))
        self.git('update-index', '--no-assume-unchanged', dropin.REDIS_DROPIN)
        self.git('add', '--', dropin.REDIS_DROPIN)
        self.assertIn('staged', dropin.clean_baseline(self.git, self.new))

    def test_atomic_write_rejects_symlinks_and_concurrent_changes(self):
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            dropin.atomic_write(self.root, dropin.REDIS_DROPIN, 'incorrect', self.new)
        self.assertEqual(self.target.read_bytes(), self.old)
        self.target.unlink()
        self.target.symlink_to(self.template)
        with self.assertRaises(OSError):
            dropin.atomic_write(self.root, dropin.REDIS_DROPIN, hashlib.sha256(self.old).hexdigest(), self.new)
        self.assertEqual(self.template.read_bytes(), self.old)

    def test_config_parser_runs_on_real_php_without_loading_config(self):
        if not shutil.which('php'):
            self.skipTest('PHP CLI unavailable')
        original = b"<?php\nthrow new RuntimeException('must never run');\nrequire_once ABSPATH . 'wp-settings.php';\n"

        def local(user, *args, data=None):
            return run(args, input=data, capture_output=True)

        with patch.object(dropin, 'owner_command', side_effect=local):
            changed = dropin.config_change(self.site, original)
            self.assertIn(dropin.DEFINITION + b"\n\nrequire_once", changed)
            self.assertEqual(dropin.config_change(self.site, changed), changed)
            dropin.lint(self.site, changed)
            with self.assertRaisesRegex(RuntimeError, 'manual review'):
                dropin.config_change(self.site, changed.replace(b'true', b'false'))
            with self.assertRaisesRegex(RuntimeError, 'top-level'):
                dropin.config_change(self.site, original.replace(b'require_once', b'if (false)\nrequire_once'))
            with self.assertRaisesRegex(RuntimeError, 'top-level'):
                dropin.config_change(self.site, original.replace(b'require_once', b'/*\nrequire_once') + b'*/\n')

    def test_update_transaction_with_real_git(self):
        for case in ('success', 'health', 'both-health', 'git', 'lint', 'foreign', 'untrusted'):
            with self.subTest(case=case):
                self.git('reset', '-q', '--hard', self.head)
                self.target.chmod(0o640)
                expected_original = self.old if case not in ('foreign', 'untrusted') else (
                    b'<?php /* Other cache */' if case == 'foreign' else self.old + b'// local baseline edit\n')
                if expected_original != self.old:
                    self.target.write_bytes(expected_original)
                    self.git('add', '--', dropin.REDIS_DROPIN)
                    self.git('commit', '-qm', 'Existing audited local baseline')
                old_head = self.git('rev-parse', 'HEAD').stdout.strip()
                (self.root / 'unrelated.txt').write_text('staged by operator')
                self.git('add', '--', 'unrelated.txt')
                health = []
                messages = []

                def checked_command(args, *, env=None, check=True):
                    args = list(map(str, args))
                    if 'site-fix-perms' in args[0]:
                        return SimpleNamespace(stdout='', returncode=0)
                    if 'tg-alert' in args[0]:
                        return SimpleNamespace(stdout='', returncode=0)
                    if args[0] == 'runuser':
                        args = args[4:]
                    if case == 'git' and 'update-ref' in args and len(health) == 1:
                        current = self.git('log', '-1', '--format=%s').stdout.strip()
                        if current.startswith('Update plugin:redis-cache'):
                            raise RuntimeError('simulated Git update-ref failure')
                    result = run(args, env=env, text=True, capture_output=True)
                    if check:
                        result.check_returncode()
                    return result

                def install(site, *args, **kwargs):
                    self.assertEqual(args, ('plugin', 'update', 'redis-cache'))
                    self.install('3.0.1', self.new)

                def manifest(kind, name, version):
                    data = self.old if version == '3.0.0' else self.new
                    output = {'includes/object-cache.php': hashlib.sha256(data).hexdigest()}
                    if version == '3.0.1':
                        output['redis-cache.php'] = hashlib.sha256(self.main.read_bytes().replace(b'3.0.0', b'3.0.1')).hexdigest()
                    return output

                def check(site):
                    health.append(self.target.read_bytes())
                    self.assertIn(b'3.0.1', self.main.read_bytes())
                    if (case == 'health' and len(health) == 1) or case == 'both-health':
                        raise RuntimeError('simulated HTTP failure')

                def replace(site, target, old, new, delay):
                    dropin.atomic_write(self.root, target, hashlib.sha256(old).hexdigest(), new)

                def lint(site, data):
                    if case == 'lint':
                        raise RuntimeError('simulated PHP lint failure')

                args = SimpleNamespace(scope='plugin:redis-cache', policy='latest', skip_backup_check=True,
                                       automatic=False, no_maintenance=False, allow_dirty_target=False)
                with patch.object(update, 'command', side_effect=checked_command), \
                     patch.object(update, 'inventory', return_value=[
                         ('plugin', 'redis-cache', '3.0.0', '3.0.1', ['wp-content/plugins/redis-cache'])]), \
                     patch.object(update, 'policy', return_value={}), \
                     patch.object(update, 'wp', side_effect=install), \
                     patch.object(update, 'release_manifest', side_effect=manifest), \
                     patch.object(update, 'check_health', side_effect=check), \
                     patch.object(update, 'report', side_effect=lambda _, lines: messages.extend(lines)), \
                     patch.object(dropin, 'permissions', return_value=[]), \
                     patch.object(dropin, 'opcache_delay', return_value=0), \
                     patch.object(dropin, 'lint', side_effect=lint), \
                     patch.object(dropin, 'replace', side_effect=replace), \
                     patch.object(update.subprocess, 'run', side_effect=lambda args, **kw:
                                  SimpleNamespace(returncode=0) if 'tg-alert' in str(args[0]) else run(args, **kw)):
                    self.assertEqual(update.apply(self.site, args), case != 'success')

                expected_health = ([self.new, expected_original] if case in ('health', 'both-health', 'git')
                                   else [self.new] if case == 'success' else [expected_original])
                self.assertEqual(health, expected_health)
                self.assertEqual(self.target.read_bytes(), self.new if case == 'success' else expected_original)
                self.assertEqual(self.git('diff', '--cached', '--name-only').stdout.strip(), 'unrelated.txt')
                commits = self.git('log', '--reverse', '--format=%s', f'{old_head}..HEAD').stdout.splitlines()
                self.assertEqual(commits, [] if case == 'both-health' else ['Update plugin:redis-cache 3.0.0 to 3.0.1'] +
                                 (['fix(redis): update object cache drop-in'] if case == 'success' else []))
                if case == 'git':
                    self.assertIn('is retained', '\n'.join(messages))
                self.assertFalse((self.base / 'conf/maintenance').exists())
