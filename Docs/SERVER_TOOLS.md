# Deliver Server Tools

Add a command to `server-tools/bin/`. Add its libraries or shell profiles to
`server-tools/lib/`. Commit the files. Run the full server playbook:

```sh
scripts/lemp my-server site
```

The `server_tools` role runs before roles that use these tools. It copies new
files and updates changed files. It does not delete files or command links when
you remove their source files from Git. Remove obsolete server files manually
when needed. Renaming a command leaves the previous command on the server.

| Repository | Server | Permissions |
| --- | --- | --- |
| `server-tools/bin/COMMAND` | `/usr/local/lib/wp-hosting/bin/COMMAND` | root:root, 0755 |
| `server-tools/lib/FILE` | `/usr/local/lib/wp-hosting/lib/FILE` | root:root, 0644 |
| Tool directories | Same layout below `/usr/local/lib/wp-hosting` | root:root, 0755 |

Each regular file directly in `bin/` gets a link in `/usr/local/sbin/`. Use a
unique command name. Existing unrelated commands cause deployment to stop.
Subdirectories are copied, but only direct files in `bin/` become commands.
Source symlinks are not supported. Python caches are excluded.

A delivered command is not executed during delivery. It gets no new sudo
permission. Declare new system or Python dependencies in Ansible. Keep site
policies, credentials, generated files, and other runtime data outside this
source tree. Local server edits to managed files are replaced on the next run.

The controller's `library/hosting_config.py` is a Git symlink to the shared
source in `server-tools/lib/`. Keep this link when you clone the repository.
The server gets a regular file. The module remains available to Ansible on
the controller without a second source copy.

## Test Delivery

Run local checks with `tests/check.sh`. Run the delivery test only against a
disposable test VM:

```sh
python3 tests/run-tools-integration.py \
  --inventory inventories/my-test-server/settings.yml --limit my-test-server
```

The test uses a unique remote `/tmp/wp-tool-delivery-*` directory. It tests
new commands, changed content, permissions, nested libraries, cache exclusion,
repeat runs, and retention of commands removed from the source. It leaves the
isolated prefix for inspection. It does not replace installed site tools.

## Manual command failures

Manual tools print `HINT` lines after a failure. Hints give review steps and
commands. They do not run repairs, accept changed code, or bypass a safety check.
Controller commands `scripts/lemp` and `scripts/site` use the same library.

Hints go to stderr. Monitor result lines stay on stdout for Ansible. Existing
usage and child exit codes remain available. Ctrl-C is cancellation. Site-owner
commands keep the current UID and trusted site environment. A foreground child
lets the wrapper report failed PHP, WP-CLI, or policy commands.

The shared library is `server-tools/lib/cli_diagnostics.py`. New Python tools
can call `run_cli(TOOL, callback)`. Catch operational exceptions with safe local
messages. Do not print raw subprocess arguments, output, tokens, or database
client exceptions. Add a tool-specific hint when you add a new command.

`SITE`, `SERVER`, and `PATH` in a hint are placeholders. Replace them before use.
Review files before a commit, checksum exception, administrator acknowledgement,
or permission repair. Delivery alone does not grant sudo or secret access.

## Find a command

Run `lemp-help` on the server. It lists controller commands, root commands,
and site-owner commands with one example each. It does not execute commands
or read site secrets. You do not need root to read the reference.

```sh
lemp-help
lemp-help wp-backup-manager
lemp-help --all
```

Use `jump-in-help` for detailed work inside a site shell. Controller commands
run in the cloned repository, not on the hosting server. To read this reference
before deployment, run `PYTHONPATH=server-tools/lib python3 -c 'import lemp_help; lemp_help.main()'`
in the repository. Normal `server_tools` delivery installs the new command.

## Read update help

```sh
wp-update --help
wp-update plan --help
wp-update apply --help
wp-update run --help
```

`plan` lists updates. `apply` updates selected components of one site. `run`
uses automatic rules for all installed sites. Scope values are `all`, `core`, `plugins`, `themes`,
`plugin:SLUG`, and `theme:SLUG`. Bulk apply scopes require an explicit policy. Mode help lists defaults and safety options.

For core, `minor` uses the WordPress minor-release classification. For plugins
and themes, it keeps the first version number. `latest` permits major updates.

Help headings and status messages use terminal colors. Set `NO_COLOR=1` to
remove colors. Redirected output, stored logs, and `TERM=dumb` remain plain text.
Help does not need root, site facts, or a connection to the server services.

Update plugins or themes without updating core:

```sh
wp-update plan example.com --scope plugins --policy minor
wp-update apply example.com --scope plugins --policy minor
wp-update apply example.com --scope themes --policy minor
```

Local holds and standard backup, Git, and health checks still apply.

## Replace or reinstall one plugin or theme

`--allow-dirty-target` permits replacement of local edits in the selected update
target. It does not select a component without an available update. Use
`reinstall` to restore the currently installed version instead:

