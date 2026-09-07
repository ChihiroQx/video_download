import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app_runtime


class AppRuntimeTests(unittest.TestCase):
    def test_windows_user_data_dir_uses_local_app_data(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch('app_runtime.platform.system', return_value='Windows'):
                with patch.dict(os.environ, {'LOCALAPPDATA': directory}, clear=False):
                    self.assertEqual(
                        app_runtime.user_data_dir(),
                        Path(directory) / app_runtime.APP_NAME)

    def test_macos_user_data_dir_uses_application_support(self):
        home = Path('/tmp/example-home')
        with patch('app_runtime.platform.system', return_value='Darwin'):
            with patch('app_runtime.Path.home', return_value=home):
                self.assertEqual(
                    app_runtime.user_data_dir(),
                    home / 'Library' / 'Application Support' / app_runtime.APP_NAME)

    def test_seed_user_file_copies_default_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'rules.json'
            source.write_text('{"rules": []}', encoding='utf-8')
            destination = root / 'data' / 'rules.json'
            destination.parent.mkdir()
            with patch('app_runtime.resource_path', return_value=source):
                with patch('app_runtime.user_data_path', return_value=destination):
                    self.assertEqual(app_runtime.seed_user_file('rules.json'), destination)
                    self.assertEqual(destination.read_text(encoding='utf-8'), '{"rules": []}')
                    source.write_text('{"rules": [1]}', encoding='utf-8')
                    app_runtime.seed_user_file('rules.json')
                    self.assertEqual(destination.read_text(encoding='utf-8'), '{"rules": []}')

    def test_migrate_legacy_data_preserves_existing_user_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / 'legacy'
            data = root / 'data'
            legacy.mkdir()
            data.mkdir()
            (legacy / 'gui_settings.json').write_text('{"out_dir": "legacy"}', encoding='utf-8')
            (legacy / 'rules.json').write_text('{"rules": []}', encoding='utf-8')
            settings = data / 'settings.json'
            rules = data / 'rules.json'
            with patch('app_runtime.legacy_data_roots', return_value=[legacy]):
                with patch('app_runtime.user_data_path', side_effect=lambda name: data / name):
                    app_runtime.migrate_legacy_data()
                    self.assertEqual(settings.read_text(encoding='utf-8'), '{"out_dir": "legacy"}')
                    self.assertEqual(rules.read_text(encoding='utf-8'), '{"rules": []}')
                    settings.write_text('{"out_dir": "new"}', encoding='utf-8')
                    app_runtime.migrate_legacy_data()
                    self.assertEqual(settings.read_text(encoding='utf-8'), '{"out_dir": "new"}')
    def test_configure_playwright_sets_bundled_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            browser_directory = Path(directory)
            with patch('app_runtime.bundled_browser_dir', return_value=browser_directory):
                self.assertEqual(app_runtime.configure_playwright_browsers(), browser_directory)
                self.assertEqual(os.environ['PLAYWRIGHT_BROWSERS_PATH'], str(browser_directory))


if __name__ == '__main__':
    unittest.main()
