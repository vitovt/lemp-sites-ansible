"""Snapshot Gitlinks with real Git and keep out-of-scope changes detectable."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
loader = importlib.machinery.SourceFileLoader('fingerprint_updater', str(ROOT / 'server-tools/bin/wp-update'))
updater = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(updater)


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'htdocs'
        self.root.mkdir()
        self.site = {'base': self.base}
        self.git('init', '-q')
        stub = patch.object(updater, 'git', side_effect=lambda s, *args, **kwargs: self.git(*args))
        stub.start()
        self.addCleanup(stub.stop)
        self.path = 'wp-content/plugins/pixel/vendor/wp-async-task'
        self.tree = self.root / self.path
        self.tree.mkdir(parents=True)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True, text=True)

    def gitlink(self):
        self.git('update-index', '--add', '--cacheinfo', '160000,' + '1' * 40 + ',' + self.path)

    def test_gitlink_repeats_and_detects_content_add_remove_mode_and_link_changes(self):
        self.gitlink()
        file = self.tree / 'task.php'
        file.write_text('original')
        first = updater.file_state(self.site)
        self.assertEqual(first, updater.file_state(self.site))
        for operation in ('edit', 'add', 'remove', 'mode', 'link'):
            with self.subTest(operation=operation):
                file.write_text('original')
                file.chmod(0o644)
                extra = self.tree / 'extra.php'
                extra.unlink(missing_ok=True)
                before = updater.file_state(self.site)
                if operation == 'edit':
                    file.write_text('changed')
                elif operation == 'add':
                    extra.write_text('added')
                elif operation == 'remove':
                    file.unlink()
                elif operation == 'mode':
                    file.chmod(0o755)
                else:
                    file.unlink()
                    file.symlink_to('/etc/passwd')
                changed = updater.changed_paths(before, updater.file_state(self.site))
                self.assertEqual(changed, [self.path])
                self.assertFalse(updater.in_scope(self.path, ['wp-admin', 'wp-includes']))
                file.unlink(missing_ok=True)

    def test_nested_git_metadata_is_not_read(self):
        self.gitlink()
        metadata = self.tree / '.git'
        metadata.mkdir()
        os.mkfifo(metadata / 'never-read')
        first = updater.file_state(self.site)
        (metadata / 'HEAD').write_text('metadata change')
        self.assertEqual(first, updater.file_state(self.site))

    def test_index_gitlink_change_is_still_detected(self):
        self.gitlink()
        first = updater.file_state(self.site)
        self.git('update-index', '--cacheinfo', '160000,' + '2' * 40 + ',' + self.path)
        self.assertEqual(updater.changed_paths(first, updater.file_state(self.site)), [self.path])

    def test_tracked_file_replaced_by_directory(self):
        file = self.root / 'old-file'
        file.write_text('original')
        self.git('add', 'old-file')
        first = updater.file_state(self.site)
        file.unlink()
        file.mkdir()
        (file / 'new-file').write_text('replacement')
        self.assertIn('old-file', updater.changed_paths(first, updater.file_state(self.site)))

    def test_unsupported_type_reports_exact_nested_path(self):
        self.gitlink()
        os.mkfifo(self.tree / 'fifo')
        with self.assertRaisesRegex(RuntimeError, self.path + '/fifo'):
            updater.file_state(self.site)

    def test_directory_symlink_is_not_followed(self):
        self.gitlink()
        (self.tree / 'external').symlink_to(self.base, target_is_directory=True)
        first = updater.file_state(self.site)
        (self.base / 'outside').write_text('not in worktree')
        self.assertEqual(first, updater.file_state(self.site))

    def test_parent_symlink_is_rejected_with_path(self):
        (self.root / 'linked').symlink_to(self.tree, target_is_directory=True)
        (self.tree / 'task.php').write_text('original')
        with self.assertRaisesRegex(RuntimeError, 'linked/task.php'):
            updater.fingerprint(self.root, 'linked/task.php')