```sh
wp-site git example.com status --short -- wp-content/plugins/demo
wp-site git example.com diff HEAD -- wp-content/plugins/demo
wp-update apply example.com --scope plugin:demo --policy latest --allow-dirty-target
wp-update reinstall example.com --scope plugin:demo --allow-dirty-target
wp-update reinstall example.com --scope theme:demo --allow-dirty-target
```

Both operations normally require today's completed backup. `--skip-backup-check`
skips that requirement but does not skip the component recovery archive.
Replacement archives are private tar files under `/srv/sites/SITE/backup/`;
`SAVED` prints the exact path. They contain the original component files,
including untracked files, but are not a full site/database backup. Preserve
these archives until you have reviewed the result. They may contain sensitive data.

For an incomplete plugin or theme Git baseline, use an explicit manual command:

```sh
wp-update apply example.com --scope plugin:demo --policy latest --allow-untracked-release-files
```

This option requires only untracked files in the target. Tracked edits, deletions,
staged changes, and Gitlinks are refused. The full installed directory must match
the official package for its current version. This includes ignored files and PHP
files in language directories. Missing, extra, or different files stop the update.
An unavailable current package also stops it. This is a release comparison, not
an independent author signature. No special trust is given to `languages/`.

The tool archives the original directory and checks the source again before
replacement. It verifies the target release, activation status, health, and scope
before one final commit. It creates no intermediate baseline commit. A later
failure can leave the component updated but uncommitted. Read the installed
version and saved archive path in the report before retrying. Ignore rules still
apply to new files. Unrelated staged changes remain untouched.

Use this option only with manual `apply` for one `plugin:SLUG` or `theme:SLUG`.
Do not combine it with `--allow-dirty-target`. Scheduled updates still require
clean Git. If there is no eligible update, use the separate reinstall workflow;
this option does not accept or commit a baseline by itself.

For dirty replacements and reinstalls, an exact WordPress.org release package
must be available. Original files are archived before installation. The installed
tree must match the official package exactly, without extra files or symlinks.
Plugin WordPress.org strict checksums must pass; themes use package comparison.
The comparison proves agreement with the downloaded WordPress.org package, not
an independent signature of the theme author. Private/unavailable releases are
refused. Component activation status must remain unchanged. Locally modified
translation files must be reviewed and saved separately before replacement.

After permissions, health, and scope checks pass, verified replacements are
committed even if the original component was dirty. Unrelated staged changes
are excluded. Already tracked files remain eligible for updates and deletions
even when a current ignore rule covers them. New ignored files are not added.
A replacement matching HEAD needs no new commit. Verification
failure means no automatic component commit; files may already have changed.
The managed Redis drop-in has its own rollback procedure below. The maintenance
gate created by this run is removed.

The scope check snapshots Git-visible files and Gitlink directories (submodules).
For each Gitlink, it checks the worktree contents, including untracked and ignored
files. It excludes `.git` metadata and does not follow symbolic links or run
commands in the nested repository. A change outside the selected component stops
the update before an automatic commit. Unsupported file types report their path.

Batch runs end with `SUMMARY` and `NEEDS ATTENTION`, listing held components,
versions outside the selected policy, dirty targets, failures, and components
not attempted after an earlier failure. Review commands and targeted retry
commands contain the actual domain and slug. Retry commands require a backup
by default; a previous backup bypass is not copied into suggestions.

### Diagnose a failed update stage

Failures identify the stage (`update`, `install`, `verify-version`, `update-db`,
`checksums`, `permissions`, `health`, `scope-check`, or `commit`). Failed checked
subprocess commands write stdout and stderr to a separate mode-0600
`logs/wp-update-diagnostic-*.log`; the report prints the exact root `cat` command.
Raw output is not copied to terminal summaries, Telegram, or syslog. Non-public or credential-bearing URLs,
common credential assignments, terminal escapes, and control characters are
redacted; each stream is limited to 64 KiB. Review diagnostics before sharing:
arbitrary application output can contain other sensitive information.
An unwritable logs directory produces an explicit warning instead of hiding
the original error. Core failures include site-specific inspection instructions;
files or the database may already have changed. Diagnostic collection does not
retry updates, bypass checks, or roll back files or the database.

### Redis Object Cache drop-in

During a `redis-cache` update, `wp-update` verifies the installed plugin against
the official WordPress.org package before copying its `includes/object-cache.php`
template. It only replaces an existing `wp-content/object-cache.php` with a
recognized Redis header, an older version, clean tracked Git bytes and an exact
match to the official release for its version. A missing drop-in requires a
separate, explicit cache activation. A copy with the same version but different
contents needs review. The site owner performs the atomic replacement after
PHP syntax validation. The file has mode `0640` and PHP-FPM has read access
only, with write access to both the file and code directories forbidden.

