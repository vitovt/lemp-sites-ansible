"""Inspect WordPress drop-ins and replace managed files as the site owner."""
import hashlib
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import stat
import subprocess
import sys
import time
from contextlib import contextmanager

REDIS_PLUGIN = 'wp-content/plugins/redis-cache/redis-cache.php'
REDIS_TEMPLATE = 'wp-content/plugins/redis-cache/includes/object-cache.php'
REDIS_DROPIN = 'wp-content/object-cache.php'
REDIS_HEADER = ('Redis Object Cache Drop-In', 'https://wordpress.org/plugins/redis-cache/')
DROPINS = ('advanced-cache.php', 'db.php', 'db-error.php', 'install.php', 'maintenance.php',
           'object-cache.php', 'php-error.php', 'fatal-error-handler.php', 'sunrise.php',
           'blog-deleted.php', 'blog-inactive.php', 'blog-suspended.php')
CONFIG = 'wp-config.php'
CONSTANT = b'WP_REDIS_DISABLE_DROPIN_AUTOUPDATE'
DEFINITION = b"define( 'WP_REDIS_DISABLE_DROPIN_AUTOUPDATE', true );"
BOOTSTRAP = re.compile(rb'^[ \t]*require_once[ \t]+ABSPATH[ \t]*\.[ \t]*[\'"]wp-settings\.php[\'"][ \t]*;[ \t]*\r?$', re.M)


@contextmanager
def parent(root, path):
    parts = Path(path).parts
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def read_regular_at(directory, name, limit=-1):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError('Expected a regular file with a single link')
        return stream.read(limit), info


def read_file(root, path, limit=-1):
    with parent(root, path) as (directory, name):
        return read_regular_at(directory, name, limit)


def headers(data):
    def value(field):
        matches = re.findall(rb'^[ \t/*#@]*' + field + rb':[ \t]*([^\r\n]*)', data[:8192], re.M | re.I)
        return matches[0].decode('utf-8', errors='replace').strip() if len(matches) == 1 else ''
    return value(b'Plugin Name'), value(b'Plugin URI'), value(b'Version')


def version_number(version):
    return tuple(map(int, version.split('.'))) if re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,6}){2}', version) else None


def redis_version(data):
    name, uri, version = headers(data)
    if (name, uri) == REDIS_HEADER and version_number(version):
        return version
    return None


def git_blob(data, object_id):
    algorithm = {40: 'sha1', 64: 'sha256'}.get(len(object_id))
    return hashlib.new(algorithm, b'blob %d\0' % len(data) + data).hexdigest() if algorithm else None


def clean_baseline(git, data):
    """Check the index and raw bytes even when Git status suppresses local edits."""
    head = git('ls-tree', 'HEAD', '--', REDIS_DROPIN).stdout.strip()
    index = git('ls-files', '--stage', '--', REDIS_DROPIN).stdout.strip()
    match = re.fullmatch(r'100644 blob ([0-9a-f]+)\t' + re.escape(REDIS_DROPIN), head)
    if not head and not index:
        return 'untracked'
    if not match or index != f'100644 {match[1]} 0\t{REDIS_DROPIN}':
        return 'staged changes or unsupported Git entry'
    if git_blob(data, match[1]) != match[1]:
        return 'worktree differs from HEAD'
    flags = git('ls-files', '-v', '--', REDIS_DROPIN).stdout.strip()
    if flags != 'H ' + REDIS_DROPIN:
        return 'Git index flags require review'
    return 'clean'


def owner_command(user, *args, data=None):
    return subprocess.run(['runuser', '-u', user, '--', 'env', '-i',
                           'PATH=/usr/bin:/bin', *map(str, args)],
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, umask=0o027)


