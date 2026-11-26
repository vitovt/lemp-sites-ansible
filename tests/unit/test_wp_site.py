import contextlib
import importlib.machinery
import importlib.util
import os
import io
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'server-tools/bin/wp-site'
sys.path.insert(0, str(ROOT / 'library'))
sys.path.insert(0, str(ROOT / 'server-tools/lib'))
loader = importlib.machinery.SourceFileLoader('wp_site_helper', str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
helper = importlib.util.module_from_spec(spec)
loader.exec_module(helper)


class HelperTests(unittest.TestCase):
    def test_dropin_warning_exits_one_without_a_generic_command_failure(self):
        with patch.object(helper, 'site', return_value={'domain': 'example.com'}), \
             patch.object(helper, 'authorized'), \
             patch('wp_dropins.audit', return_value=(['WARNING git=untracked'], True)), \
             contextlib.redirect_stdout(io.StringIO()) as output, \
             contextlib.redirect_stderr(io.StringIO()) as errors:
            status = helper.run_cli('wp-site', lambda: helper.parse(['check', 'example.com', 'drop-ins']))
        self.assertEqual(status, 1)
        self.assertIn('WARNING drop-ins audit', output.getvalue())
        self.assertEqual(errors.getvalue(), '')

    def test_general_check_colors_streamed_monitor_output(self):
        from unittest.mock import MagicMock
        output = io.StringIO()
        output.isatty = lambda: True
        monitor = MagicMock()
        monitor.stdout = iter(['PASS example permissions\n', 'FAIL example http_home\n'])
        monitor.wait.return_value = 1
        process = MagicMock()
        process.__enter__.return_value = monitor
        with patch.object(helper, 'site', return_value={'domain': 'example.com'}), \
             patch.object(helper, 'authorized'), \
             patch.object(helper.subprocess, 'Popen', return_value=process), \
             patch.object(helper.sys, 'stdout', output), \
             patch.dict(os.environ, {'TERM': 'xterm'}, clear=True):
            self.assertEqual(helper.parse(['check', 'example.com']), 1)
        self.assertIn('\033[32mPASS example permissions', output.getvalue())
        self.assertIn('\033[31mFAIL example http_home', output.getvalue())

    def test_plugin_check_passes_exact_slug_to_single_checker(self):
        site = dict(base=Path('/fixture'), SITE_USER='fixture', PHP_VERSION='8.4')
        with patch.object(helper, 'site', return_value=site), patch.object(helper, 'authorized'), \
             patch.object(helper, 'check_plugins', return_value='PASS plugin_checksums: 1 verified') as check, \
             patch.object(helper, 'mismatches') as broad, patch.object(helper.sys, 'stdout', io.StringIO()):
            self.assertEqual(helper.parse(['check', 'specific.example', 'plugins', 'demo']), 0)
        self.assertEqual(check.call_args.kwargs, {'component': 'demo', 'details': True})
        broad.assert_not_called()

    def test_git_audit_reports_tracked_ignored_and_ignored_code_without_mutation(self):
        site = dict(base=Path('/fixture'), SITE_USER='fixture', domain='specific.example')
        replies = [SimpleNamespace(returncode=0, stdout='wp-content/languages/uk.mo\0'),
                   SimpleNamespace(returncode=0, stdout='wp-config.php\0wp-content/cache/evil.php\0wp-content/uploads/photo.jpg\0')]
        with patch.object(Path, 'iterdir', return_value=[]), patch.object(helper, 'run_site', side_effect=replies) as run, \
             patch.object(helper.sys, 'stdout', io.StringIO()) as output:
            self.assertEqual(helper.git_audit(site), 1)
        self.assertIn('TRACKED_IGNORED', output.getvalue())
        self.assertIn('IGNORED_CODE', output.getvalue())
        self.assertNotIn('IGNORED_CODE \'wp-config.php', output.getvalue())
        self.assertIn('git rm --cached -- wp-content/languages/uk.mo', output.getvalue())
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all('ls-files' in call.args[2] for call in run.call_args_list))

    def test_git_audit_warns_about_legacy_files_even_when_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / 'htdocs'
            root.mkdir()
            for name in ('dump_db_changes.sh', 'mysql_options.data', 'backup.tar.bz2', 'robots.txt'):
                (root / name).touch()
            site = dict(base=base, SITE_USER='fixture', domain='specific.example')
            with patch.object(helper, 'run_site', return_value=SimpleNamespace(returncode=0, stdout='')), \
                 patch.object(helper.sys, 'stdout', io.StringIO()) as output:
                self.assertEqual(helper.git_audit(site), 0)
            self.assertEqual(output.getvalue().count('DEV_FILE_IN_WEBROOT'), 3)
            self.assertNotIn('robots.txt', output.getvalue())
            self.assertTrue((root / 'backup.tar.bz2').exists())

    def test_terminal_colors_follow_update_conventions(self):
        for prefix, color in [('FAIL', '31'), ('PASS', '32'), ('ACCEPTED', '32'),
                              ('UNAVAILABLE', '33'), ('Usage:', '1;36')]:
            output = io.StringIO()
            output.isatty = lambda: True
            with patch.dict(os.environ, {'TERM': 'xterm'}, clear=True):
                helper.print(prefix + ' example', file=output)
            self.assertEqual(output.getvalue(), f'\033[{color}m{prefix} example\033[0m\n')

    def test_plain_output_for_pipes_no_color_and_dumb_terminal(self):
        for tty, env in [(False, {'TERM': 'xterm'}),
                         (True, {'TERM': 'dumb'}),
                         (True, {'TERM': 'xterm', 'NO_COLOR': ''})]:
            output = io.StringIO()
            output.isatty = lambda: tty
            with patch.dict(os.environ, env, clear=True):
                helper.print('FAIL example', file=output)
            self.assertEqual(output.getvalue(), 'FAIL example\n')

    def test_runtime_checksum_command_uses_its_own_writable_cache(self):
        args = helper.wp_args({'base': Path('/srv/sites/one.example'), 'PHP_VERSION': '8.4'},
                              'plugin', 'verify-checksums', '--all')
        self.assertIn('HOME=/srv/sites/one.example/tmp', args)
        self.assertIn('WP_CLI_CACHE_DIR=/srv/sites/one.example/tmp/wp-cli-cache', args)
        self.assertNotIn('HOME=/srv/sites/one.example/owner-tmp', args)

    def test_sudo_policy_is_limited_to_the_callers_site(self):
        s = {'SITE_USER': 'site_one'}
        accounts = {'site_one': SimpleNamespace(pw_dir='/srv/sites/one.example', pw_uid=1001),
                    'site_two': SimpleNamespace(pw_dir='/srv/sites/two.example', pw_uid=1002),
                    'admin': SimpleNamespace(pw_dir='/home/admin', pw_uid=1000)}
        with patch.object(helper.os, 'geteuid', return_value=0), \
             patch.object(helper.pwd, 'getpwnam', side_effect=accounts.get):
            with patch.dict(helper.os.environ, {'SUDO_USER': 'site_one', 'SUDO_UID': '1001'}):
                helper.authorized(s, edit=True)
                with self.assertRaises(PermissionError):
                    helper.authorized(s, edit=False)
            with patch.dict(helper.os.environ, {'SUDO_USER': 'site_two', 'SUDO_UID': '1002'}):
                with self.assertRaises(PermissionError):
                    helper.authorized(s, edit=True)
            with patch.dict(helper.os.environ, {'SUDO_USER': 'admin', 'SUDO_UID': '1000'}):
                helper.authorized(s, edit=True)

    def test_help_and_noninteractive_menu(self):
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'server-tools/lib')}
        result = subprocess.run([sys.executable, str(SCRIPT), '--help'], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0)
        self.assertIn('jump-in example.com', result.stdout)
        result = subprocess.run([sys.executable, str(SCRIPT)], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn('interactive terminal', result.stderr)

    def test_full_hold_command_only_changes_selected_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = {'base': Path(tmp), 'SITE_USER': 'example', 'domain': 'example.com'}
            saved = []
            args = SimpleNamespace(action='hold', site='example.com', component='patched',
                                   kind='plugin', reason='Local fix', mode=None, file=None,
                                   yes=False, yaml=False)
            with patch.object(helper, 'site', return_value=s), patch.object(helper, 'authorized'), \
                 patch.object(helper, 'load', return_value=helper.load.__globals__['empty']()), \
                 patch.object(helper, 'save', side_effect=lambda base, data: saved.append(data)), \
                 patch.object(helper, 'show'):
                helper.policy_command(args)
            self.assertEqual(saved[0]['plugins']['patched']['updates'],
                             {'hold': True, 'reason': 'Local fix'})
            self.assertEqual(saved[0]['themes'], {})

    def test_allow_file_records_exact_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file = base / 'htdocs/wp-content/plugins/plug/storage/index.php'
            file.parent.mkdir(parents=True)
            file.write_text('reviewed')
            s = {'base': base, 'SITE_USER': 'example', 'domain': 'example.com'}
            args = SimpleNamespace(action='allow-file', site='example.com', component='plug',
                                   kind='plugin', reason=None, mode=None, file='storage/index.php',
                                   yes=True, yaml=False)
            saved = []
            row = {'plugin_name': 'plug', 'file': 'storage/index.php', 'message': 'File was added'}
            with patch.object(helper, 'site', return_value=s), patch.object(helper, 'authorized'), \
                 patch.object(helper, 'load', return_value=helper.load.__globals__['empty']()), \
                 patch.object(helper, 'save', side_effect=lambda root, data: saved.append(data)), \
                 patch.object(helper, 'mismatches', return_value=([row], None)), \
                 patch.object(helper, 'show'):
                helper.policy_command(args)
            exception = saved[0]['plugins']['plug']['checksums']['exceptions']['storage/index.php']
            self.assertEqual(exception['state'], 'added')
            self.assertEqual(exception['sha256'], helper.plugin_file(base, 'plug', 'storage/index.php')[0])

    def test_remove_last_exception_clears_default_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = {'base': Path(tmp), 'SITE_USER': 'example', 'domain': 'example.com'}
            data = {'version': 1, 'plugins': {'plug': {'checksums': {'mode': 'wordpress_org',
                    'exceptions': {'extra.php': {'state': 'deleted'}}}}}, 'themes': {}}
            args = SimpleNamespace(action='remove-file', site='example.com', component='plug',
                                   kind='plugin', reason=None, mode=None, file='extra.php',
                                   yes=False, yaml=False)
            saved = []
            with patch.object(helper, 'site', return_value=s), patch.object(helper, 'authorized'), \
                 patch.object(helper, 'load', return_value=data), \
                 patch.object(helper, 'save', side_effect=lambda base, value: saved.append(value)), \
                 patch.object(helper, 'show'):
                helper.policy_command(args)
            self.assertEqual(saved[0]['plugins'], {})

    def test_partial_hold_prompts_only_for_missing_component_and_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = {'base': Path(tmp), 'SITE_USER': 'example', 'domain': 'example.com'}
            args = SimpleNamespace(action='hold', site='example.com', component=None,
                                   kind='plugin', reason=None, mode=None, file=None,
                                   yes=False, yaml=False)
            saved = []
            with patch.object(helper, 'site', return_value=s), patch.object(helper, 'authorized'), \
                 patch.object(helper, 'load', return_value={'version': 1, 'plugins': {}, 'themes': {}}), \
                 patch.object(helper, 'save', side_effect=lambda base, value: saved.append(value)), \
                 patch.object(helper, 'show'), patch.object(helper, 'ask', side_effect=['patched', 'Local fix']) as ask:
                helper.policy_command(args)
            self.assertEqual(ask.call_count, 2)
            self.assertEqual(saved[0]['plugins']['patched']['updates']['reason'], 'Local fix')

    def test_policy_menu_asks_for_action_then_its_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = {'base': Path(tmp), 'SITE_USER': 'example', 'domain': 'example.com'}
            args = SimpleNamespace(action=None, site='example.com', component=None,
                                   kind='plugin', reason=None, mode=None, file=None,
                                   yes=False, yaml=False)
            saved = []
            with patch.object(helper, 'site', return_value=s), patch.object(helper, 'authorized'), \
                 patch.object(helper, 'load', return_value={'version': 1, 'plugins': {}, 'themes': {}}), \
                 patch.object(helper, 'save', side_effect=lambda base, value: saved.append(value)), \
                 patch.object(helper, 'show'), \
                 patch.object(helper, 'ask', side_effect=['hold', 'patched', 'Local fix']) as ask:
                helper.policy_command(args)
            self.assertEqual(ask.call_count, 3)
            self.assertEqual(saved[0]['plugins']['patched']['updates']['reason'], 'Local fix')


if __name__ == '__main__':
    unittest.main()