The replacement precedes the uncached HTTP check. If the check with the new
drop-in fails, the updater restores the previous file and checks HTTP again
with the new plugin. A successful check allows the plugin commit. If both checks
fail, the updater reports the installed plugin files for manual recovery.
On success, the plugin commit comes first and the drop-in gets its own commit.
A drop-in commit failure restores its previous bytes, checks HTTP again and
reports the retained plugin commit and exact retry command. The updater waits
for the managed PHP-FPM OPcache revalidation interval before checking an atomic
replacement. Keep timestamp validation enabled.

```sh
wp-site check example.com drop-ins
wp-update drop-in example.com object-cache.php
```

The audit reads files and Git without loading WordPress or downloading packages.
It reports versions, provenance markers, links, permissions, and review commands.
Other WordPress drop-ins, including WP Rocket and Query Monitor, are inventoried.
An untracked drop-in produces an audit warning and exit code 1. If the file
already matches the installed template, retry reports that no replacement is
needed and leaves it untouched without entering maintenance. Before a future
replacement, verify the current plugin against WordPress.org, compare the
drop-in with the verified template for its version and commit only the reviewed
drop-in. An actual replacement uses the normal backup requirement, maintenance
gate and uncached HTTP check.

New Redis-enabled sites define `WP_REDIS_DISABLE_DROPIN_AUTOUPDATE=true` in the
managed config template. Migrate existing sites individually after the updater
and audit have been tested on the deployment target.

```sh
wp-update redis-config example.com --dry-run  # --check is equivalent
wp-update redis-config example.com
wp-site check example.com drop-ins
```

Preview checks the config layout, permissions and PHP syntax without writing.
Apply saves a private original under the site's `owner-tmp/` directory, inserts
the constant before the standard `wp-settings.php` bootstrap and checks uncached
HTTP. On failure it restores the previous config. Conflicting constants and
nonstandard bootstraps require manual review without printing config contents.
Redis can still report an outdated drop-in in the admin dashboard. Use the
audit and retry commands to resolve it.

### Core package and site language

Before a core update, the updater reads site `WPLANG` and checks the exact HTTPS
release URL for the selected version's standard `en_US` archive. WordPress can
copy bundled plugin and theme translations from localized archives even when
installation of bundled plugins and themes is disabled. The standard archive
keeps those translations out of the core update. `PACKAGE` prints the version,
package locale, site language, and URL. A failed preflight stops before invoking
the upgrade. A successful HEAD checks availability at that moment. Download
failures still report the failing stage and private diagnostics.

The `en_US` locale is passed explicitly to both core update and checksum
verification. The updater installs the site's translation without `--activate`,
updates installed core translations, and verifies that `WPLANG` is unchanged.
A translation failure produces a separate FAIL and excludes translation files
from the verified core commit. An unexpected language change prevents the commit. Package
language may differ from site language; an `en_US` package does not switch the
site to English. No core reinstall support is introduced by this change.

### Verify and repair core translations separately

```sh
wp-update translations example.com
# Manual backup bypass, only if explicitly accepted:
wp-update translations example.com --skip-backup-check
```

This repairs translations for the currently installed core even when there is no
core update available. It requires an exact locale in the available language
catalog and checks `wp language core is-installed LOCALE` after installation and
again after updating translations. An exit-0 install that skipped an unknown
locale is not sufficient. English uses built-in strings without a language pack.

Core and translation results are reported separately. If translations fail while
core version/checksums, permissions, health, scope and language guards pass, the
verified core is committed without translation paths and the overall command
returns FAIL. Partial translation files remain uncommitted for review. Translation
repair refuses dirty translation paths; it commits only core translation files
on success and does not update core, activate a locale, or alter WPLANG.

An unknown WPLANG produces exact site commands. The `uk_UA` to `uk` suggestion is
shown only if `uk` is available for the installed release; it is an explicit user
migration, never an automatic alias. See [source-backed diagnosis and recovery](CORE_TRANSLATION_DIAGNOSIS.md).

### Translation commits and ignore-policy audit

Central packs in `wp-content/languages/` stay in Git, including `.l10n.php`.
After component checks pass, the updater commits component code first and its
central language packs separately. A failed language commit does not undo the
verified component commit. The overall result remains a failure. Bundled packs
inside a plugin or theme remain part of that release's component commit.

Run `wp-site check SITE git` to list tracked ignored files and untracked ignored
PHP-like files. It reads names only and makes no index changes. Generated cache
or security-plugin PHP can be legitimate. Review it before accepting a baseline
or changing ignore rules. Credential configs are excluded from the untracked
PHP listing; accidentally tracked configs are still reported. This explicit
audit does not replace the normal scheduled integrity checks or inspect archives.
The initial `.gitignore` template is not copied over an existing site repository.

The audit also warns about development dumps, archives, patch files, and old
Git or database dump scripts in the webroot. Inspect the files and move obsolete
artifacts to `/srv/sites/SITE/owner-tmp/dev-files/`. Keep database backups in the
managed backup repository. Use a separate site commit to record tracked files
removed from the webroot. Existing Git history still contains old copies.
