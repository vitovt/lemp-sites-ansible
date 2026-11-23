"""Check the data PHP deny regex and its ordering before the PHP handler."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]


class DataPHPTests(unittest.TestCase):
    def test_data_directories_reject_php_and_path_info(self):
        snippet = (ROOT / 'roles/nginx/templates/snippets/wp-rules.conf.j2').read_text()
        pattern = next(line.split(' ~* ', 1)[1].rsplit(' {', 1)[0]
                       for line in snippet.splitlines() if line.startswith('location ~* ^/wp-content/'))
        deny = re.compile(pattern, re.I)
        for directory in ('uploads', 'languages', 'cache', 'upgrade-temp-backup', 'wp-rocket-config', 'ewww', 'wflogs'):
            for name in ('x.php', 'uk.l10n.php', 'x.PHP8', 'x.phtml', 'x.phar', 'x.php/image.jpg'):
                self.assertTrue(deny.search('/wp-content/' + directory + '/' + name))
        self.assertFalse(deny.search('/wp-content/plugins/demo/demo.php'))
        self.assertFalse(deny.search('/wp-content/uploads/safe_image.php_-300x200.jpg'))
        vhost = (ROOT / 'roles/site/templates/vhost.conf.j2').read_text()
        self.assertLess(vhost.index('include snippets/wp-rules.conf;'), vhost.index('location ~ \\.php$'))