def permissions(s, path, info=None):
    root = s['base'] / 'htdocs'
    owner = pwd.getpwnam(s['SITE_USER'])
    runtime = owner.pw_name + '-php'
    problems = []
    if info is not None:
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (owner.pw_uid, owner.pw_gid, 0o640):
            problems.append('expected owner and group SITE_USER, mode 0640')
        read = owner_command(runtime, '/usr/bin/test', '-r', root / path)
        if read.returncode or read.stderr:
            problems.append('PHP-FPM read access could not be confirmed')
    targets = [root, (root / path).parent, root / path]
    for target in dict.fromkeys(targets):
        write = owner_command(runtime, '/usr/bin/test', '-w', target)
        if write.returncode != 1 or write.stderr:
            problems.append(f'PHP-FPM write protection could not be confirmed for {target.name}')
    return problems


def lint(s, data):
    result = owner_command(s['SITE_USER'], 'php' + s['PHP_VERSION'], '-n', '-l', data=data)
    if result.returncode:
        raise RuntimeError('Site PHP syntax check failed')


def opcache_delay(s):
    fpm = '/usr/sbin/php-fpm' + s['PHP_VERSION']
    result = owner_command(s['SITE_USER'], fpm, '-i')
    if result.returncode:
        raise RuntimeError('Could not read the site PHP-FPM OPcache settings')
    settings = dict(re.findall(rb'^opcache\.(enable|validate_timestamps|revalidate_freq) => ([^ ]+) =>',
                               result.stdout, re.M))
    if settings.get(b'enable', b'Off') == b'Off':
        return 0
    if settings.get(b'validate_timestamps') != b'On':
        raise RuntimeError('PHP-FPM OPcache timestamp validation must be enabled for a verified file replacement')
    interval = settings.get(b'revalidate_freq', b'')
    if not interval.isdigit():
        raise RuntimeError('Could not determine PHP-FPM OPcache revalidation interval')
    return int(interval) + 1


def replace(s, path, original, replacement, delay):
    # Run the filesystem mutation with the site's UID/GID. The owner-side
    # script compares the original hash through the pinned parent descriptor.
    result = owner_command(s['SITE_USER'], '/usr/bin/python3', '-I', Path(__file__).resolve(),
                           s['base'] / 'htdocs', path, hashlib.sha256(original).hexdigest(), data=replacement)
    if result.returncode:
        raise RuntimeError(f'Atomic replacement of {path} failed; check file type, access and concurrent edits')
    # The first health request must not hit the previous cached PHP bytecode.
    if delay:
        time.sleep(delay)


def atomic_write(root, path, expected, data):
    with parent(root, path) as (directory, name):
        def confirm():
            original, info = read_regular_at(directory, name)
            if ((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.geteuid(), os.getegid(), 0o640)
                    or hashlib.sha256(original).hexdigest() != expected):
                raise RuntimeError('The existing file changed or has unexpected permissions')
            return info.st_mtime_ns

        confirm()
        temporary = '.wp-managed-' + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fchown(stream.fileno(), -1, os.getegid())
                os.fchmod(stream.fileno(), 0o640)
                # PHP's timestamp comparison has second granularity.
                previous = confirm() // 1_000_000_000
                if os.fstat(stream.fileno()).st_mtime_ns // 1_000_000_000 == previous:
                    now = time.time_ns()
                    os.utime(stream.fileno(), ns=(now, (previous - 1) * 1_000_000_000))
                os.fsync(stream.fileno())
            confirm()
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def git_hints(s, git_state):
    prefix = ['wp-site', 'git', s['domain']]
    paths = [REDIS_DROPIN, REDIS_TEMPLATE]
    lines = ['HINT ' + shlex.join([*prefix, 'status', '--short', '--', *paths])]
    if git_state == 'untracked':
        root = s['base'] / 'htdocs'
        lines.extend([
            'HINT Compare the untracked file with the installed template: ' +
            shlex.join(['cmp', '--', *(str(root / path) for path in paths)]),
            'HINT Verify the plugin against WordPress.org: ' +
            shlex.join(['wp-site', 'check', s['domain'], 'plugins', 'redis-cache']),
            'HINT Before future managed replacement, review the existing drop-in against its official release and commit only the reviewed file to Git.',
        ])
    else:
        lines.append('HINT ' + shlex.join([*prefix, '--no-pager', 'diff', 'HEAD', '--', *paths]))
    return lines


def audit_hint(domain):
    return 'HINT ' + shlex.join(['wp-site', 'check', domain, 'drop-ins'])


def retry_hint(domain):
    return 'HINT After review, retry: ' + shlex.join(['wp-update', 'drop-in', domain, 'object-cache.php'])


def inspect_redis(s, git):
    root = s['base'] / 'htdocs'
    try:
        template, _ = read_file(root, REDIS_TEMPLATE)
        available = redis_version(template)
        template_issue = None if available else 'unrecognized Redis template header'
    except FileNotFoundError:
        template, available, template_issue = None, None, 'template missing'
    except (OSError, RuntimeError):
        template, available, template_issue = None, None, 'template is not a readable regular file'
    try:
        data, info = read_file(root, REDIS_DROPIN)
    except FileNotFoundError:
        return 'missing', None, available, None, template_issue, [], None, template
    except (OSError, RuntimeError):
        return 'unsupported file type', None, available, None, template_issue, [], None, template
    git_state = clean_baseline(git, data)
    problems = permissions(s, REDIS_DROPIN, info)
    installed = redis_version(data)
    if not installed:
        state = 'unrecognized signature or version'
    elif template_issue:
        state = 'template unavailable'
    elif version_number(installed) < version_number(available):
        state = 'outdated'
    elif installed != available:
        state = 'newer'
    elif data == template:
        state = 'current'
    else:
        state = 'current version, contents differ from template'
    return state, installed, available, git_state, template_issue, problems, data, template


def audit(s, git):
    root = s['base'] / 'htdocs'
    state, installed, available, git_state, issue, problems, _, _ = inspect_redis(s, git)
    attention = (state not in ('missing', 'current', 'newer') or
                 git_state not in (None, 'clean') or bool(problems) or
                 bool(issue and (issue != 'template missing' or (root / REDIS_PLUGIN).exists())))
    lines = [f'{"WARNING" if attention else "INFO"} {REDIS_DROPIN}: {state}; '
             f'installed={installed or "-"} template={available or "-"} git={git_state or "-"}']
    if git_state is not None and not problems:
        lines.append('INFO Redis drop-in permissions: SITE_USER ownership, 0640, PHP-FPM read access and no write access')
    if issue:
        lines.append('INFO ' + issue)
    for problem in problems:
        lines.append('WARNING ' + problem)
    for path in (REDIS_DROPIN, REDIS_TEMPLATE):
        absolute = root / path
        lines.append('HINT ' + shlex.join(['stat', '-c', '%F %a %U:%G %N', '--', str(absolute)]))
    lines.append('HINT ' + shlex.join(['grep', '-m', '3', '-E', 'Plugin Name:|Plugin URI:|Version:',
                                      str(root / REDIS_DROPIN), str(root / REDIS_TEMPLATE)]))
    lines.extend(git_hints(s, git_state))
    if state == 'outdated' and git_state == 'clean' and not problems:
        lines.append('INFO A replacement requires the existing bytes to match the official release for their version')
        lines.append(retry_hint(s['domain']))
    for name in DROPINS:
        if name == 'object-cache.php':
            continue
        path = 'wp-content/' + name
        try:
            with parent(root, path) as (directory, basename):
                info = os.stat(basename, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    target = os.readlink(basename, dir_fd=directory)
                    normalized = Path(os.path.normpath(os.path.join(root / 'wp-content', target)))
                    link_provider = ('Query Monitor (link path)' if normalized ==
                                     root / 'wp-content/plugins/query-monitor/wp-content/db.php' else 'unknown')
                    detail = f'symlink -> {target!r}; provider={link_provider}'
                    if link_provider != 'unknown':
                        try:
                            with parent(root, normalized.relative_to(root)) as (target_dir, target_name):
                                target_info = os.stat(target_name, dir_fd=target_dir, follow_symlinks=False)
                            detail += '; target is a regular file' if stat.S_ISREG(target_info.st_mode) else '; target has unsupported type'
                        except OSError:
                            detail += '; target missing or unreadable'
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    data, _ = read_regular_at(directory, basename, 8192)
                    provider, uri, version = headers(data)
                    if name == 'advanced-cache.php' and re.search(rb'WP Rocket|wp-rocket-config', data, re.I):
                        provider = 'WP Rocket (file marker)'
                    detail = f'regular file; provider={(provider or uri or "unknown")[:160]!r}; version={version[:48]!r}'
                else:
                    detail = 'unsupported file type or multiple hard links'
        except FileNotFoundError:
            detail = 'missing'
        except (OSError, RuntimeError):
            detail = 'could not inspect safely'
        lines.append(f'INFO {path}: {detail}')
    return lines, attention


def config_change(s, original):
    # Confirm the anchors are PHP tokens. Matching text inside comments or
    # strings is insufficient for a secrets-bearing configuration file.
    parser = r'''if (!function_exists('token_get_all')) exit(73);
        $offset=0; $depth=0; $previous=null;
        foreach(token_get_all(stream_get_contents(STDIN)) as $t) {
            $id=is_array($t)?$t[0]:$t;
            if($depth===0 && in_array($previous, [T_OPEN_TAG, ";", "}"], true)
                && ($id===T_REQUIRE_ONCE || ($id===T_STRING && strtolower($t[1])==="define"))) {
                echo $offset, "\n";
            }
            if(in_array($id, ["{", T_CURLY_OPEN, T_DOLLAR_OPEN_CURLY_BRACES], true)) $depth++;
            if($id==="}") $depth--;
            if(!in_array($id, [T_WHITESPACE, T_COMMENT, T_DOC_COMMENT], true)) $previous=$id;
            $offset+=strlen(is_array($t)?$t[1]:$t);
        }'''
    php = 'php' + s['PHP_VERSION']
    result = owner_command(s['SITE_USER'], php, '-n', '-r', parser, data=original)
    if result.returncode == 73:
        result = owner_command(s['SITE_USER'], php, '-n', '-d', 'extension=tokenizer',
                               '-r', parser, data=original)
    offsets = result.stdout.splitlines()
    if result.returncode or any(not offset.isdigit() for offset in offsets):
        raise RuntimeError('Could not inspect wp-config.php with site PHP tokenizer')
    offsets = {int(offset) for offset in offsets}
    anchors = list(BOOTSTRAP.finditer(original))
    if len(anchors) != 1 or original.index(b'require_once', anchors[0].start()) not in offsets:
        raise RuntimeError('Expected one top-level wp-settings.php require_once in wp-config.php')
    anchor = anchors[0].start()
    if CONSTANT in original:
        true_setting = re.compile(rb'^[ \t]*(define)\s*\(\s*[\'"]' + CONSTANT +
                                  rb'[\'"]\s*,\s*true\s*\)\s*;', re.M | re.I)
        entries = list(true_setting.finditer(original, 0, anchor))
        if original.count(CONSTANT) == 1 and len(entries) == 1 and entries[0].start(1) in offsets:
            return original
        raise RuntimeError('Existing Redis auto-update setting requires manual review')
    newline = b'\r\n' if b'\r\n' in original else b'\n'
    return original[:anchor] + DEFINITION + newline + newline + original[anchor:]


if __name__ == '__main__':
    root, path, expected = sys.argv[1:]
    if path not in (REDIS_DROPIN, CONFIG):
        sys.exit('Unsupported managed path')
    atomic_write(Path(root), path, expected, sys.stdin.buffer.read())
